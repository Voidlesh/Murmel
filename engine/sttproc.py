"""The speech model runs in its own process, so unloading it gives back all of its memory.

Ending the child process frees the model, the CUDA libraries and faster-whisper's imports, which a model unload
inside the engine process would keep. The engine itself never imports faster-whisper, so it stays small while idle.
"""
from __future__ import annotations

import contextlib
import logging
import os
import secrets
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from multiprocessing.connection import Client, Connection, Listener
from pathlib import Path
from typing import Any

import numpy as np

log = logging.getLogger(__name__)

WORKER_FLAG = "--stt-worker"
CONVERT_FLAG = "--convert-audio"
KEY_ENV = "MURMEL_STT_KEY"
CONNECT_TIMEOUT_S = 60.0  # process start and imports; a cold disk after boot can be slow
LOAD_TIMEOUT_S = 900.0  # the first start downloads the model (about 1.6 GB)
STOP_TIMEOUT_S = 5.0
POLL_S = 0.25
# a failed load is not repeated by itself, and choosing the same model again changes nothing
RETRY_HINT = "Zum Fortsetzen Murmel neu starten oder kurz ein anderes Sprachmodell wählen und dann wieder dieses."
MAX_CONTEXT_CHARS = 200  # text before a dictation piece, so Whisper continues the sentence instead of starting anew


@dataclass(frozen=True)
class SttResult:
    text: str
    language: str
    process_ms: int


def _engine_command(*args: str) -> tuple[list[str], str | None]:
    """The same program the engine runs from: the PyInstaller exe, or `python -m engine` in the project folder."""
    if getattr(sys, "frozen", False):
        return [sys.executable, *args], None
    return [sys.executable, "-m", "engine", *args], str(Path(__file__).resolve().parent.parent)


def _spawn(*args: str, env: dict[str, str] | None = None) -> subprocess.Popen:
    command, cwd = _engine_command(*args)
    return subprocess.Popen(  # windowed builds have no console, so nothing goes over stdout
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), cwd=cwd, env=env,
    )


def _start_worker(model_name: str, device: str) -> tuple[subprocess.Popen, Connection]:
    """Start the child and wait until it has connected back. The key keeps other local programs off the socket."""
    key = secrets.token_bytes(32)
    listener = Listener(("127.0.0.1", 0), authkey=key)
    accepted: dict[str, Any] = {}

    def accept() -> None:
        try:
            accepted["conn"] = listener.accept()
        except Exception as exc:  # noqa: BLE001 - closed listener or a failed handshake
            accepted["error"] = exc

    try:
        port = listener.address[1]
        proc = _spawn(WORKER_FLAG, str(port), model_name, device, env={**os.environ, KEY_ENV: key.hex()})
        waiter = threading.Thread(target=accept, name="stt-accept", daemon=True)
        waiter.start()
        deadline = time.monotonic() + CONNECT_TIMEOUT_S
        while waiter.is_alive() and proc.poll() is None and time.monotonic() < deadline:
            waiter.join(POLL_S)
    finally:
        listener.close()  # also ends a still waiting accept()
    if "conn" not in accepted:
        with contextlib.suppress(Exception):
            proc.kill()
        reason = "beendet" if proc.poll() is not None else "antwortet nicht"
        raise RuntimeError(f"Der Prozess für das Sprachmodell {reason}") from accepted.get("error")
    return proc, accepted["conn"]


