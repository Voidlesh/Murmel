"""Parakeet as a second speech engine: chosen by name, downloaded once and checked, with a way out when it does not run."""
import ctypes
import errno
import hashlib
import http.client
import io
import os
import ssl
import subprocess
import sys
import threading
import types
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import numpy as np
import pytest

from engine import config, parakeet, pipeline, sttproc
from engine.textproc import Correction

RATE = parakeet.SAMPLE_RATE
NAME = parakeet.MODEL_NAME


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(parakeet, "RETRY_PAUSE_S", 0)
    monkeypatch.setenv(parakeet.DEVICE_ENV, "")  # the module changes it; this restores it afterwards
    return tmp_path


# --- download ---------------------------------------------------------------------------
class FileServer:
    """Serves one file on this computer. cut: close the connection after that many bytes, once."""

    def __init__(self, content: bytes) -> None:
        self.content, self.cut, self.ranges = content, None, []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                wanted = self.headers.get("Range")
                outer.ranges.append(wanted)
                start = int(wanted[len("bytes="):-1]) if wanted else 0
                body = outer.content[start:]
                self.send_response(206 if wanted else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                cut, outer.cut = outer.cut, None
                self.wfile.write(body[:cut])

            def log_message(self, *_args):
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}/file"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def item(self, sha256: str | None = None) -> parakeet.Download:
        digest = sha256 or hashlib.sha256(self.content).hexdigest()
        return parakeet.Download(self.url, len(self.content), digest, "Das Parakeet-Modell")


@pytest.fixture
def server():
    started = FileServer(bytes(range(256)) * 40)
    yield started
    started.http.shutdown()
    started.http.server_close()


def test_the_model_is_downloaded_once_and_then_never_asks_the_network_again(server, monkeypatch):
    monkeypatch.setattr(parakeet, "MODEL", server.item())
    path = parakeet.model_path()
    assert path.read_bytes() == server.content
    assert parakeet.model_path() == path
    assert server.ranges == [None]


def test_a_wrong_checksum_keeps_nothing(server, monkeypatch, data_dir):
    monkeypatch.setattr(parakeet, "MODEL", server.item(sha256="0" * 64))
    with pytest.raises(RuntimeError, match="falsche Prüfsumme"):
        parakeet.model_path()
    assert [f.name for f in (data_dir / "models").iterdir()] == ["download.lock"]


def test_a_lost_connection_is_picked_up_again_where_it_stopped(server, monkeypatch):
    monkeypatch.setattr(parakeet, "MODEL", server.item())
    server.cut = 1000
    assert parakeet.model_path().read_bytes() == server.content
    assert server.ranges == [None, "bytes=1000-"]


def test_an_interrupted_download_is_not_used_and_continues_next_time(server, monkeypatch, data_dir):
    monkeypatch.setattr(parakeet, "MODEL", server.item())
    monkeypatch.setattr(parakeet, "DOWNLOAD_TRIES", 1)
    server.cut = 1000
    with pytest.raises(RuntimeError, match="nicht ganz heruntergeladen.*Murmel neu starten.*weiter, wo er war"):
        parakeet.model_path()
    assert not (data_dir / "models" / parakeet.MODEL_FILE).exists()
    assert parakeet.model_path().read_bytes() == server.content
    assert server.ranges == [None, "bytes=1000-"]


def test_without_a_connection_the_message_says_so(server, monkeypatch):
    monkeypatch.setattr(parakeet, "MODEL", server.item())
    server.http.shutdown()
    server.http.server_close()
    with pytest.raises(RuntimeError, match="Das Parakeet-Modell konnte nicht ganz heruntergeladen werden. Internetverbindung"):
        parakeet.model_path()


@pytest.mark.parametrize("error", [
    ssl.SSLError("bad record"), OSError(errno.ENETUNREACH, "network unreachable"), http.client.IncompleteRead(b""),
])
def test_any_fault_of_the_connection_is_tried_again(server, monkeypatch, error):
    monkeypatch.setattr(parakeet, "MODEL", server.item())
    real, faults = http.client.HTTPResponse.read, [error]

    def read(self, amount=None):
        if faults:
            raise faults.pop()
        return real(self, amount)

    monkeypatch.setattr(http.client.HTTPResponse, "read", read)
    assert parakeet.model_path().read_bytes() == server.content
    assert len(server.ranges) == 2


