"""Engine orchestrator + WebSocket API on 127.0.0.1 for the Electron UI."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import numpy as np
import websockets
from websockets.asyncio.server import ServerConnection

from . import (
    audio, config, ducking, elevenlabs, export, insights, livetype, llm, output, pipeline, secretstore, style, textproc,
)
from .accounts import AccountStore, AuthError
from .hotkey import HotkeyController, validate_hotkey
from .sessions import Segment, Segmenter
from .store import Store
from .parakeet import MODEL_NAME as PARAKEET
from .sttproc import SttService, convert_in_child

log = logging.getLogger(__name__)

HOST, PORT = "127.0.0.1", 47821
MIN_DURATION_S = 0.35
KEEP_AUDIO_FILES = 200
SESSION_KEEP_AUDIO = 50  # session recordings kept on disk, counted separately from dictations


SESSION_SOURCES = ("both", "desktop", "mic")
STT_ENGINES = ("local", "elevenlabs")
LIVE_MODES = ("type", "overlay")  # live dictation text: typed into the field, or grey at the cursor
DEVICE_CHECK_S = 8.0  # how often the default playback device is compared with the recorded one
DESKTOP_SILENT_WARN_S = 20.0  # desktop audio this long without sound gets a visible warning
SILENT_DB = -55.0  # quieter than this counts as no sound for the warning
SESSION_LEVEL_INTERVAL_S = 0.15
MAX_TICK_FAILURES = 30  # this many failed ticks in a row (about half a minute) end the session


@dataclass
class _SessionStream:
    speaker: str  # "you" (microphone) or "them" (system audio)
    recorder: audio.Recorder
    segmenter: Segmenter
    last_preview: float = 0.0  # monotonic time of the last live preview for this stream
    preview_task: asyncio.Task | None = None
    reconnect_failed: bool = False


@dataclass
class _JobContext:
    language: str
    terms: list[str]


class _LiveSession:
    """Everything that belongs to the running session: streams, audio files, the transcription queue."""

    def __init__(self, session_id: int, source: str, language: str, terms: list[str], preview: bool = False) -> None:
        self.id = session_id
        self.preview = preview  # show text while it is still being spoken
        self.source = source
        self.language = language
        self.terms = terms
        self.started = time.time()
        self.streams: list[_SessionStream] = []
        self.mix: audio.WavWriter | None = None
        self.tracks: dict[str, audio.WavWriter] = {}
        self._mix_pending: dict[str, np.ndarray] = {}
        self.queue: asyncio.Queue = asyncio.Queue()
        self.queued_s = 0.0  # audio waiting for transcription, shown as lag
        self.device_checked = time.monotonic()
        self.desktop_loud_at = time.monotonic()
        self.silence_warned = False
        self.transcribe_failed = False
        self.finishing = False
        self.device_task: asyncio.Task | None = None
        self.device_seen = ""  # answer of the last background device query, read by the next tick

    def enqueue(self, speaker: str, segment: Segment) -> None:
        self.queued_s += segment.end_s - segment.start_s
        self.queue.put_nowait((speaker, segment))

    def write_mix(self, drained: dict[str, np.ndarray], final: bool) -> None:
        """Sum the sources sample by sample; what one source has ahead waits for the other."""
        if not self.mix:
            return
        for speaker, samples in drained.items():
            self._mix_pending[speaker] = np.concatenate([self._mix_pending.get(speaker, np.zeros(0, np.float32)), samples])
        pending = list(self._mix_pending.values())
        if not pending:
            return
        size = max(p.size for p in pending) if final else min(p.size for p in pending)
        if not size:
            return
        mixed = np.zeros(size, dtype=np.float32)
        for speaker, samples in self._mix_pending.items():
            part = samples[:size]
            mixed[: part.size] += part
            self._mix_pending[speaker] = samples[size:]
        self.mix.write(np.clip(mixed, -1.0, 1.0))

    def close_audio(self) -> None:
        for writer in [self.mix, *self.tracks.values()]:
            if writer:
                with contextlib.suppress(Exception):
                    writer.close()


def _track_path(main: Path, speaker: str) -> Path:
    return main.with_name(f"{main.stem}-{'desktop' if speaker == 'them' else 'mic'}.wav")


def _audio_family(main: Path) -> list[Path]:
    return [main, _track_path(main, "them"), _track_path(main, "you")]


def _session_files(session: dict[str, Any]) -> dict[str, Path]:
    if not session.get("audio_path"):
        return {}
    main = Path(session["audio_path"])
    return {"mix": main, "desktop": _track_path(main, "them"), "mic": _track_path(main, "you")}


def _retranscribe_tracks(session: dict[str, Any]) -> list[tuple[str, Path]]:
    """Which file belongs to which speaker. Older sessions only kept the microphone, in the main file."""
    files = _session_files(session)
    if not files:
        return []
    tracks = [(speaker, files[key]) for speaker, key in (("them", "desktop"), ("you", "mic")) if files[key].exists()]
    if tracks:
        return tracks
    if not files["mix"].exists():
        return []
    speaker = {"": "you", "mic": "you"}.get(session.get("source") or "", "them")
    return [(speaker, files["mix"])]


def _wav_seconds(path: Path) -> float:
    import wave

    with wave.open(str(path), "rb") as wav:
        return wav.getnframes() / float(wav.getframerate() or 1)


def _convert_to_wav(source: Path, target: Path) -> float:
    """Any audio or video file to 16 kHz mono WAV (decoded in a child process). Returns the duration in seconds."""
    convert_in_child(source, target)
    return _wav_seconds(target)
SESSION_TICK_S = 1.0  # how often the live audio is taken from the recorder
PREVIEW_INTERVAL_S = 0.5  # pause between live previews, one draft pass on the GPU takes about 0.3 s with the large model
PREVIEW_WINDOW_S = 10.0  # a preview only transcribes the newest seconds, so it stays cheap
PREVIEW_MIN_S = 1.0  # shorter speech is too little to show
PREVIEW_MAX_LAG_S = 3.0  # while finished segments wait this long for the model, previews pause: the final text has priority
DICTATION_TICK_S = 0.25  # how often the audio of a held key is cut and handed to the model
DICTATION_SEGMENT_MIN_S = 3.0  # dictation pieces are shorter than lecture segments, so text appears while speaking
DICTATION_SEGMENT_MAX_S = 12.0  # without a pause the piece is cut at the quietest moment before this
DICTATION_PAUSE_S = 0.5  # a pause this long ends a dictation piece
LIVE_TYPE_TICK_S = 0.05  # typing into the field: the next pass starts right after the last one (one takes ~0.7 s)
LIVE_TYPE_MIN_S = 0.5  # typing into the field: speech this long is enough for a first pass
# Parakeet takes no context, so it ends the sentence at every cut and sometimes mishears the words beside it. It is fast
# enough to cut only long dictations (shortest, longest piece); on the CPU less so, there the wait after release counts.
PARAKEET_GPU_PIECES_S = (20.0, 30.0)
PARAKEET_CPU_PIECES_S = (10.0, 15.0)
MIN_PIECE_S = 0.1  # shorter rests of a dictation are not worth a model pass
CLOUD_TICK_S = 0.1  # how often new audio goes to ElevenLabs
CLOUD_SLOW_S = 2.0  # no final text this long after the release: load the local model, it may be needed
CLOUD_TIMEOUT_S = 6.0  # no final text this long after the release: the local model takes over
CLOUD_IDLE_UNLOAD_MIN = 2.0  # with ElevenLabs the local model is only needed now and then, so it goes soon after use
CLOUD_DETAIL = "ElevenLabs · Cloud"
CPU_MODEL_NOTE = ("Achtung: Die Grafikkarte ist nicht nutzbar. Murmel nutzt das kleine CPU-Modell, "
                  "Transkripte werden ungenauer. NVIDIA-Treiber prüfen.")
IDLE_CHECK_S = 15.0  # how often the idle model is checked for unloading
LEVEL_INTERVAL_S = 0.1  # mean of the scaled block levels per window
ALLOWED_ORIGINS = {None, "null", "file://"}


@dataclass
class _Dictation:
    """One dictation while the key is held: the audio is cut at pauses and the finished pieces are transcribed while
    the user still speaks, so releasing the key only waits for the last piece."""

    segmenter: Segmenter
    live: bool  # show the text grey at the text cursor (overlay window)
    typer: livetype.LiveTyper | None = None  # type the finished pieces straight into the focused field instead
    preview_window_s: float = DICTATION_SEGMENT_MAX_S  # the provisional text covers the whole part that is not cut yet
    chunks: list[np.ndarray] = field(default_factory=list)  # the whole recording, for the WAV file
    pending: list[Segment] = field(default_factory=list)  # cut, not transcribed yet
    texts: list[str] = field(default_factory=list)  # transcribed pieces in order
    tail: str = ""  # provisional text of the part that is not cut yet
    typed_tail: str = ""  # words of the provisional text that were typed into the field (only grows until the cut)
    language: str = ""
    anchor: list[int] | None = None  # text cursor [x, y, w, h] in screen pixels
    anchor_tries: int = 0
    last_preview: float = 0.0
    failed: bool = False  # a piece failed while speaking; the rest waits for the release
    error: str = ""  # a piece failed after the release; the rest was pasted anyway
    stopping: bool = False
    task: asyncio.Task | None = None
    # Set while ElevenLabs recognizes this dictation. The audio is cut for the local model all the same: if the cloud
    # fails, `pending` holds the whole recording and the dictation goes on as a local one.
    cloud: elevenlabs.LiveTranscription | None = None
    stt_model: str = ""  # what recognized the text, for the history
    fallback: bool = False  # ElevenLabs was chosen, but the local model had to do it
    frozen: bool = False  # words of ElevenLabs are in the field: the local text replaces them only on release
    cancelled: bool = False  # Esc: nothing of it may be pasted or saved any more
    delivering: bool = False  # the finished text is going into the field: too late for Esc
    done: asyncio.Event = field(default_factory=asyncio.Event)  # after the release: delivered, saved and announced
    _decision: threading.Lock = field(default_factory=threading.Lock)  # Esc and the paste run in different threads

    def cancel(self) -> bool:
        """False when the text is already going into the field: then the dictation counts as finished."""
        with self._decision:
            self.cancelled = not self.delivering
            return self.cancelled

    def begin_delivery(self) -> bool:
        """The last moment for Esc. False when it came before."""
        with self._decision:
            self.delivering = not self.cancelled
            return self.delivering

    def feed(self, samples: np.ndarray) -> None:
        if samples.size:
            if self.cloud:
                self.cloud.feed(samples)
            self.chunks.append(samples)
            self.pending.extend(self.segmenter.feed(samples))

    @property
    def text(self) -> str:
        return " ".join(t for t in self.texts if t)

    @property
    def typing_text(self) -> str:
        """What the field shows while speaking: the finished pieces and the steady words of the newest part."""
        return " ".join(t for t in [*self.texts, self.typed_tail] if t)


def _new_dictation(live: bool, model: str = "", device: str = "") -> _Dictation:
    min_s, max_s = DICTATION_SEGMENT_MIN_S, DICTATION_SEGMENT_MAX_S
    if model == PARAKEET:
        min_s, max_s = PARAKEET_CPU_PIECES_S if device == "cpu" else PARAKEET_GPU_PIECES_S
    return _Dictation(Segmenter(min_s=min_s, max_s=max_s, pause_s=DICTATION_PAUSE_S), live, preview_window_s=max_s)


class Engine:
    def __init__(self) -> None:
        self.accounts = AccountStore(config.DATA_DIR)
        self.account = None
        self.account_dir: Path | None = None
        self.settings = config.load_settings(config.DATA_DIR / "machine.json")
        self.store: Store | None = None
        self.clients: set[ServerConnection] = set()
        self.state = "loading"
        self.state_detail = "Sprachmodell wird geladen …"
        self.hands_free = False
        self.transcriber = None
        self._told_note = ""  # the note about the model that the user has already seen
        self.loop: asyncio.AbstractEventLoop | None = None
        self._levels: list[list[float]] = []
        self._band_scalers = self._new_band_scalers()
        self._target: tuple[str, str] = ("", "")
        self._started_at = 0.0
        self.recorder = audio.Recorder(self._on_level)
        self._system_recorder = audio.Recorder(lambda _bands: None)  # Systemaudio, nur für Sitzungen
        self.ducker = ducking.Ducker(config.DATA_DIR / "duck_state.json")
        self.hotkey = HotkeyController(
            on_start=lambda: self._threadsafe(self.start_recording),
            on_stop=lambda: self._threadsafe(self.stop_recording),
            on_cancel=lambda: self._threadsafe(self.cancel_recording),
            on_hands_free=lambda: self._threadsafe(self._enter_hands_free),
        )
        self.session_hotkey = HotkeyController(
            on_start=lambda: self._threadsafe(self._session_toggle),
            on_stop=lambda: self._threadsafe(self._session_toggle),
            on_cancel=lambda: None,  # Esc must not discard a session
            on_hands_free=lambda: None,
        )
        self.session_id: int | None = None
        self._dictation: _Dictation | None = None
        self._finishing: _Dictation | None = None  # released, the text of ElevenLabs is still awaited; Esc cancels it
        self._checked_key: tuple[Path, bytes] | None = None  # account and hash of the ElevenLabs key that passed the check
        self._reload_due = False  # the speech recognition was changed during a dictation
        self._prefetch: asyncio.Task | None = None
        self._session_running = False
        self._session_task: asyncio.Task | None = None
        self._session_levels_task: asyncio.Task | None = None
        self._live: _LiveSession | None = None
        self._jobs: dict[int, asyncio.Task] = {}  # background re-runs and imports by session id

    # --- lifecycle ---------------------------------------------------------
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        output.enable_dpi_awareness()
        async with websockets.serve(self._handle_client, HOST, PORT, max_size=2**22):
            log.info("Engine lauscht auf ws://%s:%d", HOST, PORT)
            remembered = self.accounts.remembered()
            if remembered:
                self._activate(remembered)
            self.hotkey.configure(self.settings["hotkey"], self.settings["tap_for_hands_free"])
            self._configure_session_hotkey()
            await asyncio.to_thread(self.ducker.recover_leftover)
            asyncio.create_task(self._level_pump())
            asyncio.create_task(self._idle_unload_loop())
            await self._load_model()
            await asyncio.Future()

    # --- accounts ------------------------------------------------------------
    @property
    def settings_path(self) -> Path:
        return (self.account_dir or config.DATA_DIR) / ("settings.json" if self.account_dir else "machine.json")

    def _activate(self, account) -> None:
        if self.store:
            self.store.close()
        self.account = account
        self.account_dir = self.accounts.account_dir(account.id)
        self.settings = config.load_settings(self.account_dir / "settings.json")
        if self.settings["stt_engine"] != "local" and not secretstore.load_key(self.account_dir):
            self.settings = {**self.settings, "stt_engine": "local"}  # e.g. the folder came from another PC
        if not self.settings.get("user_name"):
            self.settings = {**self.settings, "user_name": account.name}
        self.store = Store(self.account_dir / "murmel.db")
        self.store.mark_interrupted_sessions()
        self._repair_session_audio()
        log.info("Account aktiv: %s", account.name)

    def _deactivate(self) -> None:
        if self.store:
            self.store.close()
        self.account = self.account_dir = self.store = None

    async def _after_account_change(self, previous: dict[str, Any]) -> None:
        if (previous["hotkey"], previous["tap_for_hands_free"]) != (self.settings["hotkey"], self.settings["tap_for_hands_free"]):
            self.hotkey.configure(self.settings["hotkey"], self.settings["tap_for_hands_free"])
        if previous["session_hotkey"] != self.settings["session_hotkey"]:
            self._configure_session_hotkey()
        await self.broadcast({"type": "account", "account": self.account.public() if self.account else None})
        await self.broadcast(self._state_msg())
        if any(previous[key] != self.settings[key] for key in ("stt_engine", "model", "device")):
            self._reload_model()

    def _require_store(self) -> Store:
        if not self.store:
            raise AuthError("Bitte melde dich zuerst an")
        return self.store

    def _require_no_session(self) -> None:
        if self.session_id is not None:
            raise ValueError("Bitte beende zuerst die laufende Sitzung")

    @property
    def _cloud_on(self) -> bool:
        return self.settings["stt_engine"] == "elevenlabs"

    def _reload_model(self) -> None:
        """Apply a changed speech recognition. A running dictation is finished with what it started with."""
        self._reload_due = self._dictation is not None or self.state == "processing"
        if not self._reload_due:
            asyncio.create_task(self._load_model())

    def _reload_model_if_due(self) -> None:
        if self._reload_due:
            self._reload_model()

    async def _rest_local_model(self) -> None:
        """ElevenLabs is chosen: keep the local model at hand, but out of memory. It loads itself when it is used."""
        wanted = (self.settings["model"], self.settings["device"])
        old = self.transcriber
        if getattr(old, "wanted", None) != wanted:
            self.transcriber = SttService(*wanted)
        await self._set_state("idle", CLOUD_DETAIL)
        in_use = old is self.transcriber and (self.session_id is not None or self._jobs)
        if hasattr(old, "unload") and not in_use:
            await asyncio.to_thread(old.unload)

    async def _load_model(self) -> None:
        """Start the model process for the current model; an older one keeps serving until the new one is ready."""
        if self._cloud_on:
            await self._rest_local_model()
            return
        await self._set_state("loading", "Sprachmodell wird geladen …")
        service = SttService(self.settings["model"], self.settings["device"])
        try:
            await asyncio.to_thread(service.load)
        except Exception as exc:  # noqa: BLE001
            log.exception("Modell konnte nicht geladen werden")
            if self._is_wanted(service):
                await self._set_state("error", f"Modell-Fehler: {exc}")
            return
        if not self._is_wanted(service):  # another model was chosen meanwhile; its own load reports the state
            await asyncio.to_thread(service.unload)
            return
        old, self.transcriber = self.transcriber, service
        if old is not None and hasattr(old, "unload"):
            await asyncio.to_thread(old.unload)
        await self._set_state("idle", f"{self.transcriber.model_name} · {self.transcriber.device.upper()}")
        self._told_note = ""  # chosen by the user just now: say it even if it is known
        await self._tell_model_note()

    async def _tell_model_note(self) -> None:
        """Warn once when the loaded model is not what the user expects, e.g. because the graphics card fails."""
        note = getattr(self.transcriber, "note", "") or (CPU_MODEL_NOTE if self._stt_info()["fallback"] else "")
        if note and note != self._told_note:
            await self.broadcast({"type": "notice", "warning": True, "text": note})
        self._told_note = note

    def _is_wanted(self, service: SttService) -> bool:
        return not self._cloud_on and service.wanted == (self.settings["model"], self.settings["device"])

    def _model_ready(self) -> bool:
        """True when a transcription can start right away, without loading the model first."""
        return self.transcriber is not None and getattr(self.transcriber, "loaded", True)

    def _prefetch_model(self) -> None:
        """Load an unloaded model in the background, so it loads while the user is already speaking."""
        t = self.transcriber
        if t is None:
            return
        if hasattr(t, "last_used"):
            t.last_used = time.monotonic()  # in use now, the idle check must not end it
        if getattr(t, "loaded", True) or self._prefetch and not self._prefetch.done():
            return
        self._prefetch = asyncio.create_task(self._prefetch_run(t))

    async def _prefetch_run(self, t) -> None:
        try:
            await asyncio.to_thread(t.load)
        except Exception:  # noqa: BLE001 - the transcription that needs it reports the error
            log.exception("Sprachmodell konnte nicht geladen werden")
            return
        if t is self.transcriber:
            await self._tell_model_note()  # the graphics card can fail only now, long after the first start

    async def _idle_unload_loop(self) -> None:
        """Ends the model process after the chosen idle time, so Murmel uses little memory while not dictating."""
        while True:
            await asyncio.sleep(IDLE_CHECK_S)
            try:
                minutes = float(self.settings.get("model_idle_unload_min") or 0)
                if self._cloud_on:
                    minutes = CLOUD_IDLE_UNLOAD_MIN
                t = self.transcriber
                if minutes <= 0 or t is None or not hasattr(t, "unload_if_idle") or not t.loaded:
                    continue
                if self.recorder.active or self.session_id is not None or self._jobs or self.state not in ("idle", "error"):
                    continue
                if not await asyncio.to_thread(t.unload_if_idle, minutes * 60):
                    continue
                if self.recorder.active or self.session_id is not None:
                    self._prefetch_model()  # started while the model was ending: load it again right away
                elif self.state == "idle":
                    paused = "Sprachmodell pausiert, lädt beim nächsten Diktat"
                    await self._set_state("idle", CLOUD_DETAIL if self._cloud_on else paused)
            except Exception:  # noqa: BLE001 - the check runs again next time
                log.exception("Entladen des Sprachmodells fehlgeschlagen")

    def _threadsafe(self, coro_fn: Callable[[], Awaitable[None]]) -> None:
        if self.loop:
            asyncio.run_coroutine_threadsafe(coro_fn(), self.loop)

    # --- recording flow ----------------------------------------------------
    async def start_recording(self) -> None:
        if self.session_id is not None:
            self.hotkey.set_recording(False)
            await self.broadcast({"type": "notice", "text": "Während einer Sitzung ist Diktieren gesperrt."})
            return
        if self.state not in ("idle", "error") or not self.transcriber:
            self.hotkey.set_recording(False)
            return
        if not self.store:
            self.hotkey.set_recording(False)
            await self.broadcast({"type": "notice", "text": "Bitte melde dich in Murmel an, um zu diktieren."})
            return
        try:
            self._target = output.foreground_app()
            if self.settings["copy_fallback"]:
                # warm-up: Electron apps only expose their text fields after the first UI Automation query
                asyncio.get_running_loop().run_in_executor(None, output.focused_text_input)
            self._band_scalers = self._new_band_scalers()
            self.recorder.start(self.settings.get("mic_device"))
            if self.settings.get("duck_audio"):
                self.ducker.duck(float(self.settings.get("duck_level", ducking.DEFAULT_FACTOR)))
            self._started_at = time.monotonic()
            self.hands_free = False
            # The dictation exists before the first await: a release or Esc that is already waiting finds it.
            dictation = self._dictation = self._begin_dictation()
        except Exception as exc:  # noqa: BLE001
            log.exception("Aufnahme-Start fehlgeschlagen")
            self.recorder.stop()  # without a dictation neither the release nor Esc would switch the microphone off
            self.ducker.restore()
            self.hotkey.set_recording(False)
            await self._set_state("error", f"Aufnahme nicht gestartet: {exc}")
            return
        await self._set_state("recording")
        if dictation.fallback and not dictation.cancelled:
            await self._tell_fallback(elevenlabs.ElevenLabsError("no_key"))

    def _begin_dictation(self) -> _Dictation:
        cloud = self._start_cloud()
        if not cloud:
            self._prefetch_model()
        live = bool(self.settings.get("dictation_live_text", True))
        # A key combination stays held while speaking: Ctrl+V with Win still down would be another shortcut,
        # so combinations get the grey preview instead.
        single_key = len(validate_hotkey(self.settings["hotkey"])) == 1
        typing = live and single_key and self.settings.get("dictation_live_mode", "type") == "type"
        t = self.transcriber
        dictation = _new_dictation(live and not typing, t.model_name, t.device)
        dictation.cloud = cloud
        dictation.fallback = self._cloud_on and not cloud
        if typing:
            dictation.typer = livetype.LiveTyper(output.foreground_window())
        dictation.task = asyncio.create_task(self._cloud_loop(dictation) if cloud else self._dictation_loop(dictation))
        return dictation

    def _take_audio(self, d: _Dictation) -> None:
        """The microphone belongs to the current dictation only. A loop of any other one ends here, so it can never
        take the audio of a later recording or of a session."""
        if self._dictation is not d:
            d.stopping = True
        if not d.stopping:
            d.feed(self.recorder.drain())

    # --- dictation with ElevenLabs -------------------------------------------
    def _start_cloud(self) -> elevenlabs.LiveTranscription | None:
        """Connect in the background; the audio waits until the connection stands."""
        key = secretstore.load_key(self.account_dir) if self._cloud_on else None
        if not key:
            return None
        return elevenlabs.LiveTranscription(key, self.settings["language"], self._require_store().vocabulary())

    async def _cloud_loop(self, d: _Dictation) -> None:
        """While the key is held: send the audio, show the text that comes back. When ElevenLabs fails, the dictation
        goes on as a local one."""
        feeder = asyncio.create_task(self._cloud_feed(d))  # typing takes a while, the audio must not wait for it
        if d.live:
            d.anchor = await asyncio.to_thread(output.caret_rect)
        shown = 0
        while not d.stopping and not d.cloud.error:
            await asyncio.sleep(LIVE_TYPE_TICK_S)
            if d.stopping or d.cloud.revision == shown or not (d.live or d.typer):
                continue
            shown = d.cloud.revision
            try:
                await self._cloud_show(d)
            except Exception:  # noqa: BLE001 - the release brings the whole text anyway
                log.exception("Live-Text nicht gezeigt")
        if d.stopping:
            return
        await self._use_local_model(d)
        await feeder
        await self._dictation_loop(d)

    async def _cloud_feed(self, d: _Dictation) -> None:
        while not d.stopping and d.cloud:
            await asyncio.sleep(CLOUD_TICK_S)
            if d.cloud:
                self._take_audio(d)

    async def _cloud_show(self, d: _Dictation) -> None:
        committed = list(d.cloud.committed)
        finished = len(committed) > len(d.texts)
        if finished:
            d.typed_tail = ""
        d.texts, d.tail = committed, d.cloud.partial
        if not d.typer:
            await self._dictation_show(d)
            return
        d.typed_tail = livetype.grow_tail(d.typed_tail, textproc.strip_hallucinations(d.tail))
        rewrite_max = livetype.PIECE_REWRITE_MAX if finished else livetype.LIVE_REWRITE_MAX
        await asyncio.to_thread(self._type_live, d, rewrite_max)
        if not d.typer:  # no field Murmel can read back: the grey preview takes over
            await self._dictation_show(d)

    async def _use_local_model(self, d: _Dictation) -> None:
        """ElevenLabs failed: transcribe the whole recording locally. Its words may already be in the field; they stay
        until the release, where the finished local text replaces them, so nothing appears twice."""
        error, d.cloud = d.cloud.error, None
        d.texts, d.tail, d.typed_tail = [], "", ""
        d.fallback = True
        d.frozen = bool(d.typer and d.typer.typed)
        self._prefetch_model()
        await self._tell_fallback(error)

    async def _tell_fallback(self, error: elevenlabs.ElevenLabsError) -> None:
        log.warning("ElevenLabs fällt aus (%s), das lokale Modell übernimmt", error.kind)
        await self.broadcast({
            "type": "notice", "warning": True, "text": f"{error} Dieses Diktat wandelt das Modell auf deinem PC um.",
        })

    async def _await_cloud(self, d: _Dictation) -> None:
        """After the release: take the final text of ElevenLabs, or hand the recording to the local model."""
        waited = time.perf_counter()
        if not await d.cloud.settled(CLOUD_SLOW_S) and not d.cancelled:
            self._prefetch_model()
        try:
            text = await d.cloud.result(max(0.0, CLOUD_TIMEOUT_S - (time.perf_counter() - waited)))
        except elevenlabs.ElevenLabsError:
            if d.cancelled:
                return
            await self._use_local_model(d)
            if d.cancelled:
                return
            await self._set_state("processing", "" if self._model_ready() else "Sprachmodell wird geladen …")
            return
        d.texts, d.pending, d.segmenter = [text] if text else [], [], Segmenter()  # nothing left for the local model
        d.stt_model = elevenlabs.MODEL_ID

    def _rescue_audio(self, samples: np.ndarray) -> str:
        """Neither ElevenLabs nor the local model could do it: keep the recording, whatever the settings say."""
        path = self.account_dir / "audio" / f"nicht-erkannt-{int(time.time() * 1000)}.wav"
        audio.save_wav(samples, path)
        return f"Die Aufnahme liegt im Datenordner unter {path}. Du kannst sie unter Notizen importieren."

    async def _dictation_loop(self, d: _Dictation) -> None:
        """While the key is held: cut the audio at pauses, transcribe the finished pieces, show the text at the cursor.
        Finished pieces come first; the provisional text of the newest words only runs when nothing else waits."""
        if d.live:
            d.anchor = await asyncio.to_thread(output.caret_rect)
        while not d.stopping:
            await asyncio.sleep(LIVE_TYPE_TICK_S if d.typer else DICTATION_TICK_S)
            self._take_audio(d)
            if d.stopping:
                break
            if d.failed:
                continue
            try:
                if d.pending:
                    await self._dictation_commit(d)
                elif (d.live or d.typer) and not d.frozen and self._model_ready() and self._preview_due(d):
                    await self._dictation_preview(d)
            except Exception:  # noqa: BLE001 - the release transcribes what is left and reports errors
                log.exception("Zwischentranskription fehlgeschlagen, der Rest folgt beim Loslassen")
                d.failed = True

    async def _dictation_commit(self, d: _Dictation) -> None:
        text = await asyncio.to_thread(self._transcribe_piece, d, d.pending[0].samples, self.settings["beam_size"])
        d.pending.pop(0)  # only after success: a failed piece is tried again on release
        if text:
            d.texts.append(text)
        d.tail = ""  # the provisional text covered this piece; the next preview shows what follows
        d.typed_tail = ""
        if d.typer:
            # A finished piece is the better transcript of its words: it may correct them now, while they are recent.
            await asyncio.to_thread(self._type_live, d, livetype.PIECE_REWRITE_MAX)
        if not d.typer:
            await self._dictation_show(d)

    def _type_live(self, d: _Dictation, rewrite_max: int = livetype.LIVE_REWRITE_MAX) -> None:
        """Type the text so far into the focused field. Without a text field Murmel can read back, it falls back to
        the grey overlay: blind keystrokes could do anything there, and a correction could not be checked."""
        typer = d.typer
        if d.stopping or d.frozen or typer is None or typer.broken:
            return
        if not typer.typed and not livetype.field_ready():
            livetype.release(typer)  # words already taken back again went through the clipboard
            d.typer, d.live = None, True
            return
        if not d.typing_text and not typer.typed:
            return
        # Without any text left (the piece was only noise), provisional words already typed are taken back.
        target = livetype.while_speaking(self._process_text(d.typing_text, polish=False).text) if d.typing_text else ""
        # While speaking only the last word may change; bigger corrections wait for the release.
        livetype.edit_field(typer, livetype.live_target(typer.typed, target, rewrite_max), self.settings["restore_clipboard"])

    @staticmethod
    def _preview_due(d: _Dictation) -> bool:
        return d.typer is not None or time.monotonic() - d.last_preview >= PREVIEW_INTERVAL_S

    async def _dictation_preview(self, d: _Dictation) -> None:
        """Transcribe the part that is not cut yet. Typing puts its steady words into the field, the overlay shows
        all of it grey."""
        d.last_preview = time.monotonic()
        min_s = LIVE_TYPE_MIN_S if d.typer else PREVIEW_MIN_S
        _start, tail = d.segmenter.pending(int(d.preview_window_s * audio.SAMPLE_RATE))
        if tail.size < int(min_s * audio.SAMPLE_RATE) or audio.is_silent(tail):
            return
        text = await asyncio.to_thread(self._transcribe_piece, d, tail, 1, True)
        if d.stopping:
            return
        if d.typer:
            # Whisper invents phrases on breath and noise ("Vielen Dank fürs Zuschauen"): they never go into a field.
            grown = livetype.grow_tail(d.typed_tail, textproc.strip_hallucinations(text))
            if grown != d.typed_tail:
                d.typed_tail = grown
                await asyncio.to_thread(self._type_live, d)
            return
        d.tail = text
        await self._dictation_show(d)

    def _transcribe_piece(self, d: _Dictation, samples: np.ndarray, beam_size: int, draft: bool = False) -> str:
        """One part of a dictation, with the text before it as context so the sentence continues across the cut."""
        if samples.size < int(MIN_PIECE_S * audio.SAMPLE_RATE) or audio.is_silent(samples):
            return ""
        vocabulary = self._require_store().vocabulary()
        # The cut is not the end of a thought: with "..." at the end of the context Whisper starts a new sentence.
        context = textproc.strip_trailing_ellipsis(d.text)
        extra = {"context": context} if context else {}
        extra |= {"draft": True} if draft else {}
        result = self.transcriber.transcribe(samples, self.settings["language"], beam_size, vocabulary, **extra)
        d.language = result.language or d.language
        return result.text.strip()

    async def _dictation_show(self, d: _Dictation) -> None:
        if not d.live or d.stopping:
            return
        if d.anchor is None and d.anchor_tries < 1:  # Chromium apps answer only after a first UI Automation query
            d.anchor_tries += 1
            d.anchor = await asyncio.to_thread(output.caret_rect)
            if d.stopping:
                return
        tidy = textproc.remove_fillers if self.settings.get("remove_fillers") else str.strip
        await self.broadcast({
            "type": "dictation_live", "text": tidy(d.text), "tail": tidy(d.tail), "anchor": d.anchor,
        })

    async def _end_dictation_loop(self, d: _Dictation) -> None:
        """Let the loop finish its current step; cancelling it would throw away a piece that is being transcribed."""
        d.stopping = True
        if d.task:
            with contextlib.suppress(Exception):
                await d.task

    async def _release_typer_later(self, d: _Dictation, cancelled: bool) -> None:
        """After the loop has typed its last piece: give the clipboard back. Typed text is never deleted here:
        Esc may have moved the focus, and Backspace there could hit something else."""
        await self._end_dictation_loop(d)
        if not d.typer:
            return
        livetype.release(d.typer)
        if cancelled and d.typer.typed:
            await self.broadcast({
                "type": "notice", "text": "Abgebrochen. Der schon geschriebene Text bleibt stehen, mit Strg+Z nimmst du ihn zurück.",
            })

    async def _clear_live(self) -> None:
        await self.broadcast({"type": "dictation_live", "text": "", "tail": "", "anchor": None})

    async def _enter_hands_free(self) -> None:
        self.hands_free = True
        await self._set_state(self.state)

    async def cancel_recording(self) -> None:
        d = self._dictation or self._finishing
        if d and not d.cancel():
            return  # its text is going into the field already, so it is finished and announced as usual
        if self._dictation:  # otherwise the microphone belongs to a session
            self.recorder.stop()
        self._dictation = self._finishing = None
        if d:
            d.stopping = True  # the loop ends after its current step; Esc does not wait for it
            if d.cloud:
                d.cloud.abort()
            await self._clear_live()
            if d.typer:
                d.typer.aborted = True  # a Backspace still going out stops at the next key
                asyncio.create_task(self._release_typer_later(d, cancelled=True))
        self.ducker.restore()
        self.hotkey.set_recording(False)
        self.hotkey.set_esc_after_release(False)
        await self._set_state("idle", "Abgebrochen")
        self._reload_model_if_due()

    async def _end_dictation(self) -> None:
        """Before the account changes: cancel the dictation. If its text is going into the field already, wait until
        it is saved in the history of the account it belongs to."""
        d = self._dictation or self._finishing
        if d:
            await self.cancel_recording()
            if d.delivering:
                await d.done.wait()

    async def stop_recording(self) -> None:
        d, self._dictation = self._dictation, None
        if not d:
            return
        try:
            await self._finish_recording(d)
        finally:
            d.done.set()
            self._reload_model_if_due()

    async def _finish_recording(self, d: _Dictation) -> None:
        released = time.perf_counter()
        d.stopping = True  # before the next await, so the loop takes no more audio
        d.feed(self.recorder.stop())
        self.ducker.restore()
        self.hotkey.set_recording(False)
        samples = np.concatenate(d.chunks) if d.chunks else np.zeros(0, dtype=np.float32)
        duration = samples.size / audio.SAMPLE_RATE
        if duration < MIN_DURATION_S or audio.is_silent(samples):
            if d.cloud:
                d.cloud.abort()
            await self._clear_live()  # the loop ends on its own, nothing waits for it
            if d.typer:
                asyncio.create_task(self._release_typer_later(d, cancelled=False))
            await self._set_state("idle", "Nichts gehört")
            return
        if d.cloud:
            d.cloud.finish()  # first of all: every moment before this is waiting time
        if d.cloud or d.fallback:
            self._finishing = d
            self.hotkey.set_esc_after_release(True)
        await self._set_state("processing", "" if d.cloud or self._model_ready() else "Sprachmodell wird geladen …")
        await self._end_dictation_loop(d)
        if d.cloud and not d.cancelled:
            await self._await_cloud(d)
        if d.cancelled:  # Esc has already tidied up, and the next dictation may be running
            return
        if last := d.segmenter.flush():
            d.pending.append(last)
        loop = asyncio.get_running_loop()

        def clear_before_paste() -> None:  # the grey text must not cover the real one
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._clear_live(), loop).result(timeout=0.5)

        try:
            item = await asyncio.to_thread(self._finish_dictation, d, samples, duration, released, clear_before_paste)
        except Exception as exc:  # noqa: BLE001
            log.exception("Verarbeitung fehlgeschlagen")
            if d.cancelled:
                return
            kept = f" {self._rescue_audio(samples)}" if d.fallback else ""
            await self._clear_live()
            await self._set_state("error", f"Fehler: {exc}{kept}")
            return
        finally:
            if d.typer:
                livetype.release(d.typer)
            if self._finishing is d:
                self._finishing = None
                self.hotkey.set_esc_after_release(False)
        if d.cancelled:
            return
        if d.error and d.fallback and item and not item["audio_path"]:
            d.error = f"{d.error}. {self._rescue_audio(samples)}"
        await self._clear_live()
        await self._announce_dictation(d, item)

    async def _announce_dictation(self, d: _Dictation, item: dict[str, Any] | None) -> None:
        if not item:
            await self._set_state("idle", "Nichts erkannt")
            return
        if d.typer and d.typer.broken and d.typer.typed:  # something was typed live, the end could not follow
            await self.broadcast({"type": "notice", "warning": True, "text": livetype.broken_notice(d.typer)})
        if d.error:
            await self.broadcast({
                "type": "notice", "warning": True,
                "text": f"Ein Teil des Diktats fehlt ({d.error})."
                        + (" Das Audio ist im Verlauf gespeichert." if item.get("audio_path") else ""),
            })
        await self.broadcast({"type": "transcript", "item": item})
        if not item["pasted"]:
            await self.broadcast({"type": "copy_panel", "text": item["text"]})
        await self._set_state("idle", f"{item['words']} Wörter · {item['process_ms']} ms")

    def _finish_dictation(
        self, d: _Dictation, samples, duration: float, released: float, before_paste: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Transcribe what was not done while speaking (usually only the last piece), then paste the whole text.
        A piece that fails does not cost the others: what was recognized is still pasted, the error is reported."""
        failure: Exception | None = None
        while d.pending and not d.cancelled:
            try:
                text = self._transcribe_piece(d, d.pending[0].samples, self.settings["beam_size"])
            except Exception as exc:  # noqa: BLE001
                log.exception("Diktat-Stück nicht transkribiert")
                failure, text = failure or exc, ""
            d.pending.pop(0)
            if text:
                d.texts.append(text)
        if not d.text:
            if failure:
                raise failure
            return None
        if failure:
            d.error = str(failure)
        return self._deliver(
            d.text, d.language or self.settings["language"], samples, duration, released, before_paste=before_paste,
            typer=d.typer if d.typer and d.typer.typed else None,  # nothing typed yet: the normal paste
            stt_model=d.stt_model, stt_fallback=d.fallback, begin_delivery=d.begin_delivery,
        )

    def _transcribe_and_paste(self, samples, duration: float, paste: bool = True) -> dict[str, Any] | None:
        """The whole recording in one model pass (self-test via api_transcribe_wav)."""
        started = time.perf_counter()
        s = self.settings
        result = self.transcriber.transcribe(samples, s["language"], s["beam_size"], self._require_store().vocabulary())
        if not result.text:
            return None
        return self._deliver(result.text, result.language, samples, duration, started, paste)

    def _deliver(
        self, raw: str, language: str, samples, duration: float, started: float, paste: bool = True,
        before_paste: Callable[[], None] | None = None, typer: livetype.LiveTyper | None = None,
        stt_model: str = "", stt_fallback: bool = False, begin_delivery: Callable[[], bool] = lambda: True,
    ) -> dict[str, Any] | None:
        """Text pipeline, paste, history. started: when the user let go, so process_ms is the wait they felt: until the
        text is in the field, whatever recognized it. stt_model: empty for the local model.
        begin_delivery: False when Esc came first; then nothing is pasted and nothing saved.
        typer: text already typed while speaking; then only its end is corrected instead of pasting everything."""
        s = self.settings
        store = self._require_store()
        app, title = self._target
        category = output.categorize(app, title, s["style_apps"])
        processed = self._process_text(raw, polish=True)
        if not processed.text:
            return None
        into_field = paste and (typer is not None or not (s["copy_fallback"] and not output.focused_text_input()))
        if not begin_delivery():
            return None
        if typer:
            pasted = paste and livetype.edit_field(typer, processed.text, s["restore_clipboard"])
        else:
            pasted = into_field
            if pasted:
                if before_paste:
                    before_paste()
                output.paste_text(processed.text, s["restore_clipboard"])
        process_ms = int((time.perf_counter() - started) * 1000)  # saving the audio below is no wait for the user
        audio_path = None
        if s["keep_audio"] and self.account_dir:
            path = self.account_dir / "audio" / f"{int(time.time() * 1000)}.wav"
            audio.save_wav(samples, path)
            audio_path = str(path)
        item = store.add_transcript({
            "raw_text": raw, "text": processed.text, "words": textproc.count_words(processed.text),
            "duration_s": round(duration, 2), "process_ms": process_ms,
            "app": app, "window_title": title[:200], "category": category,
            "language": language, "audio_path": audio_path,
            "fixes_words": processed.fixes_words, "fixes_dict": processed.fixes_dict,
            "stt_model": stt_model or self.transcriber.model_name, "stt_fallback": stt_fallback,
        })
        item["pasted"] = pasted
        self._prune_audio(store)
        return item

    def _process_text(self, raw: str, polish: bool) -> pipeline.PipelineResult:
        """Raw Whisper text to the text for the target app. Live typing skips the LLM: it is slow, and its result
        could reword what is already in the field."""
        s = self.settings
        store = self._require_store()
        app, title = self._target
        category = output.categorize(app, title, s["style_apps"])
        return pipeline.process(
            raw, category, s, store.corrections(), store.snippets(), store.vocabulary(), llm.polish if polish else None,
            style.build_context(store.style_edits(category)),
        )

    @staticmethod
    def _prune_audio(store: Store) -> None:
        for transcript_id, path in store.audio_paths_beyond(KEEP_AUDIO_FILES):
            Path(path).unlink(missing_ok=True)
            store.clear_audio_path(transcript_id)

    # --- sessions (long recordings) ------------------------------------------
    @staticmethod
    def _check_hotkeys(settings: dict[str, Any]) -> None:
        dictation = set(validate_hotkey(settings["hotkey"]))
        session_hotkey = (settings.get("session_hotkey") or "").strip()
        if not session_hotkey:
            return
        if set(validate_hotkey(session_hotkey)) == dictation:
            raise ValueError("Die Sitzungs-Taste muss sich von der Diktier-Taste unterscheiden")

    def _configure_session_hotkey(self) -> None:
        hotkey = (self.settings.get("session_hotkey") or "").strip()
        if not hotkey:
            self.session_hotkey.unhook()
            return
        try:
            self.session_hotkey.configure(hotkey, tap_for_hands_free=True)
        except ValueError:
            log.warning("Ungültiger Sitzungs-Hotkey: %s", hotkey)
            self.session_hotkey.unhook()

    async def _session_toggle(self) -> None:
        try:
            if self.session_id is None:
                await self.api_session_start()
            else:
                await self.api_session_stop()
        except Exception as exc:  # noqa: BLE001 - the hotkey has no caller to return the error to
            self.session_hotkey.set_recording(False)
            await self.broadcast({"type": "notice", "text": str(exc)})

    # --- session lifecycle ---------------------------------------------------
    def _session_source(self, source: str | None) -> str:
        source = source or self.settings.get("session_source") or "both"
        if source not in SESSION_SOURCES:
            raise ValueError(f"Unbekannte Quelle: {source}")
        if source == "both" and not self.settings.get("session_system_audio", True):
            return "mic"  # older setting: system audio switched off
        return source

    async def api_session_start(
        self, title: str = "", language: str | None = None, terms: str = "", source: str | None = None,
        live: bool | None = None,
    ) -> dict[str, Any]:
        store = self._require_store()
        if self.session_id is not None:
            raise ValueError("Es läuft schon eine Sitzung")
        if not self.transcriber or self.state not in ("idle", "error"):
            raise ValueError("Bitte warte, bis Murmel bereit ist")
        source = self._session_source(source)
        language = (language or self.settings["language"]).strip()
        terms = ", ".join(t for t in (x.strip() for x in re.split(r"[,;\n]", terms or "")) if t)
        started = time.time()
        name = title.strip() or time.strftime("Sitzung %d.%m.%Y %H:%M", time.localtime(started))
        session = store.create_session(name, started, language, source=source, terms=terms)
        live_text = self.settings.get("session_live_text", True) if live is None else bool(live)
        live = _LiveSession(session["id"], source, language, [t.strip() for t in terms.split(",") if t.strip()], live_text)
        notices: list[str] = []
        try:
            if source in ("both", "desktop"):
                try:
                    self._system_recorder.start(loopback=True)
                except Exception as exc:
                    raise ValueError(
                        f"Desktop-Audio konnte nicht starten: {exc}. Prüfe, ob ein Wiedergabegerät aktiv ist."
                    ) from exc
                live.streams.append(_SessionStream("them", self._system_recorder, Segmenter()))
            if source in ("both", "mic"):
                try:
                    self.recorder.start(self.settings.get("mic_device"), fill_gaps=True)
                except Exception as exc:
                    if source == "mic":
                        raise ValueError(f"Aufnahme konnte nicht starten: {exc}") from exc
                    log.exception("Mikrofon konnte nicht starten, Sitzung läuft nur mit Desktop-Audio")
                    notices.append(f"Mikrofon nicht verfügbar ({exc}), aufgenommen wird nur das Desktop-Audio.")
                else:
                    live.streams.insert(0, _SessionStream("you", self.recorder, Segmenter()))
            self._open_session_audio(live)
        except Exception as exc:
            for stream in live.streams:
                with contextlib.suppress(Exception):
                    stream.recorder.stop()
            live.close_audio()
            store.finish_session(session["id"], time.time(), "error")
            raise exc if isinstance(exc, ValueError) else ValueError(f"Aufnahme konnte nicht starten: {exc}") from exc
        self.session_id = session["id"]
        self._live = live
        self._session_running = True
        self.session_hotkey.set_recording(True)
        self._prefetch_model()
        self._session_task = asyncio.create_task(self._session_loop(live))
        self._session_levels_task = asyncio.create_task(self._session_level_loop(live))
        await self._broadcast_session(session["id"])
        for text in notices:
            await self.broadcast({"type": "notice", "text": text})
        return self._session_payload(session["id"])

    async def api_session_stop(self) -> dict[str, Any]:
        if self.session_id is None or self._session_task is None:
            raise ValueError("Es läuft keine Sitzung")
        session_id = self.session_id
        self._session_running = False
        self.session_hotkey.set_recording(False)
        await self._session_task
        return self._session_payload(session_id)

    def _open_session_audio(self, live: "_LiveSession") -> None:
        """Mixed track (the session's main file) plus one file per source, all crash-safe."""
        if not (self.settings.get("session_keep_audio") and self.account_dir):
            return
        main = self.account_dir / "audio" / f"session-{live.id}.wav"
        live.mix = audio.WavWriter(main)
        if len(live.streams) > 1:
            for stream in live.streams:
                live.tracks[stream.speaker] = audio.WavWriter(_track_path(main, stream.speaker))
        self._require_store().set_session_audio(live.id, str(main))

    async def _session_loop(self, live: "_LiveSession") -> None:
        """Capture only: drain, write audio, cut segments. Transcription runs in its own worker, so a slow
        transcription never delays the audio files or the watchdog."""
        store = self._require_store()
        worker = asyncio.create_task(self._session_worker(live))
        status = "done"
        failures = 0
        try:
            while self._session_running:
                await asyncio.sleep(SESSION_TICK_S)
                try:
                    self._session_capture(live, final=False)
                    await self._session_watchdog(live)
                    for stream in live.streams:
                        self._session_preview_soon(live, stream)
                    if failures:
                        failures = 0
                        await self._session_clear(live, "loop_error")
                except Exception as exc:  # noqa: BLE001 - one bad tick must not end a lecture
                    failures += 1
                    log.exception("Fehler in der Sitzungsschleife (%d in Folge)", failures)
                    if failures == 1:
                        await self._session_warn(live, "loop_error", f"Kurzer Aufnahmefehler: {exc}. Die Aufnahme läuft weiter.")
                    if failures >= MAX_TICK_FAILURES:
                        raise
            self._session_capture(live, final=True)
        except Exception:  # noqa: BLE001 - keep the engine alive, keep what was recorded
            log.exception("Sitzung fehlgeschlagen")
            status = "interrupted"
        finally:
            for stream in live.streams:
                if stream.recorder.active:
                    with contextlib.suppress(Exception):
                        stream.recorder.stop()
            live.close_audio()
        live.finishing = True
        store.set_session_ended(live.id, time.time())
        await self.broadcast({"type": "session_finishing", "session_id": live.id, "remaining_s": round(live.queued_s, 1)})
        live.queue.put_nowait(None)
        try:
            await worker
        except Exception:  # noqa: BLE001
            log.exception("Transkription der Sitzung fehlgeschlagen")
            status = "interrupted"
        if self._session_levels_task:
            self._session_levels_task.cancel()
        if live.device_task and not live.device_task.done():
            live.device_task.cancel()
        store.set_session_status(live.id, status)
        self.session_id = None
        self._live = None
        self._prune_session_audio(store)
        await self._broadcast_session(live.id)

    def _session_capture(self, live: "_LiveSession", final: bool) -> None:
        drained = {}
        for stream in live.streams:
            samples = stream.recorder.stop() if final else stream.recorder.drain()
            drained[stream.speaker] = samples
            writer = live.tracks.get(stream.speaker)
            if writer:
                writer.write(samples)
            segments = stream.segmenter.feed(samples)
            if final and (last := stream.segmenter.flush()):
                segments.append(last)
            for segment in segments:
                live.enqueue(stream.speaker, segment)
        live.write_mix(drained, final)

    async def _session_worker(self, live: "_LiveSession") -> None:
        """Transcribes the queued segments one by one. A failing segment is skipped, the next ones still run;
        the audio is kept, so 'Transkript neu erzeugen' can fill the gap later."""
        while (item := await live.queue.get()) is not None:
            speaker, segment = item
            try:
                await self._session_save(live, speaker, segment)
                if live.transcribe_failed:
                    live.transcribe_failed = False
                    await self._session_clear(live, "transcribe_error")
            except Exception as exc:  # noqa: BLE001 - keep transcribing the rest of the lecture
                log.exception("Abschnitt %.0f-%.0f s nicht transkribiert", segment.start_s, segment.end_s)
                if not live.transcribe_failed:
                    live.transcribe_failed = True
                    await self._session_warn(
                        live, "transcribe_error",
                        f"Ein Abschnitt konnte nicht transkribiert werden ({exc}). Das Audio ist gespeichert, "
                        "nach der Aufnahme hilft „Transkript neu erzeugen“.",
                    )
            finally:
                live.queued_s = max(0.0, live.queued_s - (segment.end_s - segment.start_s))

    async def _session_warn(self, live: "_LiveSession", kind: str, text: str) -> None:
        await self.broadcast({"type": "session_warning", "session_id": live.id, "kind": kind, "text": text})

    async def _session_clear(self, live: "_LiveSession", kind: str) -> None:
        await self.broadcast({"type": "session_warning", "session_id": live.id, "kind": "clear", "clears": kind})

    def _session_preview_soon(self, live: "_LiveSession", stream: "_SessionStream") -> None:
        """Provisional text for the speech that is not cut yet; runs in the background and never overlaps itself."""
        if not live.preview or live.finishing or stream.preview_task and not stream.preview_task.done():
            return
        if live.queued_s > PREVIEW_MAX_LAG_S:  # the model is busy with finished segments, they come first
            return
        stream.preview_task = asyncio.create_task(self._session_preview(live, stream))

    async def _session_preview(self, live: "_LiveSession", stream: "_SessionStream") -> None:
        now = time.monotonic()
        if now - stream.last_preview < PREVIEW_INTERVAL_S:
            return
        stream.last_preview = now
        start_s, tail = stream.segmenter.pending(int(PREVIEW_WINDOW_S * audio.SAMPLE_RATE))
        text = ""
        if tail.size >= int(PREVIEW_MIN_S * audio.SAMPLE_RATE) and not audio.is_silent(tail):
            text = await asyncio.to_thread(self._transcribe_session_segment, live, tail, True)
        await self.broadcast({
            "type": "session_preview", "session_id": live.id, "speaker": stream.speaker,
            "start_s": start_s, "text": text,
        })

    async def _session_save(self, live: "_LiveSession", speaker: str, segment: Segment) -> None:
        if segment.end_s - segment.start_s < MIN_DURATION_S:  # too short to transcribe reliably
            return
        text = await asyncio.to_thread(self._transcribe_session_segment, live, segment.samples)
        if not text:
            return
        row = self._require_store().add_session_segment(live.id, segment.start_s, segment.end_s, text, speaker=speaker)
        await self.broadcast({"type": "session_segment", "session_id": live.id, "segment": row})

    def _transcribe_session_segment(
        self, live: "_LiveSession | _JobContext", samples: np.ndarray, draft: bool = False,
    ) -> str:
        s = self.settings
        store = self._require_store()
        vocabulary = [*live.terms, *store.vocabulary()]
        extra = {"draft": True} if draft else {}
        beam_size = 1 if draft else s["beam_size"]
        result = self.transcriber.transcribe(samples, live.language, beam_size, vocabulary, strict=True, **extra)
        text = textproc.strip_hallucinations(result.text)
        text = textproc.remove_fillers(text) if s["remove_fillers"] else text
        return textproc.apply_corrections(text, store.corrections()).strip()

    # --- session watchdog and meters ------------------------------------------
    async def _session_watchdog(self, live: "_LiveSession") -> None:
        now = time.monotonic()
        for stream in live.streams:
            healthy = getattr(stream.recorder, "healthy", lambda: True)()
            if not healthy:
                await self._session_reconnect(live, stream, "Stream unterbrochen")
                continue
            if stream.speaker == "them":
                await self._session_device_check(live, stream, now)
        await self._session_silence_check(live, now)

    async def _session_device_check(self, live: "_LiveSession", stream: "_SessionStream", now: float) -> None:
        """Compare the recorded playback device with the current Windows default. The question runs in a
        child process that takes a moment, so it runs in the background and the tick only reads the answer."""
        current, live.device_seen = live.device_seen, ""
        recorded = getattr(stream.recorder, "device_name", "")
        if current and recorded and current != recorded:
            await self._session_reconnect(live, stream, f"Wiedergabegerät gewechselt zu {current}")
        busy = live.device_task is not None and not live.device_task.done()
        if not busy and now - live.device_checked >= DEVICE_CHECK_S:
            live.device_checked = now
            live.device_task = asyncio.create_task(self._session_query_device(live))

    @staticmethod
    async def _session_query_device(live: "_LiveSession") -> None:
        try:
            live.device_seen = await asyncio.to_thread(audio.default_loopback_name)
        except Exception:  # noqa: BLE001 - no playback device at the moment
            live.device_seen = ""

    async def _session_reconnect(self, live: "_LiveSession", stream: "_SessionStream", reason: str) -> None:
        label = "Desktop-Audio" if stream.speaker == "them" else "Mikrofon"
        try:
            await asyncio.to_thread(stream.recorder.restart)
        except Exception as exc:  # noqa: BLE001 - try again on the next tick
            log.warning("%s: Neuverbindung fehlgeschlagen: %s", label, exc)
            if not stream.reconnect_failed:
                stream.reconnect_failed = True
                await self._session_warn(
                    live, f"stream_lost_{stream.speaker}",
                    f"{label} ist ausgefallen ({reason}). Murmel versucht weiter, es neu zu verbinden.",
                )
            return
        if stream.reconnect_failed:
            stream.reconnect_failed = False
            await self._session_clear(live, f"stream_lost_{stream.speaker}")
        device = getattr(stream.recorder, "device_name", "")
        text = f"{label} neu verbunden ({reason})" + (f": {device}" if device else "")
        log.info(text)
        at = stream.segmenter.position_s
        row = self._require_store().add_session_segment(live.id, at, at, text, speaker="system")
        await self.broadcast({"type": "session_segment", "session_id": live.id, "segment": row})
        await self.broadcast({"type": "notice", "text": text})

    async def _session_silence_check(self, live: "_LiveSession", now: float) -> None:
        stream = next((s for s in live.streams if s.speaker == "them"), None)
        if not stream:
            return
        level_at = getattr(stream.recorder, "level_at", 0.0)
        level_db = getattr(stream.recorder, "level_db", audio.SILENCE_DB)
        if level_at and now - level_at < 1.0 and level_db > SILENT_DB:
            live.desktop_loud_at = now
        silent_for = now - live.desktop_loud_at
        if silent_for >= DESKTOP_SILENT_WARN_S and not live.silence_warned:
            live.silence_warned = True
            device = getattr(stream.recorder, "device_name", "") or "unbekannt"
            await self._session_warn(
                live, "desktop_silent",
                f"Desktop-Audio seit {int(silent_for)} s stumm. Aufgenommen wird: {device}. "
                "Läuft der Ton über ein anderes Gerät, dieses in Windows als Standard-Ausgabe wählen.",
            )
        elif silent_for < DESKTOP_SILENT_WARN_S and live.silence_warned:
            live.silence_warned = False
            await self._session_clear(live, "desktop_silent")

    async def _session_level_loop(self, live: "_LiveSession") -> None:
        scalers = {s.speaker: audio.LevelScaler() for s in live.streams}
        while True:
            await asyncio.sleep(SESSION_LEVEL_INTERVAL_S)
            now = time.monotonic()
            levels = {}
            for stream in live.streams:
                fresh = now - getattr(stream.recorder, "level_at", 0.0) < 0.5
                db = getattr(stream.recorder, "level_db", audio.SILENCE_DB) if fresh else audio.SILENCE_DB
                levels[stream.speaker] = round(scalers[stream.speaker].scale(float(db)), 3) if fresh else 0.0
            await self.broadcast({
                "type": "session_levels", "session_id": live.id, "levels": levels,
                "lag_s": round(live.queued_s, 1), "elapsed_s": round(time.time() - live.started, 1),
            })

    # --- session data -----------------------------------------------------------
    def _stt_info(self) -> dict[str, Any]:
        t = self.transcriber
        if not t:
            return {"model": "", "device": "", "fallback": False}
        # Parakeet is as accurate on the CPU, only slower; every warning about a fallback is about worse text
        fallback = t.device == "cpu" and t.model_name != PARAKEET and self.settings.get("device") in ("auto", "cuda")
        return {"model": t.model_name, "device": t.device, "fallback": fallback}

    async def api_stt_info(self) -> dict[str, Any]:
        return self._stt_info()

    def _session_payload(self, session_id: int) -> dict[str, Any]:
        store = self._require_store()
        session = store.get_session(session_id)
        files = _session_files(session)
        return {
            **session, "stt": self._stt_info(), "busy": session_id in self._jobs,
            "audio": {k: str(v) for k, v in files.items() if v.exists()},
        }

    async def _broadcast_session(self, session_id: int) -> None:
        await self.broadcast({"type": "session_status", "session": self._session_payload(session_id)})

    def _prune_session_audio(self, store: Store) -> None:
        for session_id, path in store.session_audio_paths_beyond(SESSION_KEEP_AUDIO):
            if session_id in self._jobs:
                continue
            for file in _audio_family(Path(path)):
                file.unlink(missing_ok=True)
            store.clear_session_audio_path(session_id)

    def _repair_session_audio(self) -> None:
        """WAV files of sessions cut off by a crash get valid headers again, so they open and can be re-run."""
        if not self.store:
            return
        for session in self.store.list_sessions(500):
            if session["status"] == "interrupted" and session.get("audio_path"):
                for file in _audio_family(Path(session["audio_path"])):
                    if file.exists() and audio.repair_wav(file):
                        log.info("WAV repariert: %s", file)

    async def api_session_list(self, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        sessions = self._require_store().list_sessions(limit, offset)
        return [{**s, "busy": s["id"] in self._jobs} for s in sessions]

    async def api_session_get(self, id: int) -> dict[str, Any]:  # noqa: A002
        store = self._require_store()
        return {**self._session_payload(id), "segments": store.session_segments(id)}

    async def api_session_update_notes(self, id: int, notes: str) -> dict[str, Any]:  # noqa: A002
        store = self._require_store()
        store.update_session_notes(id, notes)
        return store.get_session(id)

    async def api_session_rename(self, id: int, title: str) -> dict[str, Any]:  # noqa: A002
        title = title.strip()
        if not title:
            raise ValueError("Der Titel darf nicht leer sein")
        self._require_store().update_session_title(id, title[:200])
        await self._broadcast_session(id)
        return self._session_payload(id)

    async def api_session_delete(self, id: int) -> None:  # noqa: A002
        if id == self.session_id:
            raise ValueError("Die laufende Sitzung kann nicht gelöscht werden")
        if id in self._jobs:
            raise ValueError("Die Sitzung wird gerade verarbeitet")
        path = self._require_store().delete_session(id)
        if path:
            for file in _audio_family(Path(path)):
                file.unlink(missing_ok=True)

    async def api_session_export(self, id: int, format: str = "md") -> dict[str, str]:  # noqa: A002
        store = self._require_store()
        session, segments = store.get_session(id), store.session_segments(id)
        if format == "md":
            return {"filename": export.filename(session, "md"), "content": export.to_markdown(session, segments)}
        if format == "txt":
            return {"filename": export.filename(session, "txt"), "content": export.to_text(session, segments)}
        raise ValueError(f"Unbekanntes Format: {format}")

    async def api_session_summarize(self, id: int) -> dict[str, Any]:  # noqa: A002
        store = self._require_store()
        if id == self.session_id:
            raise ValueError("Die laufende Sitzung kann noch nicht zusammengefasst werden")
        if not self.settings["llm"].get("enabled"):
            raise ValueError("Die KI-Zusammenfassung ist deaktiviert")
        text = " ".join(seg["text"] for seg in store.session_segments(id) if seg["speaker"] != "system")
        try:
            summary, items = await asyncio.to_thread(llm.summarize_session, text, self.settings["llm"])
        except Exception as exc:  # the transcript stays untouched, only the summary failed
            log.exception("Zusammenfassung fehlgeschlagen")
            raise ValueError(f"Zusammenfassung fehlgeschlagen: {exc}") from exc
        store.set_session_summary(id, summary, items)
        await self._broadcast_session(id)
        return self._session_payload(id)

    # --- re-run and import ------------------------------------------------------
    async def api_session_retranscribe(self, id: int) -> dict[str, Any]:  # noqa: A002
        """Transcribe a finished session again from its audio files, e.g. after a crash or with new terms."""
        store = self._require_store()
        if id == self.session_id:
            raise ValueError("Die laufende Sitzung kann nicht neu transkribiert werden")
        if id in self._jobs:
            raise ValueError("Die Sitzung wird schon verarbeitet")
        if not self.transcriber:
            raise ValueError("Bitte warte, bis Murmel bereit ist")
        session = store.get_session(id)
        tracks = _retranscribe_tracks(session)
        if not tracks:
            raise ValueError("Zu dieser Sitzung gibt es keine Audiodatei")
        self._start_job(session, tracks)
        return self._session_payload(id)

    async def api_session_import(self, path: str, title: str = "") -> dict[str, Any]:
        """A recording made elsewhere (OBS, Windows recorder) becomes a session with its own transcript."""
        store = self._require_store()
        if not self.transcriber or not self.account_dir:
            raise ValueError("Bitte warte, bis Murmel bereit ist")
        source_path = Path(path)
        if not source_path.is_file():
            raise ValueError("Datei nicht gefunden")
        started = source_path.stat().st_mtime
        name = title.strip() or source_path.stem
        session = store.create_session(name, started, self.settings["language"], source="import", status="processing")
        main = self.account_dir / "audio" / f"session-{session['id']}.wav"
        try:
            seconds = await asyncio.to_thread(_convert_to_wav, source_path, main)
        except Exception as exc:
            store.finish_session(session["id"], time.time(), "error")
            await self._broadcast_session(session["id"])
            raise ValueError(f"Datei konnte nicht gelesen werden: {exc}") from exc
        store.set_session_audio(session["id"], str(main))
        store.finish_session(session["id"], started + seconds, "processing")
        session = store.get_session(session["id"])
        self._start_job(session, [("them", main)])
        return self._session_payload(session["id"])

    def _start_job(self, session: dict[str, Any], tracks: list[tuple[str, Path]]) -> None:
        previous = session["status"] if session["status"] not in ("processing", "recording") else "done"
        self._prefetch_model()
        self._jobs[session["id"]] = asyncio.create_task(self._run_job(session, tracks, previous))

    async def _run_job(self, session: dict[str, Any], tracks: list[tuple[str, Path]], previous: str) -> None:
        store = self._require_store()
        session_id = session["id"]
        terms = [t.strip() for t in (session.get("terms") or "").split(",") if t.strip()]
        ctx = _JobContext(session.get("language") or self.settings["language"], terms)
        store.set_session_status(session_id, "processing")
        await self._broadcast_session(session_id)
        try:
            total = 0.0
            for _speaker, path in tracks:
                await asyncio.to_thread(audio.repair_wav, path)
                total += await asyncio.to_thread(_wav_seconds, path)
            total = total or 1.0
            done = 0.0
            rows: list[tuple[str, float, float, str]] = []
            for speaker, path in tracks:
                segmenter = Segmenter()
                chunks = audio.read_wav_chunks(path)
                while True:
                    chunk = await asyncio.to_thread(next, chunks, None)
                    pieces = segmenter.feed(chunk) if chunk is not None else [p for p in [segmenter.flush()] if p]
                    for piece in pieces:
                        if piece.end_s - piece.start_s >= MIN_DURATION_S:
                            text = await asyncio.to_thread(self._transcribe_session_segment, ctx, piece.samples)
                            if text:
                                rows.append((speaker, piece.start_s, piece.end_s, text))
                    if chunk is None:
                        break
                    done += chunk.size / audio.SAMPLE_RATE
                    await self.broadcast({
                        "type": "session_progress", "session_id": session_id,
                        "progress": round(min(1.0, done / total), 3),
                    })
            rows.sort(key=lambda r: r[1])
            store.replace_session_segments(session_id, rows)
            store.set_session_status(session_id, "done")
        except Exception as exc:  # noqa: BLE001 - the old transcript is still there
            log.exception("Neu-Transkription fehlgeschlagen")
            store.set_session_status(session_id, previous)
            await self.broadcast({"type": "notice", "text": f"Neu-Transkription fehlgeschlagen: {exc}"})
        finally:
            self._jobs.pop(session_id, None)
        await self._broadcast_session(session_id)

    # --- broadcasting ------------------------------------------------------
    @staticmethod
    def _new_band_scalers() -> list[audio.LevelScaler]:
        return [audio.LevelScaler(audio.BAND_FLOOR_MIN_DB, audio.BAND_RANGE_DB) for _ in range(audio.BAND_COUNT)]

    def _on_level(self, bands_db) -> None:
        self._levels.append([scaler.scale(float(db)) for scaler, db in zip(self._band_scalers, bands_db)])

    async def _level_pump(self) -> None:
        while True:
            await asyncio.sleep(LEVEL_INTERVAL_S)
            levels, self._levels = self._levels, []
            if levels and self.recorder.active:
                bands = [round(sum(col) / len(col), 3) for col in zip(*levels)]
                await self.broadcast({"type": "level", "value": round(sum(bands) / len(bands), 3), "bands": bands})

    async def _set_state(self, state: str, detail: str = "") -> None:
        self.state, self.state_detail = state, detail
        if state != "recording":
            self.hands_free = False
        await self.broadcast(self._state_msg())

    def _state_msg(self) -> dict[str, Any]:
        return {
            "type": "state", "state": self.state, "detail": self.state_detail,
            "hands_free": self.hands_free, "hotkey": self.settings["hotkey"],
            "sounds": self.settings["sounds"],
            "account": self.account.public() if self.account else None,
        }

    async def broadcast(self, msg: dict[str, Any]) -> None:
        if not self.clients:
            return
        data = json.dumps(msg, ensure_ascii=False)
        await asyncio.gather(*(c.send(data) for c in list(self.clients)), return_exceptions=True)

    # --- client API --------------------------------------------------------
    async def _handle_client(self, ws: ServerConnection) -> None:
        origin = ws.request.headers.get("Origin") if ws.request else None
        if origin not in ALLOWED_ORIGINS and not str(origin).startswith("file://"):
            log.warning("Verbindung von fremder Origin abgelehnt: %s", origin)
            await ws.close(1008, "origin not allowed")
            return
        self.clients.add(ws)
        try:
            await ws.send(json.dumps(self._state_msg(), ensure_ascii=False))
            async for raw in ws:
                await self._dispatch(ws, raw)
        except websockets.ConnectionClosed:
            pass
        finally:
            self.clients.discard(ws)

    async def _dispatch(self, ws: ServerConnection, raw: str | bytes) -> None:
        try:
            req = json.loads(raw)
            method = getattr(self, "api_" + str(req.get("method", "")), None)
            if method is None:
                raise ValueError(f"Unbekannte Methode: {req.get('method')}")
            result = await method(**(req.get("params") or {}))
            reply = {"id": req.get("id"), "result": result}
        except Exception as exc:  # noqa: BLE001 - every error goes back to the UI
            log.warning("API-Fehler: %s", exc)
            reply = {"id": req.get("id") if isinstance(req, dict) else None, "error": str(exc)}
        await ws.send(json.dumps(reply, ensure_ascii=False, default=str))

    async def api_get_settings(self) -> dict[str, Any]:
        return self.settings

    async def api_set_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        new = config.update_settings(self.settings, patch)
        self._check_hotkeys(new)  # validate before anything changes, so a bad value is never saved
        if "dictation_live_mode" in patch and patch["dictation_live_mode"] not in LIVE_MODES:
            raise ValueError(f"Unbekannte Anzeige: {patch['dictation_live_mode']}")
        if "stt_engine" in patch:
            self._check_stt_engine(patch["stt_engine"])
        if "hotkey" in patch or "tap_for_hands_free" in patch:
            self.hotkey.configure(new["hotkey"], new["tap_for_hands_free"])
        if "session_hotkey" in patch:
            self._configure_session_hotkey()
        reload_model = any(k in patch for k in ("stt_engine", "model", "device"))
        self.settings = new
        config.save_settings(new, self.settings_path)
        await self.broadcast(self._state_msg())
        if reload_model:
            self._reload_model()
        return new

    # --- ElevenLabs key: goes in, never comes out again --------------------------
    def _check_stt_engine(self, engine: Any) -> None:
        if engine not in STT_ENGINES:
            raise ValueError(f"Unbekannte Spracherkennung: {engine}")
        if engine == "elevenlabs" and not secretstore.load_key(self.account_dir):
            raise ValueError("Für ElevenLabs brauchst du deinen eigenen API-Schlüssel. Hinterlege ihn zuerst.")

    async def api_elevenlabs_status(self) -> dict[str, bool]:
        self._require_store()
        return {"stored": secretstore.load_key(self.account_dir) is not None}

    async def api_elevenlabs_key_check(self, key: str) -> dict[str, Any]:
        """First step of storing a key: try it with ElevenLabs. Nothing is stored yet, so the user can still cancel.
        A key that is right but cannot be used at the moment (no credits left, too many requests) passes with a
        `warning`."""
        self._require_store()
        account_dir, key, warning = self.account_dir, secretstore.clean_key(key), ""
        try:
            await elevenlabs.check_key(key)
        except elevenlabs.ElevenLabsError as exc:
            if exc.kind not in ("quota", "terms", "busy"):
                raise ValueError(f"{exc} Der Schlüssel wurde nicht gespeichert.") from None
            warning = f"Schlüssel gespeichert. Achtung: {exc}"
        self._checked_key = (account_dir, hashlib.sha256(key.encode()).digest())
        return {"warning": warning}

    async def api_elevenlabs_key_save(self, key: str) -> dict[str, bool]:
        """Second step: keep the checked key, encrypted."""
        self._require_store()
        account_dir, key = self.account_dir, secretstore.clean_key(key)
        if self._checked_key != (account_dir, hashlib.sha256(key.encode()).digest()):
            raise ValueError("Der Schlüssel wurde noch nicht geprüft.")
        self._checked_key = None
        await asyncio.to_thread(secretstore.save_key, account_dir, key)
        return {"stored": True}

    async def api_elevenlabs_key_remove(self) -> dict[str, Any]:
        """Without a key dictations run locally again. Returns the settings, because that may have changed them."""
        self._require_store()
        secretstore.delete_key(self.account_dir)
        return await self.api_set_settings({"stt_engine": "local"}) if self._cloud_on else self.settings

    async def api_toggle(self) -> None:
        self.hotkey.toggle_from_ui()

    async def api_cancel(self) -> None:
        await self.cancel_recording()

    async def api_history(self, limit: int = 50, offset: int = 0, query: str = "") -> list[dict[str, Any]]:
        return self._require_store().list_transcripts(limit, offset, query)

    async def api_edit_transcript(self, id: int, text: str, learn: bool = True) -> dict[str, Any]:  # noqa: A002
        before = self._require_store().get_transcript(id)
        item = self._require_store().update_transcript_text(id, text.strip(), textproc.count_words(text))
        learned = textproc.learn_corrections(before["text"], text) if learn else []
        for c in learned:
            self._require_store().upsert_dictionary(c.wrong, c.right, auto=True)
        return {"item": item, "learned": [{"wrong": c.wrong, "right": c.right} for c in learned]}

    async def api_delete_transcript(self, id: int) -> None:  # noqa: A002
        path = self._require_store().delete_transcript(id)
        if path:
            Path(path).unlink(missing_ok=True)

    async def api_paste_again(self, id: int) -> None:  # noqa: A002
        item = self._require_store().get_transcript(id)
        await asyncio.to_thread(output.set_clipboard_text, item["text"])

    async def api_audio(self, id: int) -> str | None:  # noqa: A002
        path = self._require_store().get_transcript(id).get("audio_path")
        return Path(path).as_uri() if path and Path(path).exists() else None

    async def api_stats(self, days: int | None = 30) -> dict[str, Any]:
        return self._require_store().stats(days, self.settings["typing_wpm"])

    async def api_dictionary(self) -> list[dict[str, Any]]:
        return self._require_store().list_dictionary()

    async def api_dictionary_save(self, word: str, replacement: str | None = None) -> dict[str, Any]:
        return self._require_store().upsert_dictionary(word, replacement)

    async def api_dictionary_suggestions(self) -> list[str]:
        return self._require_store().dictionary_suggestions()

    async def api_dictionary_delete(self, id: int) -> None:  # noqa: A002
        self._require_store().delete_dictionary(id)

    async def api_snippets(self) -> list[dict[str, Any]]:
        return self._require_store().list_snippets()

    async def api_snippet_save(self, trigger: str, expansion: str, id: int | None = None) -> dict[str, Any]:  # noqa: A002
        return self._require_store().upsert_snippet(trigger, expansion, id)

    async def api_snippet_delete(self, id: int) -> None:  # noqa: A002
        self._require_store().delete_snippet(id)

    async def api_microphones(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(audio.list_microphones)

    async def api_llm_check(self, base_url: str | None = None) -> dict[str, Any]:
        cfg = {**self.settings["llm"], **({"base_url": base_url} if base_url else {})}
        return await asyncio.to_thread(llm.check, cfg)

    async def api_preview(self, text: str, category: str = "other") -> str:
        """Run the text pipeline on typed text (used by the Style page)."""
        store = self._require_store()
        result = await asyncio.to_thread(
            pipeline.process, text, category, self.settings, store.corrections(),
            store.snippets(), store.vocabulary(), llm.polish, style.build_context(store.style_edits(category)),
        )
        return result.text

    async def api_status(self) -> dict[str, Any]:
        return self._state_msg()

    # --- insights ------------------------------------------------------------
    async def api_usage(self, days: int | None = None) -> dict[str, Any]:
        since = time.time() - days * 86400 if days else 0
        return insights.usage(self._require_store().analysis_rows(since))

    async def api_voice_profile(self) -> dict[str, Any]:
        return await asyncio.to_thread(insights.voice_profile, self._require_store().analysis_rows())

    async def api_activity(self, days: int = 182) -> list[dict[str, Any]]:
        return self._require_store().daily_activity(max(7, min(int(days), 366)))

    # --- auth ----------------------------------------------------------------
    async def api_auth_status(self) -> dict[str, Any]:
        return {"account": self.account.public() if self.account else None,
                "accounts": self.accounts.list_public()}

    async def api_auth_register(self, name: str, email: str, password: str) -> dict[str, Any]:
        account = await asyncio.to_thread(self.accounts.register, name, email, password)
        return await self._login_as(account, remember=True)

    async def api_auth_login(self, login: str, password: str, remember: bool = True) -> dict[str, Any]:
        account = await asyncio.to_thread(self.accounts.login, login, password)
        return await self._login_as(account, remember)

    async def _login_as(self, account, remember: bool) -> dict[str, Any]:
        self._require_no_session()
        await self._end_dictation()
        previous = self.settings
        self._activate(account)
        self.accounts.set_active(account.id if remember else None)
        await self._after_account_change(previous)
        return {"account": account.public(), "settings": self.settings}

    async def api_auth_logout(self) -> None:
        self._require_no_session()
        await self._end_dictation()
        previous = self.settings
        self._deactivate()
        self.accounts.set_active(None)
        self.settings = config.load_settings(config.DATA_DIR / "machine.json")
        await self._after_account_change(previous)

    async def api_account_update(self, name: str, email: str) -> dict[str, Any]:
        self._require_store()
        self.account = self.accounts.update_profile(self.account.id, name, email)
        await self.broadcast({"type": "account", "account": self.account.public()})
        return self.account.public()

    async def api_account_password(self, old: str, new: str) -> None:
        self._require_store()
        await asyncio.to_thread(self.accounts.change_password, self.account.id, old, new)

    async def api_account_delete(self, password: str) -> None:
        self._require_store()
        account_id = self.account.id
        await asyncio.to_thread(self.accounts.login, self.account.email, password)  # verify before closing the DB
        await self.api_auth_logout()
        await asyncio.to_thread(self.accounts.delete, account_id, password)

    async def api_transcribe_wav(self, path: str) -> dict[str, Any] | None:
        """Run a 16 kHz mono wav through the full pipeline without pasting (diagnostics/tests)."""
        self._require_no_session()
        import wave

        import numpy as np

        if not self.transcriber:
            raise RuntimeError("Modell noch nicht geladen")
        with wave.open(path) as w:
            if w.getframerate() != audio.SAMPLE_RATE or w.getnchannels() != 1:
                raise ValueError("WAV muss 16 kHz mono sein")
            samples = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768
        self._target = ("test.exe", "Murmel Selbsttest")
        item = await asyncio.to_thread(self._transcribe_and_paste, samples, samples.size / audio.SAMPLE_RATE, False)
        if item:
            await self.broadcast({"type": "transcript", "item": item})
        return item
