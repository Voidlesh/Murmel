"""ElevenLabs Scribe v3 Live as an optional speech recognition in the cloud.

The audio of a dictation is streamed over one WebSocket while the user speaks, so the release only waits for the last
words. Every problem ends in one ElevenLabsError; the caller then transcribes the recording with the local model.
The API key is only ever sent as a header to ElevenLabs. Texts of the server are never logged or shown, only their type.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from urllib.parse import urlencode

import numpy as np
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from .audio import SAMPLE_RATE, is_silent

log = logging.getLogger(__name__)
_wire_log = logging.getLogger(f"{__name__}.wire")
_wire_log.setLevel(logging.INFO)  # at DEBUG websockets logs the request headers, and with them the API key

REALTIME_URL = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
MODEL_ID = "scribe_v3_live"
CONNECT_TIMEOUT_S = 5.0  # connection and session_started; the audio waits in memory meanwhile
CLOSE_TIMEOUT_S = 1.0
MAX_KEYTERMS = 100  # limits of the realtime API
MAX_KEYTERM_CHARS = 1000
BLOCK = SAMPLE_RATE // 10  # resolution for finding pauses
MAX_CHUNK = SAMPLE_RATE  # one message carries at most a second of audio
# The server commits by itself after about 35 s, in the middle of a sentence, and can lose a word there. Murmel commits
# earlier, at a pause: then every answer belongs to a commit it sent, and it knows which one is the last.
COMMIT_FROM = 20 * SAMPLE_RATE
COMMIT_PAUSE = int(0.3 * SAMPLE_RATE)
COMMIT_URGENT = 28 * SAMPLE_RATE  # from here any quiet moment will do
COMMIT_AT_LATEST = 32 * SAMPLE_RATE
MIN_LAST_PIECE = SAMPLE_RATE // 2  # a shorter rest is filled up with silence, so it is long enough to commit

ERROR_TEXTS = {
    "auth": "ElevenLabs lehnt den API-Schlüssel ab. Er ist falsch, abgelaufen oder hat das Recht „Speech to Text“ nicht.",
    "quota": "Dein ElevenLabs-Guthaben ist aufgebraucht.",
    "terms": "Bei ElevenLabs sind noch Nutzungsbedingungen offen. Bestätige sie in deinem ElevenLabs-Konto.",
    "busy": "ElevenLabs ist gerade überlastet oder nimmt keine weiteren Anfragen an.",
    "timeout": "ElevenLabs antwortet nicht rechtzeitig.",
    "connection": "Keine Verbindung zu ElevenLabs.",
    "service": "ElevenLabs hat einen Fehler gemeldet.",
    "request": "ElevenLabs hat die Anfrage abgelehnt.",
    "empty": "ElevenLabs hat keinen Text geliefert.",
    "aborted": "Abgebrochen.",
    "no_key": "Für ElevenLabs ist kein lesbarer API-Schlüssel hinterlegt.",
}
# every error of the realtime API ends the session; anything else that is unknown is ignored
SERVER_ERRORS = {
    "auth_error": "auth", "quota_exceeded": "quota", "unaccepted_terms": "terms", "rate_limited": "busy",
    "queue_overflow": "busy", "resource_exhausted": "busy", "commit_throttled": "service", "error": "service",
    "transcriber_error": "service", "input_error": "service", "invalid_request": "request",
    "invalid_keyterm": "request",
    "chunk_size_exceeded": "service", "session_time_limit_exceeded": "service",
    "insufficient_audio_activity": "service",
}
HTTP_ERRORS = {400: "request", 401: "auth", 402: "quota", 403: "auth", 422: "request", 429: "busy"}


class ElevenLabsError(Exception):
    """kind: a key of ERROR_TEXTS. The message is for the user."""

    def __init__(self, kind: str) -> None:
        super().__init__(ERROR_TEXTS[kind])
        self.kind = kind


def keyterms(vocabulary: list[str]) -> list[str]:
    """The dictionary words that fit the limits of the API, in their order."""
    chosen: list[str] = []
    chars = 0
    for word in vocabulary:
        term = " ".join(word.split())
        if not term or chars + len(term) > MAX_KEYTERM_CHARS:
            continue
        chosen.append(term)
        chars += len(term)
        if len(chosen) == MAX_KEYTERMS:
            break
    return chosen


def _session_url(language: str | None, terms: list[str]) -> str:
    query = [("model_id", MODEL_ID), ("audio_format", f"pcm_{SAMPLE_RATE}"), ("commit_strategy", "manual")]
    if language not in (None, "", "auto"):
        query.append(("language_code", language))
    return f"{REALTIME_URL}?{urlencode(query + [('keyterms', t) for t in terms])}"


def _classify(exc: Exception) -> ElevenLabsError:
    if isinstance(exc, ElevenLabsError):
        return exc
    if isinstance(exc, TimeoutError):
        return ElevenLabsError("timeout")
    if isinstance(exc, InvalidStatus):
        if b"quota_exceeded" in (exc.response.body or b""):
            return ElevenLabsError("quota")
        return ElevenLabsError(HTTP_ERRORS.get(exc.response.status_code, "service"))
    return ElevenLabsError("connection")


def _parse(raw: str | bytes) -> tuple[str, str]:
    """(message type, text) of a server message; raises ElevenLabsError for the error types."""
    message = json.loads(raw)
    kind = str(message.get("message_type", ""))
    if kind in SERVER_ERRORS:
        log.warning("ElevenLabs meldet %s", kind)
        raise ElevenLabsError(SERVER_ERRORS[kind])
    return kind, str(message.get("text") or "")


@contextlib.asynccontextmanager
async def _session(api_key: str, language: str | None = None, terms: list[str] | None = None):
    """An open connection whose session has started, so the key is accepted."""
    async with asyncio.timeout(CONNECT_TIMEOUT_S):
        ws = await connect(
            _session_url(language, terms or []), additional_headers={"xi-api-key": api_key}, logger=_wire_log,
            compression=None, open_timeout=None, close_timeout=CLOSE_TIMEOUT_S,
        )
        try:
            while _parse(await ws.recv())[0] != "session_started":
                pass
        except BaseException:
            await ws.close()
            raise
    try:
        yield ws
    finally:
        await ws.close()


async def check_key(api_key: str) -> None:
    """Open a session and close it again without sending audio: free, and it needs exactly the right that dictating
    needs. Raises ElevenLabsError."""
    try:
        async with _session(api_key):
            pass
    except Exception as exc:  # noqa: BLE001 - every failure becomes a text for the user
        raise _classify(exc) from None


class CommitPlanner:
    """Splits the audio into messages and decides after which of them the segment is committed."""

    def __init__(self) -> None:
        self._open = 0  # samples since the last commit
        self._quiet = 0  # silent samples at the end of them

    @property
    def open_samples(self) -> int:
        return self._open

    def split(self, samples: np.ndarray) -> list[tuple[np.ndarray, bool]]:
        out: list[tuple[np.ndarray, bool]] = []
        start = 0
        for begin in range(0, samples.size, BLOCK):
            end = min(begin + BLOCK, samples.size)
            block = samples[begin:end]
            self._open += block.size
            self._quiet = self._quiet + block.size if is_silent(block) else 0
            commit = self._due()
            if commit:
                self._open = self._quiet = 0
            if commit or end - start >= MAX_CHUNK:
                out.append((samples[start:end], commit))
                start = end
        if start < samples.size:
            out.append((samples[start:], False))
        return out

    def _due(self) -> bool:
        if self._open >= COMMIT_AT_LATEST:
            return True
        needed = BLOCK if self._open >= COMMIT_URGENT else COMMIT_PAUSE
        return self._open >= COMMIT_FROM and self._quiet >= needed


class LiveTranscription:
    """One dictation streamed to ElevenLabs. All methods belong to the event loop and none of them waits, except
    settled() and result()."""

    def __init__(self, api_key: str, language: str | None, vocabulary: list[str]) -> None:
        self.committed: list[str] = []  # final text of the finished segments
        self.partial = ""  # provisional text of the running segment
        self.revision = 0  # grows with every change of the text
        self.error: ElevenLabsError | None = None
        self._inbox: list[np.ndarray] = []
        self._sent: list[np.ndarray] = []  # audio the server has not reacted to yet, for a second connection
        self._heard = False  # there was provisional text, so somebody spoke
        self._news = asyncio.Event()
        self._settled = asyncio.Event()
        self._finishing = False
        self._last_commit_sent = False
        self._unanswered = 0  # commits sent whose text has not arrived
        self._task = asyncio.create_task(self._run(api_key, language, keyterms(vocabulary)))

    @property
    def text(self) -> str:
        return " ".join(t for t in self.committed if t)

    def feed(self, samples: np.ndarray) -> None:
        if samples.size and not self._finishing:
            self._inbox.append(samples)
            self._news.set()

    def finish(self) -> None:
        """No more audio follows: commit what is left."""
        self._finishing = True
        self._news.set()

    def abort(self) -> None:
        """Stop at once, whatever is going on. The connection closes in the background."""
        self._fail(ElevenLabsError("aborted"))
        self._task.cancel()

    async def settled(self, timeout_s: float) -> bool:
        """Wait until there is a result or an error. False when it takes longer."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._settled.wait(), timeout_s)
        return self._settled.is_set()

    async def result(self, timeout_s: float) -> str:
        """The final text after finish(). Raises ElevenLabsError."""
        if not await self.settled(timeout_s):
            self._fail(ElevenLabsError("timeout"))
            self._task.cancel()
        if self.error:
            raise self.error
        return self.text

    # --- internals ---------------------------------------------------------------
    def _fail(self, error: ElevenLabsError) -> None:
        if self._settled.is_set():
            return
        self.error = error
        self._settled.set()

    async def _run(self, api_key: str, language: str | None, terms: list[str]) -> None:
        try:
            try:
                await self._transcribe(_session(api_key, language, terms))
            except Exception as exc:
                if not terms or self.revision or _classify(exc).kind != "request":
                    raise
                # One bad dictionary entry must not send every dictation to the local model.
                log.warning("ElevenLabs lehnt die Anfrage mit Wörterbuch-Begriffen ab, neuer Versuch ohne sie")
                self._start_over()
                await self._transcribe(_session(api_key, language))
        except Exception as exc:  # noqa: BLE001 - the caller continues with the local model
            log.warning("ElevenLabs-Diktat abgebrochen: %s", type(exc).__name__)
            self._fail(_classify(exc))

    async def _transcribe(self, session: contextlib.AbstractAsyncContextManager[ClientConnection]) -> None:
        async with session as ws:
            sender = asyncio.create_task(self._send(ws))
            try:
                await self._receive(ws)
            finally:
                sender.cancel()

    def _start_over(self) -> None:
        self._inbox, self._sent = self._sent + self._inbox, []
        self._last_commit_sent, self._unanswered = False, 0
        self._news.set()

    async def _receive(self, ws: ClientConnection) -> None:
        async for raw in ws:
            kind, text = _parse(raw)
            if kind == "partial_transcript":
                self.partial = text.strip()
                self._heard = self._heard or bool(self.partial)
            elif kind == "committed_transcript":
                self.committed.append(text.strip())
                self.partial = ""
                self._unanswered = max(0, self._unanswered - 1)  # 0 already: the server committed by itself
            else:
                continue
            self.revision += 1
            self._sent = []
            if self._last_commit_sent and not self._unanswered:
                if self._heard and not self.text:
                    raise ElevenLabsError("empty")
                self._settled.set()
                return
        raise ElevenLabsError("connection")  # closed without an error message, but the text is not complete

    async def _send(self, ws: ClientConnection) -> None:
        planner = CommitPlanner()
        with contextlib.suppress(ConnectionClosed):  # the receiver knows why
            while True:
                await self._news.wait()
                self._news.clear()
                finishing, chunks, self._inbox = self._finishing, self._inbox, []
                if not self.revision:
                    self._sent += chunks
                pieces = planner.split(np.concatenate(chunks)) if chunks else []
                if finishing:
                    last = pieces.pop()[0] if pieces and not pieces[-1][1] else np.zeros(0, dtype=np.float32)
                    missing = max(0, MIN_LAST_PIECE - planner.open_samples)
                    pieces.append((np.concatenate([last, np.zeros(missing, dtype=np.float32)]), True))
                for index, (samples, commit) in enumerate(pieces):
                    self._last_commit_sent = finishing and index == len(pieces) - 1
                    await self._send_chunk(ws, samples, commit)
                if finishing:
                    return

    async def _send_chunk(self, ws: ClientConnection, samples: np.ndarray, commit: bool) -> None:
        self._unanswered += commit
        pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()
        await ws.send(json.dumps({
            "message_type": "input_audio_chunk", "audio_base_64": base64.b64encode(pcm).decode(),
            "commit": commit, "sample_rate": SAMPLE_RATE,
        }))