@pytest.fixture
def library_archive(server, monkeypatch) -> FileServer:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for name in ("lib/parakeet.dll", "lib/LICENSE", "lib/README.md", "../outside.txt"):
            archive.writestr(name, name)
    server.content = packed.getvalue()
    monkeypatch.setattr(parakeet, "LIBRARY", server.item())
    monkeypatch.setattr(parakeet, "DLL_SHA256", hashlib.sha256(b"lib/parakeet.dll").hexdigest())
    return server


def test_the_library_is_unpacked_with_its_license_and_without_the_archive(library_archive, data_dir):
    dll = parakeet.library_path()
    assert sorted(f.name for f in dll.parent.iterdir()) == ["LICENSE", "parakeet.dll"]
    assert sorted(f.name for f in (data_dir / "models").iterdir()) == ["download.lock", dll.parent.name]
    assert parakeet.library_path() == dll and len(library_archive.ranges) == 1


def test_a_missing_or_damaged_dll_is_replaced_before_it_is_ever_loaded(library_archive):
    parakeet.library_path().unlink()  # what a virus scanner does
    assert parakeet.library_path().read_bytes() == b"lib/parakeet.dll"
    parakeet.library_path().write_bytes(b"\0" * 16)
    assert parakeet.library_path().read_bytes() == b"lib/parakeet.dll"
    assert len(library_archive.ranges) == 3


@pytest.mark.parametrize("error, message", [
    (OSError(errno.ENOSPC, "No space left on device"), "zu wenig Speicherplatz"),
    (PermissionError(errno.EACCES, "Permission denied"), "Virenscanner und Rechte"),
])
def test_a_failure_while_unpacking_is_explained(library_archive, monkeypatch, error, message):
    def fail(*_args):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail)
        with pytest.raises(RuntimeError, match=message) as caught:
            parakeet.library_path()
    assert "neu starten" in str(caught.value)
    assert parakeet.library_path().is_file()  # the next try works


def test_two_model_processes_at_once_download_only_once(server, monkeypatch):
    monkeypatch.setattr(parakeet, "MODEL", server.item())
    monkeypatch.setattr(parakeet, "LOCK_POLL_S", 0.01)
    with ThreadPoolExecutor(2) as pool:
        paths = list(pool.map(lambda _n: parakeet.model_path(), range(2)))
    assert paths[0] == paths[1] and paths[0].read_bytes() == server.content
    assert server.ranges == [None]


def test_a_full_disk_is_not_reported_as_a_lost_connection(server, monkeypatch):
    def full(*_args):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(parakeet, "MODEL", server.item())
    monkeypatch.setattr(parakeet, "_receive", full)
    with pytest.raises(RuntimeError, match="zu wenig Speicherplatz"):
        parakeet.model_path()


# --- transcribing -------------------------------------------------------------------------
class FakeLibrary:
    """parakeet.dll without a model. gpu: what the computer has; broken: the graphics card fails when it computes."""

    model: Path  # set by use_library

    def __init__(self, gpu: bool = True, broken: bool = False, text: str = "Grüße aus Köln, schöne Straße.") -> None:
        self.gpu, self.broken, self.text = gpu, broken, text
        self.runs: list[np.ndarray] = []
        self.on_gpu, self.open_contexts, self.open_strings = False, 0, {}

    def parakeet_capi_load(self, path):
        if Path(path.decode("utf-8")).read_bytes() != b"model":
            return None
        self.on_gpu = self.gpu and os.environ.get(parakeet.DEVICE_ENV) != "cpu"
        if self.on_gpu:
            os.write(2, b"[parakeet] pk::Backend using device: Vulkan0\n")
        self.open_contexts += 1
        return 1

    def parakeet_capi_free(self, ctx):
        self.open_contexts -= 1 if ctx else 0

    def parakeet_capi_transcribe_pcm(self, _ctx, samples, count, rate, _decoder):
        assert rate == RATE
        if self.on_gpu and self.broken:
            return None
        audio = np.ctypeslib.as_array(ctypes.cast(samples, ctypes.POINTER(ctypes.c_float)), (count,)).copy()
        self.runs.append(audio)
        buffer = ctypes.create_string_buffer(self.text.encode("utf-8"))
        self.open_strings[ctypes.addressof(buffer)] = buffer
        return ctypes.addressof(buffer)

    def parakeet_capi_free_string(self, pointer):
        del self.open_strings[pointer]

    def parakeet_capi_last_error(self, _ctx):
        return "Gerät verloren".encode()

    def parakeet_capi_load_error(self):
        return b"see the log"