class SttService:
    """Speech recognition in a child process that is started on demand and can be stopped when idle.

    Thread-safe like the old in-process model: one request at a time, everything else waits."""

    def __init__(self, model_name: str, device: str) -> None:
        self.wanted = (model_name, device)
        self.model_name = model_name  # what actually runs; after a CPU fallback the small model
        self.device = device if device != "auto" else ""
        self.note = ""  # why the model runs differently than wanted, in words for the user
        self.last_used = time.monotonic()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._conn: Connection | None = None

    @property
    def loaded(self) -> bool:
        return self._conn is not None and self._proc is not None and self._proc.poll() is None

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def load(self) -> None:
        """Start the model process if it is not running. Blocks until the model is ready."""
        with self._lock:
            self._ensure()

    def transcribe(
        self, audio: np.ndarray, language: str | None, beam_size: int, vocabulary: list[str],
        strict: bool = False, context: str = "", draft: bool = False,
    ) -> SttResult:
        with self._lock:
            self._ensure()
            try:
                args = (audio, language, beam_size, vocabulary, strict, context, draft)
                text, lang, ms = self._request("transcribe", args)
            finally:
                self.last_used = time.monotonic()
            return SttResult(text, lang, ms)

    def unload(self) -> bool:
        """Stop the model process now. True if one was running."""
        with self._lock:
            return self._close()

    def unload_if_idle(self, idle_s: float) -> bool:
        """Stop the model process when nothing used it for idle_s seconds. Never waits for a running request."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if not self.loaded or time.monotonic() - self.last_used < idle_s:
                return False
            return self._close()
        finally:
            self._lock.release()

    # --- internals (caller holds the lock) -------------------------------------------
    def _ensure(self) -> None:
        if self.loaded:
            return
        self._close()
        model_name, device = self.wanted
        started = time.monotonic()
        self._proc, self._conn = _start_worker(model_name, device)
        try:
            kind, *payload = self._receive(LOAD_TIMEOUT_S)
        except Exception:
            self._close()
            raise
        if kind != "ready":
            self._close()
            raise RuntimeError(str(payload[0]) if payload else "Sprachmodell konnte nicht geladen werden")
        self.model_name, self.device, self.note = payload
        self.last_used = time.monotonic()
        log.info("Sprachmodell geladen: %s auf %s in %.1f s", self.model_name, self.device, time.monotonic() - started)

    def _request(self, kind: str, args: tuple) -> Any:
        assert self._conn is not None
        try:
            self._conn.send((kind, args))
            status, payload = self._receive(None)
        except (EOFError, OSError) as exc:
            self._close()
            raise RuntimeError("Der Prozess für das Sprachmodell wurde beendet") from exc
        if status != "ok":
            raise RuntimeError(payload)
        return payload

    def _receive(self, timeout: float | None) -> Any:
        """Wait for the child's answer, but notice when it dies instead of waiting forever."""
        assert self._conn is not None and self._proc is not None
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._conn.poll(POLL_S):
            if self._proc.poll() is not None:
                self._close()
                raise RuntimeError("Der Prozess für das Sprachmodell ist abgestürzt")
            if deadline is not None and time.monotonic() > deadline:
                self._close()
                raise RuntimeError(f"Das Sprachmodell lädt zu lange. Ein begonnener Download geht weiter, wo er war. {RETRY_HINT}")
        return self._conn.recv()

    def _close(self) -> bool:
        proc, conn = self._proc, self._conn
        self._proc = self._conn = None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.send(None)  # polite stop: the child leaves its loop and exits
            with contextlib.suppress(Exception):
                conn.close()
        if proc is None:
            return False
        try:
            proc.wait(STOP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(STOP_TIMEOUT_S)
        log.info("Sprachmodell entladen")
        return True


def convert_in_child(source: Path, target: Path) -> None:
    """Any audio or video file to 16 kHz mono WAV, decoded in a short-lived child, so PyAV never stays loaded."""
    proc = _spawn(CONVERT_FLAG, str(source), str(target))
    if proc.wait() != 0 or not target.exists():
        raise RuntimeError("Das Audio konnte nicht umgewandelt werden")


# --- child side -------------------------------------------------------------------------
def _setup_child_logging(name: str) -> None:
    from logging.handlers import RotatingFileHandler

    from . import config

    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[RotatingFileHandler(config.DATA_DIR / name, maxBytes=1_000_000, backupCount=1, encoding="utf-8")],
    )
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)


def _load_transcriber(model_name: str, device: str) -> tuple[Any, str]:
    """The model and a note for the user. Each engine is imported only when it is used."""
    from . import parakeet

    if model_name != parakeet.MODEL_NAME:
        from .stt import Transcriber

        return Transcriber(model_name, device), ""
    try:
        transcriber = parakeet.Transcriber(model_name, device)
        return transcriber, transcriber.note
    except parakeet.LibraryError as exc:
        if device != "auto":
            raise
        log.exception("Parakeet nicht nutzbar, falle auf Whisper zurück")
        from .stt import CPU_FALLBACK_MODEL, Transcriber

        note = f"Achtung: {exc} Murmel nutzt so lange das kleine CPU-Modell, Transkripte werden ungenauer."
        return Transcriber(CPU_FALLBACK_MODEL, "cpu"), note


def serve(port: int, model_name: str, device: str) -> None:
    """Child process: load the model, then answer requests until the engine says stop or goes away."""
    _setup_child_logging("stt.log")
    conn = Client(("127.0.0.1", port), authkey=bytes.fromhex(os.environ.pop(KEY_ENV, "")))
    try:
        transcriber, note = _load_transcriber(model_name, device)
    except Exception as exc:  # noqa: BLE001 - the engine shows the message
        log.exception("Sprachmodell konnte nicht geladen werden")
        with contextlib.suppress(Exception):
            conn.send(("error", str(exc)))
        return
    conn.send(("ready", transcriber.model_name, transcriber.device, note))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return  # the engine is gone, do not keep the GPU busy
        if message is None:
            return
        kind, args = message
        try:
            if kind != "transcribe":
                raise ValueError(f"Unbekannte Anfrage: {kind}")
            result = transcriber.transcribe(*args)
            conn.send(("ok", (result.text, result.language, result.process_ms)))
        except Exception as exc:  # noqa: BLE001 - one bad request must not end the model process
            log.exception("Transkription fehlgeschlagen")
            conn.send(("error", str(exc)))


def convert(source: str, target: str) -> None:
    """Child process: decode a media file with PyAV (via faster-whisper) and write a 16 kHz mono WAV."""
    _setup_child_logging("convert.log")  # its own file: two processes must not rotate the same log
    from . import stt  # noqa: F401  registers the CUDA DLL folders that faster-whisper's import needs
    from faster_whisper.audio import decode_audio

    from .audio import SAMPLE_RATE, WavWriter

    samples = decode_audio(source, sampling_rate=SAMPLE_RATE)
    writer = WavWriter(Path(target))
    try:
        for i in range(0, samples.size, SAMPLE_RATE * 30):
            writer.write(samples[i:i + SAMPLE_RATE * 30])
    finally:
        writer.close()
