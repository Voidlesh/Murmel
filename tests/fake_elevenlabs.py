"""A local WebSocket server that behaves like the realtime API of ElevenLabs, as measured with the real service:
a wrong key is told after the connection stands, partials start after 2 s of audio, every commit gets one answer."""
import asyncio
import base64
import json
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import serve

KEY = "sk_" + "ab" * 24  # put together here, so no file contains anything that looks like a real key
BYTES_PER_S = 32000


class FakeElevenLabs:
    def __init__(self) -> None:
        self.segments = ["Hallo Welt, das ist ein Test."]  # one text per commit, "" when they run out
        self.partials: list[str] = []  # sent one by one, each after `partial_every_s` more audio
        self.partial_every_s = 0.1
        self.first_partial_s = 2.0
        self.auto_commit_s = 35.0
        self.start_delay_s = 0.0  # before session_started
        self.answer_delay_s = 0.0  # before each committed_transcript
        self.error_at_start = ""  # message type sent instead of session_started
        self.error_after_s: tuple[float, str] | None = None  # after so much audio; "" drops the connection
        self.error_on_commit = ""
        self.terms_error = ""  # message type sent when the request carries keyterms
        self.terms_error_late = False  # only after the first audio instead of session_started
        self.connections = 0
        self.closed = 0
        self.queries: list[dict] = []
        self.audio_s = 0.0
        self.manual_commits: list[float] = []  # seconds of audio in the committed segment
        self.auto_commits = 0
        self.biggest_chunk_s = 0.0

    async def __aenter__(self) -> str:
        self._server = await serve(self._handle, "127.0.0.1", 0)
        return f"ws://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/v1/speech-to-text/realtime"

    async def __aexit__(self, *_exc) -> None:
        self._server.close()

    async def _handle(self, ws) -> None:
        self.connections += 1
        self.queries.append(parse_qs(urlsplit(ws.request.path).query))
        try:
            await asyncio.sleep(self.start_delay_s)
            terms_error = self.terms_error if "keyterms" in self.queries[-1] else ""
            problem = "auth_error" if ws.request.headers.get("xi-api-key") != KEY else self.error_at_start
            problem = problem or ("" if self.terms_error_late else terms_error)
            if problem:
                await self._error(ws, problem)
                return
            await ws.send(json.dumps({"message_type": "session_started", "session_id": "x", "config": {}}))
            if terms_error:
                await ws.recv()
                await self._error(ws, terms_error)
                return
            await self._session(ws)
        finally:
            self.closed += 1

    async def _error(self, ws, kind: str) -> None:
        text = f"secret details {ws.request.headers.get('xi-api-key')}"  # must never reach a log or the user
        await ws.send(json.dumps({"message_type": kind, "error": text}))
        await ws.close(1000)

    async def _session(self, ws) -> None:
        texts, partials = iter(self.segments), iter(self.partials)
        total = segment = 0.0
        next_partial = self.first_partial_s
        async for raw in ws:
            message = json.loads(raw)
            seconds = len(base64.b64decode(message["audio_base_64"])) / BYTES_PER_S
            self.biggest_chunk_s = max(self.biggest_chunk_s, seconds)
            total, segment = total + seconds, segment + seconds
            self.audio_s = total
            if self.error_after_s and total >= self.error_after_s[0]:
                if self.error_after_s[1]:
                    await self._error(ws, self.error_after_s[1])
                else:
                    ws.transport.abort()
                return
            if total >= next_partial and (text := next(partials, None)) is not None:
                next_partial = total + self.partial_every_s
                await self._say(ws, "partial_transcript", text)
            if message["commit"]:
                self.manual_commits.append(round(segment, 2))
                if self.error_on_commit:
                    await self._error(ws, self.error_on_commit)
                    return
            elif segment >= self.auto_commit_s:
                self.auto_commits += 1
            else:
                continue
            segment = 0.0
            await asyncio.sleep(self.answer_delay_s)
            await self._say(ws, "committed_transcript", next(texts, ""))

    @staticmethod
    async def _say(ws, kind: str, text: str) -> None:
        await ws.send(json.dumps({"message_type": kind, "text": text}))
