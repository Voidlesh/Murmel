"""Dictation in pieces: text appears at the cursor while speaking, the release only waits for the last piece."""
import asyncio

import numpy as np
import pytest

from engine import config, output, server
from engine.audio import SAMPLE_RATE
from engine.parakeet import MODEL_NAME as PARAKEET
from engine.sttproc import SttResult


def tone(seconds: float) -> np.ndarray:
    t = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    return (0.2 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)


def silence(seconds: float) -> np.ndarray:
    return np.zeros(int(SAMPLE_RATE * seconds), dtype=np.float32)


class FakeRecorder:
    """The microphone while the key is held: the test pushes audio, drain() hands it out like the real one."""

    def __init__(self) -> None:
        self.active = False
        self.pending = np.zeros(0, dtype=np.float32)

    def start(self, device=None, **kwargs) -> None:
        self.active = True

    def push(self, samples: np.ndarray) -> None:
        self.pending = np.concatenate([self.pending, samples])

    def drain(self) -> np.ndarray:
        out, self.pending = self.pending, np.zeros(0, dtype=np.float32)
        return out

    def stop(self) -> np.ndarray:
        self.active = False
        return self.drain()


class FakeTranscriber:
    model_name = "fake"
    device = "cuda"

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail_next = 0
        self.loaded = True

    def transcribe(self, audio, language, beam_size, vocabulary, strict=False, context="", draft=False):
        self.calls.append({"seconds": audio.size / SAMPLE_RATE, "beam": beam_size, "context": context, "draft": draft})
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("GPU weg")
        return SttResult(f"teil{len(self.calls)}", "de", 1)

    def load(self) -> None:
        self.loaded = True


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server, "DICTATION_TICK_S", 0.01)
    monkeypatch.setattr(server, "PREVIEW_INTERVAL_S", 0.01)
    monkeypatch.setattr(output, "caret_rect", lambda: [100, 200, 2, 18])
    monkeypatch.setattr(output, "foreground_app", lambda: ("notepad.exe", "Unbenannt"))
    monkeypatch.setattr(output, "focused_text_input", lambda: True)
    pasted: list[str] = []
    monkeypatch.setattr(output, "paste_text", lambda text, restore: pasted.append(text))
    eng = server.Engine()
    account = eng.accounts.register("Ann", "ann@example.de", "geheim123")
    eng._activate(account)
    eng.settings = {**eng.settings, "duck_audio": False, "keep_audio": False, "remove_fillers": False, "beam_size": 5,
                    "voice_commands": False, "dictation_live_mode": "overlay"}  # typing mode: test_dictation_type.py
    eng.recorder = FakeRecorder()
    eng.transcriber = FakeTranscriber()
    eng.state = "idle"
    eng.pasted = pasted
    eng.sent = []

    async def capture(msg):
        eng.sent.append(msg)

    eng.broadcast = capture
    return eng


async def wait_for(check, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Bedingung nicht erreicht")


def live_messages(engine) -> list[dict]:
    return [m for m in engine.sent if m["type"] == "dictation_live"]


def test_finished_pieces_are_transcribed_while_the_key_is_held(engine):
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        calls_before_release = len(engine.transcriber.calls)
        engine.recorder.push(tone(2))
        await engine.stop_recording()
        return calls_before_release

    calls_before_release = asyncio.run(scenario())

    assert calls_before_release >= 1  # the first piece was done before the key came up
    finals = [c for c in engine.transcriber.calls if c["beam"] == engine.settings["beam_size"]]
    assert len(finals) == 2  # one piece while speaking, only the rest after the release
    assert finals[1]["context"] == "teil1"  # the rest continues the sentence of the first piece
    assert len(engine.pasted) == 1 and engine.pasted[0].startswith("Teil1")
    shown = [m for m in live_messages(engine) if m["text"]]
    assert shown[0]["anchor"] == [100, 200, 2, 18]
    assert live_messages(engine)[-1] == {"type": "dictation_live", "text": "", "tail": "", "anchor": None}
    assert engine.state == "idle"


def test_the_newest_words_show_as_provisional_text(engine):
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(tone(2))  # no pause yet, nothing is cut
        await wait_for(lambda: any(m["tail"] for m in live_messages(engine)))
        await engine.stop_recording()

    asyncio.run(scenario())

    previews = [c for c in engine.transcriber.calls if c["beam"] == 1]
    assert previews and previews[0]["seconds"] >= 1.0
    assert all(c["draft"] for c in previews)
    finals = [c for c in engine.transcriber.calls if c["beam"] != 1]
    assert finals and not any(c["draft"] for c in finals)
    assert engine.pasted  # the pasted text comes from the full-quality pass, not the preview


def test_without_live_text_nothing_is_shown_but_pieces_still_run_early(engine):
    engine.settings = {**engine.settings, "dictation_live_text": False}

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: engine.transcriber.calls)
        await engine.stop_recording()

    asyncio.run(scenario())

    assert all(not m["text"] and not m["tail"] for m in live_messages(engine))
    assert all(c["beam"] != 1 for c in engine.transcriber.calls)  # no provisional passes
    assert len(engine.pasted) == 1 and engine.pasted[0].startswith("Teil1")


