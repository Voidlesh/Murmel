"""NVIDIA Parakeet TDT 0.6b v3 through parakeet.cpp (one DLL, Vulkan or CPU). Runs inside the model process (sttproc).

Same interface as stt.Transcriber, without importing faster-whisper. The library and the model are downloaded into the
data folder on first use and checked against fixed checksums; after that the network is never used again.
Model: NVIDIA, CC-BY 4.0 (https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3), quantized GGUF by the parakeet.cpp author.
Library: parakeet.cpp, MIT (https://github.com/mudler/parakeet.cpp); its license file is kept next to the DLL.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import http.client
import logging
import os
import shutil
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import config
from .sttproc import RETRY_HINT, SttResult

log = logging.getLogger(__name__)

MODEL_NAME = "parakeet-tdt-0.6b-v3"
SAMPLE_RATE = 16000
DEVICE_ENV = "PARAKEET_DEVICE"  # read by the library on every load; "cpu" keeps it off the graphics card
GPU_LOG_MARK = "using device: Vulkan"  # the library reports the device it chose only in its log
MAX_PIECE_S = 30.0  # longer audio is cut into pieces of at most this length
CUT_WINDOW_S = 10.0  # the cut is at the quietest moment of the last seconds before the limit
CUT_BLOCK_S = 0.1
MIN_AUDIO_S = 1.0  # shorter audio is padded with silence; on 0.2 s of it the model invents words
END_SILENCE_S = 0.5  # added to all audio: when it stops in the middle of a sentence, the model invents an ending
DOWNLOAD_TIMEOUT_S = 30.0  # without any data for this long, the connection counts as lost
DOWNLOAD_CHUNK = 1 << 20
DOWNLOAD_TRIES = 5  # a lost connection is picked up again this often, continuing where it stopped
RETRY_PAUSE_S = 2.0
LOCK_POLL_S = 0.5


@dataclass(frozen=True)
class Download:
    url: str
    size: int
    sha256: str
    label: str


LIBRARY = Download(
    "https://github.com/mudler/parakeet.cpp/releases/download/v0.6.1/parakeet-v0.6.1-lib-win-vulkan-x64.zip",
    18369578, "7ff5e20ecba4a2c78acec2917ee8ded9b416b52ba4e87e02bab43c02c2311722", "Die Parakeet-Bibliothek",
)
LIBRARY_FOLDER = "parakeet.cpp-0.6.1"
LIBRARY_FILES = ("parakeet.dll", "LICENSE")
DLL_SHA256 = "41ecf02049c46b0b141d32d88985116569dd8bda815e8f759be1397386d05b9d"
MODEL = Download(
    "https://huggingface.co/mudler/parakeet-cpp-gguf/resolve/07a08a3a405d20c5434b9a1442f6e6cf571f57ad/tdt-0.6b-v3-q8_0.gguf",
    940663680, "4d69a4a6683f4f2d952bad794c1357ca6eb628027695b4699c5a9ad4cd07d757", "Das Parakeet-Modell",
)
MODEL_FILE = "parakeet-tdt-0.6b-v3-q8_0.gguf"


class DownloadError(RuntimeError):
    """A file could not be fetched or stored. Says nothing about the graphics card."""


class LibraryError(RuntimeError):
    """parakeet.dll does not start on this computer, so not even its CPU mode is available."""


# --- download ----------------------------------------------------------------------------
def _models_dir() -> Path:
    return config.DATA_DIR / "models"


def library_path() -> Path:
    """parakeet.dll, downloaded and unpacked on first use. Checked every time (about 0.1 s): a damaged DLL would crash the
    process or look like a missing graphics driver."""
    folder = _models_dir() / LIBRARY_FOLDER
    dll = folder / LIBRARY_FILES[0]
    with _explained(LIBRARY):
        if _is_intact(dll, DLL_SHA256):
            return dll
        with _download_lock():
            if not _is_intact(dll, DLL_SHA256):  # otherwise another model process was faster
                _unpack(_fetch(LIBRARY, folder.with_name(f"{LIBRARY_FOLDER}.zip")), folder)
    return dll


def model_path(check: bool = False) -> Path:
    """The model file, downloaded on first use. check: compare it with its checksum and replace it if it is damaged."""
    target = _models_dir() / MODEL_FILE
    with _explained(MODEL):
        if target.is_file() and not check:
            return target
        with _download_lock():
            if check and target.is_file() and not _is_intact(target, MODEL.sha256):
                log.warning("Das Parakeet-Modell ist beschädigt und wird neu geladen")
                target.unlink()
            return target if target.is_file() else _fetch(MODEL, target)


def _is_intact(path: Path, sha256: str) -> bool:
    if not path.is_file():
        return False
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == sha256


def _unpack(archive: Path, folder: Path) -> None:
    unpacked = folder.with_name(f"{folder.name}.partial")
    shutil.rmtree(unpacked, ignore_errors=True)
    unpacked.mkdir()
    with zipfile.ZipFile(archive) as content:
        for member in content.infolist():
            name = Path(member.filename).name
            if name in LIBRARY_FILES:
                with open(unpacked / name, "wb") as file:
                    file.write(content.read(member))
                    file.flush()
                    os.fsync(file.fileno())  # the final name must never point to a file that a power cut left incomplete
    if folder.exists():  # damaged, or without its DLL because a virus scanner removed it
        shutil.rmtree(folder)
    unpacked.rename(folder)  # only a complete folder ever gets the final name
    archive.unlink()


@contextlib.contextmanager
def _explained(item: Download) -> Iterator[None]:
    """Problems with the disk or the connection as a message that says what to do."""
    try:
        yield
    except ConnectionError as exc:
        raise DownloadError(
            f"{item.label} konnte nicht ganz heruntergeladen werden. Internetverbindung prüfen. {RETRY_HINT} "
            f"Der Download geht dann weiter, wo er war. ({exc})"
        ) from exc
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise DownloadError(
                f"{item.label} konnte nicht gespeichert werden: zu wenig Speicherplatz frei. Parakeet braucht etwa 1 GB. {RETRY_HINT}"
            ) from exc
        raise DownloadError(
            f"{item.label} konnte nicht gespeichert werden. Virenscanner und Rechte für den Ordner {_models_dir()} prüfen. "
            f"{RETRY_HINT} ({exc})"
        ) from exc


@contextlib.contextmanager
def _download_lock() -> Iterator[None]:
    """One download at a time: a changed setting can start a second model process while the first still loads.
    Windows releases the lock when its process ends, however that happens."""
    import msvcrt

    _models_dir().mkdir(parents=True, exist_ok=True)
    with open(_models_dir() / "download.lock", "ab") as file:
        while True:
            try:
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(LOCK_POLL_S)
        try:
            yield
        finally:
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def _fetch(item: Download, target: Path) -> Path:
    """Download to .partial, check it, then rename. An interrupted download continues where it stopped."""
    partial = target.with_name(f"{target.name}.partial")
    log.info("Lade herunter: %s", item.url)
    for attempt in range(1, DOWNLOAD_TRIES + 1):
        try:
            _receive(item, partial)
            if partial.stat().st_size >= item.size:
                break
            raise ConnectionError("Verbindung abgebrochen")
        except ConnectionError as exc:
            if attempt == DOWNLOAD_TRIES:
                raise
            log.warning("Download unterbrochen (%s), Versuch %d von %d", exc, attempt + 1, DOWNLOAD_TRIES)
            time.sleep(RETRY_PAUSE_S)
    if not _is_intact(partial, item.sha256):
        partial.unlink()
        raise DownloadError(f"{item.label} ist beschädigt angekommen (falsche Prüfsumme) und wurde gelöscht. {RETRY_HINT}")
    partial.replace(target)
    log.info("Heruntergeladen und geprüft: %s", target.name)
    return target


@contextlib.contextmanager
def _network() -> Iterator[None]:
    """Every fault of the connection as ConnectionError. Many are plain OSErrors, like those of a full disk."""
    try:
        yield
    except (OSError, http.client.HTTPException) as exc:
        raise ConnectionError(str(exc) or type(exc).__name__) from exc


def _receive(item: Download, partial: Path) -> None:
    done = partial.stat().st_size if partial.exists() else 0
    if done >= item.size:  # complete, or wrong in a way that the checksum finds
        return
    request = urllib.request.Request(item.url, headers={"Range": f"bytes={done}-"} if done else {})
    with _network():
        response = urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S)
    with response:
        resumed = response.status == http.client.PARTIAL_CONTENT  # otherwise the server sends the whole file again
        with open(partial, "ab" if resumed else "wb") as file:
            while True:
                with _network():
                    chunk = response.read(DOWNLOAD_CHUNK)
                if not chunk:
                    break
                file.write(chunk)
            file.flush()
            os.fsync(file.fileno())


# --- library -----------------------------------------------------------------------------
def _open_library(path: Path) -> ctypes.CDLL:
    try:
        lib = ctypes.CDLL(str(path))
        lib.parakeet_capi_load.restype = ctypes.c_void_p
        lib.parakeet_capi_load.argtypes = [ctypes.c_char_p]
        lib.parakeet_capi_load_error.restype = ctypes.c_char_p
        lib.parakeet_capi_free.restype = None
        lib.parakeet_capi_free.argtypes = [ctypes.c_void_p]
        lib.parakeet_capi_transcribe_pcm.restype = ctypes.c_void_p
        lib.parakeet_capi_transcribe_pcm.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ]
        lib.parakeet_capi_free_string.restype = None
        lib.parakeet_capi_free_string.argtypes = [ctypes.c_void_p]
        lib.parakeet_capi_last_error.restype = ctypes.c_char_p
        lib.parakeet_capi_last_error.argtypes = [ctypes.c_void_p]
    except (OSError, AttributeError) as exc:
        raise LibraryError(
            "Parakeet startet auf diesem PC nicht. Meist fehlt Vulkan: Grafiktreiber aktualisieren "
            f"oder ein anderes Sprachmodell wählen. ({exc})"
        ) from exc
    return lib


@contextlib.contextmanager
def _library_log() -> Iterator[Callable[[], str]]:
    """Collect what the library prints to stderr: a windowed build has no console to show it. Gives a function that
    returns the text so far. The file is only left behind when the process ends in the middle of loading."""
    path = config.DATA_DIR / f"parakeet-{os.getpid()}.log"
    saved = os.dup(2)
    try:
        with open(path, "w+b") as file:
            os.dup2(file.fileno(), 2)
            try:
                yield lambda: path.read_text("utf-8", "replace").strip()
            finally:
                os.dup2(saved, 2)
    finally:
        os.close(saved)
        with contextlib.suppress(OSError):
            path.unlink()


def _crashed_before() -> bool:
    """True when an earlier process ended while loading. What the library said last goes into the normal log."""
    crashed = False
    for path in config.DATA_DIR.glob("parakeet-*.log"):
        with contextlib.suppress(OSError):  # still open: another process is loading right now
            printed = path.read_text("utf-8", "replace").strip()
            path.unlink()
            log.warning("Parakeet wurde beim Laden beendet, letzte Ausgabe:\n%s", printed)
            crashed = True
    return crashed


def _text(raw: bytes | None) -> str:
    return (raw or b"").decode("utf-8", "replace").strip()


class Transcriber:
    """note: what the user should know about how the model runs, empty when everything is as wanted."""

    def __init__(self, model_name: str, device: str = "auto") -> None:
        self.model_name = model_name
        self.device = "cpu"
        self.note = ""
        self._lock = threading.Lock()
        self._ctx: int | None = None
        self._lib = _open_library(library_path())  # before the large model download, which would be useless without it
        self._model = model_path(check=_crashed_before())
        self._load(device)

    def _load(self, device: str) -> None:
        if device == "cpu":
            self._start(gpu=False)
            return
        try:
            self._start(gpu=True)
            if self.device == "cpu":
                raise RuntimeError("Keine Grafikkarte mit Vulkan gefunden")
        except DownloadError:
            raise
        except RuntimeError as exc:
            if device != "auto":
                raise RuntimeError(f"Parakeet kann die Grafikkarte nicht nutzen: {exc}") from exc
            log.exception("Vulkan nicht nutzbar, Parakeet rechnet auf der CPU")
            self.note = (
                "Achtung: Parakeet kann die Grafikkarte nicht nutzen und rechnet auf dem Prozessor. "
                "Das ist langsamer, aber genauso genau. Grafiktreiber prüfen."
            )
            if self._ctx is None:
                self._start(gpu=False)

    def _start(self, gpu: bool) -> None:
        """Load the model. If that fails because the file is damaged, get it again and try once more."""
        if gpu:
            os.environ.pop(DEVICE_ENV, None)
        else:
            os.environ[DEVICE_ENV] = "cpu"
        try:
            self._open_model()
        except RuntimeError:
            if _is_intact(self._model, MODEL.sha256):
                raise
            self._model = model_path(check=True)
            self._open_model()

    def _open_model(self) -> None:
        """Load the model and run it once: the first run compiles the shaders and shows faults that loading does not."""
        with _library_log() as printed:
            try:
                self._ctx = self._lib.parakeet_capi_load(str(self._model).encode("utf-8"))
                if not self._ctx:
                    reason = _text(self._lib.parakeet_capi_load_error())
                    raise RuntimeError(f"Das Parakeet-Modell konnte nicht geladen werden: {reason}")
                self.device = "vulkan" if GPU_LOG_MARK in printed() else "cpu"
                self._run(np.zeros(SAMPLE_RATE, dtype=np.float32))
            except RuntimeError:
                self._lib.parakeet_capi_free(self._ctx)  # accepts NULL
                self._ctx = None
                raise
            finally:
                log.info("Ausgabe von parakeet.cpp beim Laden:\n%s", printed())  # only here it names its reasons

    def transcribe(
        self, audio: np.ndarray, language: str | None, beam_size: int, vocabulary: list[str], strict: bool = False,
        context: str = "", draft: bool = False,
    ) -> SttResult:
        """Only audio and language matter here. Parakeet takes no prompt, so vocabulary and context cannot help it; it has
        no beam search, and drafts are as fast as final text. It recognizes the language itself but does not report it."""
        with self._lock:
            started = time.perf_counter()
            texts = [self._run(piece) for piece in split_long(audio)]
            text = " ".join(t for t in texts if t)
            spoken = "" if language in (None, "auto") else language
            return SttResult(text, spoken, int((time.perf_counter() - started) * 1000))

    def _run(self, audio: np.ndarray) -> str:
        silence = max(int(END_SILENCE_S * SAMPLE_RATE), int(MIN_AUDIO_S * SAMPLE_RATE) - audio.size)
        padded = np.pad(audio, (0, silence))
        samples = np.ascontiguousarray(padded, dtype=np.float32)
        pointer = self._lib.parakeet_capi_transcribe_pcm(self._ctx, samples.ctypes.data, samples.size, SAMPLE_RATE, 0)
        if not pointer:
            raise RuntimeError(f"Parakeet-Fehler: {_text(self._lib.parakeet_capi_last_error(self._ctx))}")
        try:
            return _text(ctypes.string_at(pointer))
        finally:
            self._lib.parakeet_capi_free_string(pointer)


def split_long(audio: np.ndarray) -> list[np.ndarray]:
    """Pieces of at most MAX_PIECE_S, cut at the quietest moment before the limit so that no word is split."""
    limit, window, block = (int(s * SAMPLE_RATE) for s in (MAX_PIECE_S, CUT_WINDOW_S, CUT_BLOCK_S))
    pieces = []
    while audio.size > limit:
        blocks = audio[limit - window:limit].reshape(-1, block)
        quietest = int(np.argmin(np.mean(blocks**2, axis=1)))
        cut = limit - window + quietest * block + block // 2
        pieces.append(audio[:cut])
        audio = audio[cut:]
    return [*pieces, audio]