@pytest.fixture
def use_library(monkeypatch, data_dir):
    monkeypatch.setattr(config, "DATA_DIR", data_dir / "Jörg")
    folder = data_dir / "Jörg" / "models"
    folder.mkdir(parents=True)
    (folder / parakeet.MODEL_FILE).write_bytes(b"model")
    monkeypatch.setattr(parakeet, "MODEL", parakeet.Download(
        "http://127.0.0.1:9/", 5, hashlib.sha256(b"model").hexdigest(), "Das Parakeet-Modell",
    ))

    def install(library: FakeLibrary) -> FakeLibrary:
        monkeypatch.setattr(parakeet, "library_path", lambda: folder / "parakeet.dll")
        library.model = folder / parakeet.MODEL_FILE
        monkeypatch.setattr(parakeet, "_open_library", lambda _path: library)
        return library

    return install


def test_text_with_umlauts_arrives_and_dictionary_replacements_still_work(use_library):
    library = use_library(FakeLibrary())
    transcriber = parakeet.Transcriber(NAME, "auto")
    assert (transcriber.model_name, transcriber.device, transcriber.note) == (NAME, "vulkan", "")

    result = transcriber.transcribe(np.ones(RATE * 2, np.float32), "de", 5, ["Murmel"], True, "davor", True)
    assert (result.text, result.language) == ("Grüße aus Köln, schöne Straße.", "de")
    assert transcriber.transcribe(np.ones(RATE, np.float32), "auto", 1, []).language == ""  # not known, so not claimed
    assert not library.open_strings  # everything the library returned was freed

    done = pipeline.process(
        result.text, "work", {**config.DEFAULTS, "llm": {"enabled": False}}, [Correction("Köln", "Bonn")], [], [], None, "",
    )
    assert "Grüße aus Bonn" in done.text