def test_silence_is_not_transcribed(engine):
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(silence(2))
        await asyncio.sleep(0.1)
        await engine.stop_recording()

    asyncio.run(scenario())

    assert engine.transcriber.calls == []
    assert engine.state_detail == "Nichts gehört"
    assert live_messages(engine)[-1]["text"] == ""


def test_a_piece_that_fails_while_speaking_is_done_on_release(engine):
    engine.transcriber.fail_next = 1

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: engine.transcriber.calls)
        await asyncio.sleep(0.05)
        await engine.stop_recording()

    asyncio.run(scenario())

    assert engine.state == "idle"
    assert len(engine.pasted) == 1 and engine.pasted[0].startswith("Teil2")  # retried, nothing lost


def test_cancel_clears_the_text_and_pastes_nothing(engine):
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        await engine.cancel_recording()

    asyncio.run(scenario())

    assert engine.pasted == []
    assert live_messages(engine)[-1]["text"] == ""
    assert engine.state_detail == "Abgebrochen"


def test_a_failing_start_switches_the_microphone_off_again(engine, monkeypatch):
    def locked():
        raise RuntimeError("database is locked")

    async def scenario():
        monkeypatch.setattr(engine, "_begin_dictation", locked)
        await engine.start_recording()
        assert engine.state == "error"
        assert not engine.recorder.active
        monkeypatch.undo()
        monkeypatch.setattr(output, "foreground_app", lambda: ("notepad.exe", "Unbenannt"))
        monkeypatch.setattr(output, "focused_text_input", lambda: True)
        monkeypatch.setattr(output, "caret_rect", lambda: None)
        await engine.start_recording()  # the next press works
        assert engine.state == "recording"
        await engine.cancel_recording()

    asyncio.run(scenario())


def test_recording_start_loads_an_unloaded_model(engine):
    engine.transcriber.loaded = False

    async def scenario():
        await engine.start_recording()
        await wait_for(lambda: engine.transcriber.loaded)
        await engine.cancel_recording()

    asyncio.run(scenario())

    assert engine.transcriber.loaded


class IdleService:
    loaded = True

    def __init__(self) -> None:
        self.asked: list[float] = []

    def unload_if_idle(self, idle_s: float) -> bool:
        self.asked.append(idle_s)
        self.loaded = False
        return True


def test_an_idle_model_is_unloaded_after_the_chosen_minutes(engine, monkeypatch):
    monkeypatch.setattr(server, "IDLE_CHECK_S", 0.01)
    engine.settings = {**engine.settings, "model_idle_unload_min": 5}
    engine.transcriber = IdleService()

    async def scenario():
        task = asyncio.create_task(engine._idle_unload_loop())
        await wait_for(lambda: "pausiert" in engine.state_detail)  # the state is set after the unload returns
        task.cancel()

    asyncio.run(scenario())

    assert engine.transcriber.asked[0] == 300
    assert "pausiert" in engine.state_detail


def test_no_unloading_while_recording_or_when_switched_off(engine, monkeypatch):
    monkeypatch.setattr(server, "IDLE_CHECK_S", 0.01)
    engine.transcriber = IdleService()

    async def scenario():
        task = asyncio.create_task(engine._idle_unload_loop())
        engine.settings = {**engine.settings, "model_idle_unload_min": 0}
        await asyncio.sleep(0.1)
        engine.settings = {**engine.settings, "model_idle_unload_min": 5}
        engine.recorder.active = True
        await asyncio.sleep(0.1)
        task.cancel()

    asyncio.run(scenario())

    assert engine.transcriber.asked == []


def test_a_piece_failing_after_release_keeps_the_rest(engine):
    calls = engine.transcriber.calls
    real = engine.transcriber.transcribe

    def fail_on_release(audio, *args, **kwargs):
        if len(calls) >= 1 and engine._dictation is None:  # after the release
            calls.append({"seconds": 0, "beam": 0, "context": ""})
            raise RuntimeError("GPU weg")
        return real(audio, *args, **kwargs)

    engine.transcriber.transcribe = fail_on_release

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await wait_for(lambda: any(m["text"] for m in live_messages(engine)))
        engine.recorder.push(tone(2))
        await engine.stop_recording()

    asyncio.run(scenario())

    assert len(engine.pasted) == 1 and engine.pasted[0].startswith("Teil1")
    assert any(m["type"] == "notice" and "fehlt" in m["text"] for m in engine.sent)
    assert engine.state == "idle"


