"""The speech model process: started on demand, ended when idle, restarted after a crash."""
import sys
from pathlib import Path

import numpy as np
import pytest

from engine import sttproc

WORKER = Path(__file__).with_name("stt_fake_worker.py")


@pytest.fixture(autouse=True)
def fake_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("MURMEL_DATA_DIR", str(tmp_path))  # the child logs into the test folder
    monkeypatch.setattr(sttproc, "_engine_command", lambda *args: ([sys.executable, str(WORKER), *args], None))


def test_model_process_answers_and_reports_what_runs():
    service = sttproc.SttService("large-v3-turbo", "auto")
    try:
        assert not service.loaded
        result = service.transcribe(np.zeros(1600, np.float32), "de", 1, ["Murmel"], context="davor")
        assert result.text == "1600|de|Murmel|davor"
        assert service.transcribe(np.zeros(1600, np.float32), "de", 1, [], draft=True).text == "1600|de|||draft"
        assert service.loaded
        assert (service.model_name, service.device) == ("large-v3-turbo", "cuda")
    finally:
        service.unload()


def test_idle_unload_ends_the_process_and_the_next_request_starts_it_again():
    service = sttproc.SttService("small", "cpu")
    try:
        service.load()
        first = service._proc
        assert not service.unload_if_idle(3600)  # used just now
        assert service.unload_if_idle(0)
        assert not service.loaded and first.poll() is not None
        assert service.transcribe(np.zeros(800, np.float32), "de", 1, []).text.startswith("800|")
        assert service.loaded
    finally:
        service.unload()


def test_a_crashed_model_process_fails_the_request_and_recovers():
    service = sttproc.SttService("small", "cpu")
    try:
        with pytest.raises(RuntimeError):
            service.transcribe(np.zeros(13, np.float32), "de", 1, [])
        assert not service.loaded
        assert service.transcribe(np.zeros(5, np.float32), "de", 1, []).text.startswith("5|")
    finally:
        service.unload()


def test_a_model_that_cannot_load_reports_the_reason():
    service = sttproc.SttService("kaputt", "cpu")
    with pytest.raises(RuntimeError, match="Modell fehlt"):
        service.load()
    assert not service.loaded


def test_prompt_puts_the_words_first_and_ends_with_the_text_before():
    from engine.stt import build_prompt

    assert build_prompt([], "") is None
    assert build_prompt(["Murmel", "Whisper"], "") == "Murmel, Whisper"
    assert build_prompt([], "Ich gehe morgen") == "Ich gehe morgen"
    assert build_prompt(["Murmel"], "Ich gehe morgen") == "Murmel. Ich gehe morgen"
    long = build_prompt([], "wort " * 100)
    assert len(long) <= sttproc.MAX_CONTEXT_CHARS and long.startswith("wort")