def test_long_audio_is_cut_at_quiet_moments_without_losing_any(use_library):
    library = use_library(FakeLibrary(text="Teil"))
    transcriber = parakeet.Transcriber(NAME, "cpu")
    library.runs.clear()
    audio = np.random.default_rng(1).uniform(0.1, 0.5, RATE * 70).astype(np.float32)
    for second in (25, 50):
        audio[RATE * second:RATE * second + RATE // 5] = 0.0

    assert transcriber.transcribe(audio, "de", 1, []).text == "Teil Teil Teil"
    lengths = [piece.size / RATE for piece in library.runs]
    assert lengths[0] == pytest.approx(25.6, abs=0.1) and lengths[1] == pytest.approx(25.5, abs=0.1)
    end = int(parakeet.END_SILENCE_S * RATE)
    assert np.array_equal(np.concatenate([piece[:-end] for piece in library.runs]), audio)


@pytest.mark.parametrize("seconds", [30.001, 45, 61])
def test_no_piece_is_longer_than_the_limit(seconds):
    audio = np.ones(int(RATE * seconds), np.float32)
    pieces = parakeet.split_long(audio)
    assert max(p.size for p in pieces) <= parakeet.MAX_PIECE_S * RATE
    assert sum(p.size for p in pieces) == audio.size


def test_short_audio_is_padded_because_the_model_invents_words_on_it(use_library):
    library = use_library(FakeLibrary())
    transcriber = parakeet.Transcriber(NAME, "cpu")
    transcriber.transcribe(np.ones(RATE // 5, np.float32), "de", 1, [])
    assert library.runs[-1].size == RATE and library.runs[-1].sum() == RATE // 5


def test_silence_follows_the_audio_because_the_model_invents_an_ending_without_it(use_library):
    library = use_library(FakeLibrary())
    transcriber = parakeet.Transcriber(NAME, "cpu")
    transcriber.transcribe(np.ones(RATE * 3, np.float32), "de", 1, [])
    assert library.runs[-1].size == RATE * 3.5 and not library.runs[-1][RATE * 3:].any()


def test_a_failed_transcription_reports_the_librarys_reason(use_library):
    library = use_library(FakeLibrary())
    transcriber = parakeet.Transcriber(NAME, "auto")
    library.broken = True
    with pytest.raises(RuntimeError, match="Gerät verloren"):
        transcriber.transcribe(np.ones(RATE, np.float32), "de", 1, [])


# --- when it does not run ------------------------------------------------------------------
@pytest.mark.parametrize("library", [FakeLibrary(gpu=False), FakeLibrary(broken=True)], ids=["no card", "card fails"])
def test_without_a_usable_card_it_runs_on_the_cpu_and_says_so(use_library, library):
    use_library(library)
    transcriber = parakeet.Transcriber(NAME, "auto")
    assert transcriber.device == "cpu" and "rechnet auf dem Prozessor" in transcriber.note
    assert library.open_contexts == 1  # the failed one was freed
    with pytest.raises(RuntimeError, match="Parakeet kann die Grafikkarte nicht nutzen"):
        parakeet.Transcriber(NAME, "cuda")
    assert parakeet.Transcriber(NAME, "cpu").note == ""  # that is what was asked for


def test_what_the_library_printed_for_the_graphics_card_stays_in_the_log(use_library, caplog):
    use_library(FakeLibrary(broken=True))
    with caplog.at_level("INFO"):
        parakeet.Transcriber(NAME, "auto")
    assert "using device: Vulkan0" in caplog.text and "Gerät verloren" in caplog.text


@pytest.mark.parametrize("device", ["auto", "cuda", "cpu"])
def test_a_damaged_model_is_fetched_again_and_then_works(use_library, monkeypatch, device):
    library = use_library(FakeLibrary())
    fetched = []

    def fetch(_item, target):
        fetched.append(target)
        target.write_bytes(b"model")
        return target

    monkeypatch.setattr(parakeet, "_fetch", fetch)
    library.model.write_bytes(b"mod")
    transcriber = parakeet.Transcriber(NAME, device)
    assert fetched == [library.model] and transcriber.note == ""
    assert transcriber.device == ("cpu" if device == "cpu" else "vulkan")


def test_a_failed_download_is_not_blamed_on_the_graphics_card(use_library, monkeypatch):
    library = use_library(FakeLibrary())

    def fetch(_item, _target):
        raise ConnectionError("offline")

    monkeypatch.setattr(parakeet, "_fetch", fetch)
    for device in ("auto", "cuda"):
        library.model.write_bytes(b"mod")
        with pytest.raises(parakeet.DownloadError, match="^Das Parakeet-Modell konnte nicht ganz heruntergeladen"):
            parakeet.Transcriber(NAME, device)


def test_after_a_crash_while_loading_the_model_is_checked_first(use_library, monkeypatch, caplog):
    library = use_library(FakeLibrary())
    library.model.write_bytes(b"crashes the process")
    left_behind = config.DATA_DIR / "parakeet-1.log"
    left_behind.write_text("letzte Worte", encoding="utf-8")
    monkeypatch.setattr(parakeet, "_fetch", lambda _item, target: (target.write_bytes(b"model"), target)[1])
    parakeet.Transcriber(NAME, "auto")
    assert library.open_contexts == 1 and "letzte Worte" in caplog.text
    assert list(config.DATA_DIR.glob("parakeet-*.log")) == []


def test_a_library_that_does_not_start_stops_before_the_model_download(monkeypatch, tmp_path):
    broken = tmp_path / "parakeet.dll"
    broken.write_bytes(b"not a library")
    monkeypatch.setattr(parakeet, "library_path", lambda: broken)
    monkeypatch.setattr(parakeet, "model_path", lambda **_kwargs: pytest.fail("must not download the model"))
    for device in ("auto", "cpu"):
        with pytest.raises(parakeet.LibraryError, match="Grafiktreiber aktualisieren oder ein anderes Sprachmodell"):
            parakeet.Transcriber(NAME, device)


@pytest.fixture
def whisper(monkeypatch) -> list[tuple[str, str]]:
    """Replaces the Whisper module; the list shows what was loaded."""
    loaded: list[tuple[str, str]] = []

    class Transcriber:
        def __init__(self, model_name, device):
            loaded.append((model_name, device))
            self.model_name, self.device = model_name, device

    fake = types.ModuleType("engine.stt")
    fake.Transcriber, fake.CPU_FALLBACK_MODEL = Transcriber, "small"
    monkeypatch.setitem(sys.modules, "engine.stt", fake)
    monkeypatch.setattr("engine.stt", fake, raising=False)
    return loaded


def test_the_model_name_decides_which_engine_runs(use_library, whisper):
    use_library(FakeLibrary())
    transcriber, note = sttproc._load_transcriber(NAME, "auto")
    assert isinstance(transcriber, parakeet.Transcriber) and note == "" and whisper == []
    assert sttproc._load_transcriber("large-v3-turbo", "auto")[1] == ""
    assert whisper == [("large-v3-turbo", "auto")]


def test_a_library_that_does_not_start_falls_back_to_the_small_whisper_model(monkeypatch, whisper):
    def fail(*_args):
        raise parakeet.LibraryError("Parakeet startet auf diesem PC nicht.")

    monkeypatch.setattr(parakeet, "Transcriber", fail)
    _transcriber, note = sttproc._load_transcriber(NAME, "auto")
    assert whisper == [("small", "cpu")]
    assert "Parakeet startet auf diesem PC nicht." in note and "kleine CPU-Modell" in note
    for device in ("cuda", "cpu"):  # chosen on purpose, so the reason is shown instead of another model
        with pytest.raises(parakeet.LibraryError):
            sttproc._load_transcriber(NAME, device)


def test_a_failed_download_is_reported_instead_of_replaced(monkeypatch, whisper):
    def fail():
        raise RuntimeError("Die Parakeet-Bibliothek konnte nicht heruntergeladen werden.")

    monkeypatch.setattr(parakeet, "library_path", fail)
    with pytest.raises(RuntimeError, match="heruntergeladen"):
        sttproc._load_transcriber(NAME, "auto")
    assert whisper == []


def test_parakeet_does_not_import_whisper():
    code = "import sys, engine.parakeet, engine.sttproc; print([m for m in ('faster_whisper', 'ctranslate2') if m in sys.modules])"
    root = Path(__file__).resolve().parent.parent
    assert subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True).stdout.strip() == "[]"


@pytest.mark.parametrize("model, note, expected, fallback", [
    (NAME, "Parakeet rechnet auf dem Prozessor", "Parakeet rechnet auf dem Prozessor", False),
    ("small", "", "NVIDIA-Treiber prüfen", True),
])
def test_the_app_tells_the_user_why_the_model_runs_differently(monkeypatch, model, note, expected, fallback):
    import asyncio

    from engine import server

    class Service:
        def __init__(self, *wanted):
            self.wanted, self.model_name, self.device, self.note = wanted, model, "cpu", note

        def load(self):
            pass

    monkeypatch.setattr(server, "SttService", Service)
    engine = server.Engine()
    sent = []

    async def broadcast(message):
        sent.append(message)

    engine.broadcast = broadcast
    asyncio.run(engine._load_model())
    notices = [m["text"] for m in sent if m["type"] == "notice"]
    assert len(notices) == 1 and expected in notices[0]
    assert engine._stt_info()["fallback"] is fallback


def test_a_card_that_fails_only_after_unloading_is_reported_once():
    import asyncio

    from engine import server

    class Service:
        model_name, device, note, loaded = NAME, "vulkan", "", False

        def load(self):
            self.device, self.note = "cpu", "Parakeet rechnet auf dem Prozessor"

    engine, sent = server.Engine(), []
    engine.transcriber = Service()

    async def broadcast(message):
        sent.append(message)

    async def dictate_twice():
        for _ in range(2):
            engine._prefetch_model()
            await engine._prefetch

    engine.broadcast = broadcast
    asyncio.run(dictate_twice())
    assert sent == [{"type": "notice", "warning": True, "text": "Parakeet rechnet auf dem Prozessor"}]


@pytest.mark.parametrize("slow_fails", [False, True])
def test_the_model_chosen_last_runs_even_when_an_earlier_choice_is_ready_later(monkeypatch, slow_fails):
    import asyncio

    from engine import server

    may_finish, unloaded = threading.Event(), []

    class Service:
        note = ""

        def __init__(self, model, device):
            self.wanted, self.model_name, self.device = (model, device), model, "cuda"

        def load(self):
            if self.model_name == NAME:
                assert may_finish.wait(5)
                if slow_fails:
                    raise RuntimeError("kein Netz")

        def unload(self):
            unloaded.append(self.model_name)

    async def choose_two():
        engine.settings = {**engine.settings, "model": NAME}
        first = asyncio.create_task(engine._load_model())
        await asyncio.sleep(0)
        engine.settings = {**engine.settings, "model": "large-v3-turbo"}
        await engine._load_model()
        may_finish.set()
        await first

    monkeypatch.setattr(server, "SttService", Service)
    engine = server.Engine()
    asyncio.run(choose_two())
    assert engine.transcriber.model_name == "large-v3-turbo" and engine.state == "idle"
    assert unloaded == ([] if slow_fails else [NAME])