def test_cancel_does_not_wait_for_a_slow_piece(engine):
    import threading

    gate = threading.Event()
    real = engine.transcriber.transcribe

    def slow(*args, **kwargs):
        gate.wait(5)
        return real(*args, **kwargs)

    engine.transcriber.transcribe = slow

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(np.concatenate([tone(4), silence(1.0)]))
        await asyncio.sleep(0.1)  # the first piece now waits for the "model"
        await asyncio.wait_for(engine.cancel_recording(), timeout=1.0)
        state = engine.state_detail
        gate.set()
        await asyncio.sleep(0.1)
        return state

    assert asyncio.run(scenario()) == "Abgebrochen"
    assert engine.pasted == []
    assert not [m for m in live_messages(engine) if m["text"]]  # the late piece is not shown anymore


def test_no_unloading_during_a_notes_session_or_a_job(engine, monkeypatch):
    monkeypatch.setattr(server, "IDLE_CHECK_S", 0.01)
    engine.transcriber = IdleService()
    engine.settings = {**engine.settings, "model_idle_unload_min": 5}

    async def scenario():
        task = asyncio.create_task(engine._idle_unload_loop())
        engine.session_id = 7
        await asyncio.sleep(0.1)
        engine.session_id = None
        engine._jobs[3] = object()
        await asyncio.sleep(0.1)
        engine._jobs.clear()
        task.cancel()

    asyncio.run(scenario())

    assert engine.transcriber.asked == []


def test_the_model_is_also_unloaded_after_an_error(engine, monkeypatch):
    monkeypatch.setattr(server, "IDLE_CHECK_S", 0.01)
    engine.transcriber = IdleService()
    engine.settings = {**engine.settings, "model_idle_unload_min": 5}
    engine.state = "error"

    async def scenario():
        task = asyncio.create_task(engine._idle_unload_loop())
        await wait_for(lambda: engine.transcriber.asked)
        task.cancel()

    asyncio.run(scenario())

    assert engine.state == "error"  # the error stays visible, only the memory is freed


def spoken_with_pauses(seconds: int) -> np.ndarray:
    """Four seconds of speech, a short pause, and so on."""
    return np.concatenate([tone(4), silence(1.0)] * (seconds // 5))


@pytest.mark.parametrize("model, device, pieces", [
    ("large-v3-turbo", "cuda", [4.3, 5, 5, 5, 5, 5, 0.7]),
    ("large-v3-turbo", "cpu", [4.3, 5, 5, 5, 5, 5, 0.7]),
    (PARAKEET, "vulkan", [24.3, 5.7]),
    (PARAKEET, "cpu", [14.3, 10.3, 5.4]),
])
def test_parakeet_is_not_cut_at_short_pauses_because_it_ends_the_sentence_there(model, device, pieces):
    dictation = server._new_dictation(False, model, device)
    dictation.feed(spoken_with_pauses(30))
    rest = dictation.segmenter.pending(60 * SAMPLE_RATE)[1].size / SAMPLE_RATE
    cut = [s.samples.size / SAMPLE_RATE for s in dictation.pending] + [rest]
    assert cut == pytest.approx(pieces, abs=0.11)


def test_a_long_dictation_with_parakeet_shows_its_whole_beginning_and_joins_the_pieces(engine):
    engine.transcriber.model_name, engine.transcriber.device = PARAKEET, "vulkan"

    async def scenario():
        await engine.start_recording()
        engine.recorder.push(spoken_with_pauses(15))
        await wait_for(lambda: any(m["tail"] for m in live_messages(engine)))
        before = list(engine.transcriber.calls)
        engine.recorder.push(spoken_with_pauses(15))
        await wait_for(lambda: any(c["beam"] == 5 for c in engine.transcriber.calls))
        await engine.stop_recording()
        return before

    before = asyncio.run(scenario())

    assert all(c["draft"] and c["seconds"] == pytest.approx(15) for c in before)  # no cut, and nothing missing in front
    finals = [c["seconds"] for c in engine.transcriber.calls if c["beam"] == 5]
    assert finals == pytest.approx([24.3, 5.7], abs=0.11)
    assert len(engine.pasted) == 1 and engine.pasted[0].count("eil") == 2
