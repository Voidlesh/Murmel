"""Dictation with ElevenLabs in the whole engine: live text, every way back to the local model, Esc at any moment."""
import asyncio
import logging
import sqlite3
import time

import numpy as np
import pytest

from engine import audio, elevenlabs, secretstore, server, store
from engine.sttproc import SttResult
from fake_elevenlabs import KEY, FakeElevenLabs
from test_dictation_live import FakeTranscriber, live_messages, silence, tone, wait_for
from test_dictation_type import engine, field  # noqa: F401  (fixtures: an engine that types into a fake field)

SENTENCE = "Hallo Welt, das ist ein Test."


class LocalModel(FakeTranscriber):
    """The local model as SttService: not loaded until it is used."""

    wanted = ("large-v3-turbo", "auto")
    model_name = "large-v3-turbo"

    def __init__(self) -> None:
        super().__init__()
        self.loaded = False
        self.loads = self.unloads = 0
        self.delay_s = 0.0
        self.broken = False

    def load(self) -> None:
        self.loads += not self.loaded
        self.loaded = True

    def transcribe(self, samples, *args, **kwargs):
        self.load()
        if self.broken:
            raise RuntimeError("Modell fehlt")
        if not kwargs.get("draft"):
            time.sleep(self.delay_s)
        self.calls.append({"seconds": samples.size / audio.SAMPLE_RATE, "draft": kwargs.get("draft", False)})
        return SttResult("lokaler Text", "de", 1)

    def unload(self) -> bool:
        self.unloads += 1
        self.loaded = False
        return True


@pytest.fixture
def cloud(engine, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "CLOUD_TICK_S", 0.01)
    secretstore.save_key(engine.account_dir, KEY)
    engine.settings = {**engine.settings, "stt_engine": "elevenlabs"}
    engine.transcriber = LocalModel()
    return FakeElevenLabs()


def play(monkeypatch, fake, scenario):
    async def main():
        async with fake as url:
            monkeypatch.setattr(elevenlabs, "REALTIME_URL", url)
            await scenario()
            await asyncio.sleep(0.05)  # what still runs in the background may show itself

    asyncio.run(main())


def last_item(engine):  # noqa: F811
    return next(m for m in reversed(engine.sent) if m["type"] == "transcript")["item"]


def notices(engine):  # noqa: F811
    return [m["text"] for m in engine.sent if m["type"] == "notice"]


async def speak(engine, samples):  # noqa: F811
    """Push audio in small steps, like a microphone (but faster)."""
    for start in range(0, samples.size, 3200):
        engine.recorder.push(samples[start:start + 3200])
        await asyncio.sleep(0.011)


def test_text_grows_in_the_field_and_the_local_model_stays_out_of_memory(engine, field, cloud, monkeypatch):  # noqa: F811
    cloud.partials = ["Hallo", "Hallo Welt das", "Hallo Weld das ist ein", "Hallo Welt, das ist ein Test"]
    before_release = []

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(4))
        await wait_for(lambda: "ist" in field.text)
        before_release.append(field.text)
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert before_release[0].startswith("Lieber Max, Hallo")
    assert field.text == f"Lieber Max, {SENTENCE}"
    assert engine.pasted == []  # corrected in place, not pasted a second time
    item = last_item(engine)
    assert item["stt_model"] == "scribe_v3_live" and not item["stt_fallback"]
    assert item["process_ms"] < 2000
    assert engine.transcriber.loads == 0 and engine.transcriber.calls == []
    assert notices(engine) == []


def test_grey_preview_shows_the_partial_text(engine, cloud, monkeypatch):  # noqa: F811
    engine.settings = {**engine.settings, "dictation_live_mode": "overlay"}
    cloud.partials = ["Hallo", "Hallo Welt"]

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(3))
        await wait_for(lambda: any(m["tail"] == "Hallo Welt" for m in live_messages(engine)))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert engine.pasted == [SENTENCE]
    assert live_messages(engine)[-1]["tail"] == ""


def test_a_dictation_longer_than_the_servers_own_commit(engine, field, cloud, monkeypatch):  # noqa: F811
    cloud.segments = ["Erster Teil.", "Zweiter Teil.", "Dritter Teil."]
    cloud.partials = ["Erster", "Erster Teil"]

    async def scenario():
        await engine.start_recording()
        await speak(engine, np.concatenate([tone(22), silence(0.5), tone(22), silence(0.5), tone(2)]))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert field.text == "Lieber Max, Erster Teil. Zweiter Teil. Dritter Teil."
    assert cloud.auto_commits == 0


def test_a_very_short_press_sends_nothing_to_the_local_model(engine, field, cloud, monkeypatch):  # noqa: F811
    async def scenario():
        await engine.start_recording()
        engine.recorder.push(tone(0.2))
        await engine.stop_recording()
        await wait_for(lambda: cloud.closed == cloud.connections)

    play(monkeypatch, cloud, scenario)

    assert engine.state_detail == "Nichts gehört"
    assert cloud.manual_commits == [] and engine.transcriber.calls == []
    assert field.text == "Lieber Max, "


def fails_after(kind):
    def prepare(fake):
        fake.error_after_s = (3.0, kind)
    return prepare


def wrong_key(fake):
    fake.error_at_start = "auth_error"


def no_credits(fake):
    fake.error_at_start = "quota_exceeded"


def commit_refused(fake):
    fake.error_on_commit = "commit_throttled"


def never_answers(fake):
    fake.answer_delay_s = 30


def never_starts(fake):
    fake.start_delay_s = 30


@pytest.mark.parametrize("prepare, told", [
    (fails_after(""), "Keine Verbindung"), (fails_after("transcriber_error"), "Fehler gemeldet"),
    (wrong_key, "API-Schlüssel"), (no_credits, "Guthaben"), (commit_refused, "Fehler gemeldet"),
    (never_answers, "nicht rechtzeitig"), (never_starts, "nicht rechtzeitig"),
])
def test_every_failure_ends_with_the_local_text_exactly_once(
    engine, field, cloud, monkeypatch, caplog, prepare, told,  # noqa: F811
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(server, "CLOUD_SLOW_S", 0.1)
    monkeypatch.setattr(server, "CLOUD_TIMEOUT_S", 0.3)
    prepare(cloud)
    cloud.partials = ["Hallo Welt", "Hallo Welt das ist"]

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(4))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert field.text + "".join(engine.pasted) in ("Lieber Max, Lokaler Text.", "Lieber Max, lokaler Text.")
    assert sum(c["seconds"] for c in engine.transcriber.calls if not c["draft"]) == pytest.approx(4, abs=0.01)
    item = last_item(engine)
    assert item["stt_model"] == "large-v3-turbo" and item["stt_fallback"]
    assert len(notices(engine)) == 1 and told in notices(engine)[0]
    assert engine.state == "idle"
    everything = str(engine.sent) + "".join(r.getMessage() for r in caplog.records if r.name.startswith("engine"))
    assert KEY not in everything and "secret details" not in everything


def test_without_internet_the_local_live_text_takes_over_while_speaking(engine, field, cloud, monkeypatch):  # noqa: F811
    async def scenario():
        monkeypatch.setattr(elevenlabs, "REALTIME_URL", "ws://127.0.0.1:9/")
        monkeypatch.setattr(elevenlabs, "CONNECT_TIMEOUT_S", 0.2)
        await engine.start_recording()
        engine.recorder.push(tone(2))
        await wait_for(lambda: field.pastes)  # nothing of ElevenLabs is in the field, so typing goes on
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert field.text.lower() == "lieber max, lokaler text."
    assert last_item(engine)["stt_fallback"]


def test_words_of_elevenlabs_stay_untouched_until_the_local_text_is_finished(engine, field, cloud, monkeypatch):  # noqa: F811
    cloud.partials = ["Hallo Welt", "Hallo Welt das ist"]
    cloud.error_after_s = (3.0, "")
    seen = []

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(2.4))
        await wait_for(lambda: "Welt" in field.text)
        await speak(engine, np.concatenate([tone(4), silence(1), tone(1)]))
        await wait_for(lambda: engine.transcriber.calls)  # finished pieces are transcribed, but not typed yet
        seen.append(field.text)
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert "okal" not in seen[0] and "Hallo" in seen[0]
    assert "Hallo" not in field.text and field.text.startswith("Lieber Max, ")


def test_a_recording_nobody_could_recognize_is_kept(engine, cloud, monkeypatch):  # noqa: F811
    wrong_key(cloud)
    engine.transcriber.broken = True

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(2))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    kept = list((engine.account_dir / "audio").glob("nicht-erkannt-*.wav"))
    assert len(kept) == 1 and str(kept[0]) in engine.state_detail
    assert sum(c.size for c in audio.read_wav_chunks(kept[0])) == 2 * audio.SAMPLE_RATE


def esc_while_connecting(fake, _engine):
    fake.start_delay_s = 30


def esc_while_waiting(fake, _engine):
    fake.answer_delay_s = 30


def esc_in_the_fallback(fake, engine):  # noqa: F811
    fake.error_at_start = "quota_exceeded"
    engine.transcriber.delay_s = 0.5


@pytest.mark.parametrize("prepare", [esc_while_connecting, esc_while_waiting, esc_in_the_fallback])
@pytest.mark.parametrize("released", [False, True])
def test_esc_stops_at_once_in_every_phase(engine, field, cloud, monkeypatch, prepare, released):  # noqa: F811
    prepare(cloud, engine)
    took = []

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(1))
        stop = asyncio.create_task(engine.stop_recording()) if released else None
        await asyncio.sleep(0.1)
        assert engine.state == ("processing" if released else "recording")
        engine.hotkey.set_recording(not released)  # as the key handling has it at this moment
        started = time.perf_counter()
        pressed = []
        engine.hotkey._on_cancel = lambda: pressed.append(asyncio.create_task(engine.cancel_recording()))
        engine.hotkey._escape()
        await pressed[0]
        took.append(time.perf_counter() - started)
        assert engine.state == "idle" and engine.state_detail == "Abgebrochen"
        if stop:
            await stop
        await wait_for(lambda: cloud.closed == cloud.connections or cloud.start_delay_s or cloud.answer_delay_s)

    play(monkeypatch, cloud, scenario)

    assert took[0] < 0.1
    assert engine.pasted == [] and field.text == "Lieber Max, "
    assert not any(m["type"] == "transcript" for m in engine.sent)
    assert engine.state_detail == "Abgebrochen"  # the cancelled dictation changes nothing afterwards


def test_a_new_dictation_right_after_esc_is_not_disturbed(engine, field, cloud, monkeypatch):  # noqa: F811
    cloud.answer_delay_s = 0.3

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(1))
        stop = asyncio.create_task(engine.stop_recording())
        await asyncio.sleep(0.05)
        await engine.cancel_recording()
        await engine.start_recording()
        await stop
        assert engine.state == "recording" and engine._dictation
        await speak(engine, tone(1))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert engine.pasted == [SENTENCE]


def test_esc_after_the_release_does_nothing_for_other_dictations(engine):  # noqa: F811
    pressed = []
    engine.hotkey._on_cancel = lambda: pressed.append(1)
    engine.hotkey._escape()
    assert pressed == []


def test_switching_during_a_dictation_takes_effect_afterwards(engine, field, cloud, monkeypatch):  # noqa: F811
    loads = []

    class Service(LocalModel):
        note = ""

        def __init__(self, model, device):
            super().__init__()
            self.wanted = (model, device)

        def load(self):
            if not self.loaded:
                loads.append(engine.state)
            super().load()

    monkeypatch.setattr(server, "SttService", Service)

    async def scenario():
        await engine.start_recording()
        await engine.api_set_settings({"stt_engine": "local"})
        await speak(engine, tone(1))
        assert engine.state == "recording" and loads == []
        await engine.stop_recording()
        await wait_for(lambda: engine.transcriber.loaded and engine.state == "idle")
        # and back again, while a local dictation runs
        await engine.start_recording()
        await engine.api_set_settings({"stt_engine": "elevenlabs"})
        local = engine.transcriber
        await speak(engine, tone(1))
        assert local.loaded
        await engine.stop_recording()
        await wait_for(lambda: not engine.transcriber.loaded)

    play(monkeypatch, cloud, scenario)

    models = [m["item"]["stt_model"] for m in engine.sent if m["type"] == "transcript"]
    assert models == ["scribe_v3_live", "large-v3-turbo"]
    assert loads == ["loading"]
    assert engine.settings["model"] == "large-v3-turbo"  # the local choice survives the switching
    assert cloud.connections == 1


def test_the_local_model_leaves_memory_soon_even_if_it_should_never_be_unloaded(engine, cloud, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "IDLE_CHECK_S", 0.01)
    engine.settings = {**engine.settings, "model_idle_unload_min": 0}
    asked = []
    engine.transcriber.loaded = True
    engine.transcriber.unload_if_idle = lambda idle_s: asked.append(idle_s) or engine.transcriber.unload()

    async def scenario():
        task = asyncio.create_task(engine._idle_unload_loop())
        await wait_for(lambda: engine.state_detail == server.CLOUD_DETAIL)
        task.cancel()

    asyncio.run(scenario())

    assert asked == [120] and not engine.transcriber.loaded


def test_sessions_use_the_local_model_even_with_elevenlabs(engine, cloud, monkeypatch):  # noqa: F811
    monkeypatch.setattr(server, "SESSION_TICK_S", 0.01)

    async def scenario():
        await engine.api_session_start(source="mic")
        engine.recorder.push(tone(2))
        await engine.api_session_stop()

    play(monkeypatch, cloud, scenario)

    assert cloud.connections == 0 and engine.transcriber.calls


def test_the_wait_does_not_include_saving_the_audio(engine, cloud, monkeypatch):  # noqa: F811
    engine.settings = {**engine.settings, "keep_audio": True}
    save = audio.save_wav
    monkeypatch.setattr(audio, "save_wav", lambda *args: time.sleep(0.8) or save(*args))

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(1))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert last_item(engine)["process_ms"] < 700


def test_an_older_history_gets_the_new_columns_and_keeps_its_entries(tmp_path):
    path = tmp_path / "murmel.db"
    old = store.Store(path)
    old.add_transcript({"text": "Alt", "raw_text": "Alt", "words": 1, "duration_s": 1.0})
    old.close()
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE transcripts DROP COLUMN stt_model")
        db.execute("ALTER TABLE transcripts DROP COLUMN stt_fallback")
    db.close()

    new = store.Store(path)

    [item] = new.list_transcripts()
    assert (item["text"], item["stt_model"], item["stt_fallback"]) == ("Alt", "", 0)
    new.close()


class SlowClient:
    """A window of the app: sending to it gives other events their turn, like the real connection."""

    async def send(self, _data) -> None:
        await asyncio.sleep(0)


@pytest.fixture
def with_window(engine):  # noqa: F811
    record = engine.broadcast
    engine.clients = {SlowClient()}

    async def both(msg):
        await record(msg)
        await type(engine).broadcast(engine, msg)

    engine.broadcast = both


async def start_and_end_at_once(engine, how):  # noqa: F811
    """The microphone opens slowly: the release or Esc is already waiting when start_recording gives way."""
    end = engine.stop_recording if how == "stop" else engine.cancel_recording
    await asyncio.gather(asyncio.create_task(engine.start_recording()), asyncio.create_task(end()))
    assert engine._dictation is None and engine.state == "idle" and not engine.recorder.active


@pytest.mark.parametrize("how", ["stop", "cancel"])
@pytest.mark.parametrize("mode", ["local", "elevenlabs"])
def test_a_dictation_ended_while_it_starts_takes_no_audio_of_a_session(
    engine, cloud, with_window, monkeypatch, mode, how,  # noqa: F811
):
    monkeypatch.setattr(server, "SESSION_TICK_S", 0.05)
    engine.settings = {**engine.settings, "stt_engine": mode}

    async def scenario():
        await start_and_end_at_once(engine, how)
        await engine.api_session_start(source="mic")
        await speak(engine, tone(4))
        await engine.api_session_stop()

    play(monkeypatch, cloud, scenario)

    assert cloud.audio_s == 0
    assert sum(c["seconds"] for c in engine.transcriber.calls if not c["draft"]) == pytest.approx(4, abs=0.01)


@pytest.mark.parametrize("how", ["stop", "cancel"])
@pytest.mark.parametrize("mode", ["local", "elevenlabs"])
def test_a_dictation_ended_while_it_starts_takes_no_audio_of_the_next_one(
    engine, cloud, with_window, monkeypatch, mode, how,  # noqa: F811
):
    monkeypatch.setattr(server, "SttService", lambda *_args: LocalModel())
    engine.settings = {**engine.settings, "stt_engine": mode}

    async def scenario():
        await start_and_end_at_once(engine, how)
        engine.settings = {**engine.settings, "stt_engine": "local"}
        await engine.start_recording()
        await speak(engine, tone(4))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert cloud.audio_s == 0
    assert last_item(engine)["duration_s"] == 4.0


def test_a_loop_never_reads_the_audio_of_another_recording(engine):  # noqa: F811
    async def scenario():
        await engine.start_recording()
        first = engine._dictation
        engine._dictation = None  # whatever may lose it: the loop has to notice by itself
        engine.recorder.push(tone(1))
        await asyncio.sleep(0.1)
        assert first.chunks == [] and first.task.done()
        assert engine.recorder.pending.size == 16000

    asyncio.run(scenario())


def test_esc_leaves_the_microphone_of_a_session_alone(engine):  # noqa: F811
    async def scenario():
        await engine.api_session_start(source="mic")
        await engine.cancel_recording()
        await engine.stop_recording()
        assert engine.recorder.active
        await engine.api_session_stop()

    asyncio.run(scenario())


def test_esc_before_the_paste_leaves_neither_text_nor_entry(engine, cloud, monkeypatch):  # noqa: F811
    process = engine._process_text
    monkeypatch.setattr(engine, "_process_text", lambda *a, **k: time.sleep(0.3) or process(*a, **k))

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(1))
        stop = asyncio.create_task(engine.stop_recording())
        await asyncio.sleep(0.2)
        await engine.cancel_recording()
        await stop

    play(monkeypatch, cloud, scenario)

    assert engine.pasted == [] and engine.store.list_transcripts() == []
    assert engine.state_detail == "Abgebrochen"


@pytest.mark.parametrize("leave", ["esc", "logout"])
def test_a_text_that_is_already_in_the_field_counts_as_finished(engine, cloud, monkeypatch, leave):  # noqa: F811
    engine.settings = {**engine.settings, "keep_audio": True, "dictation_live_mode": "overlay"}
    save, database = audio.save_wav, engine.account_dir / "murmel.db"
    monkeypatch.setattr(audio, "save_wav", lambda *a: time.sleep(0.3) or save(*a))

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(1))
        stop = asyncio.create_task(engine.stop_recording())
        await wait_for(lambda: engine.pasted)
        await (engine.cancel_recording() if leave == "esc" else engine.api_auth_logout())
        await stop

    play(monkeypatch, cloud, scenario)

    history = store.Store(database)
    assert [i["text"] for i in history.list_transcripts()] == engine.pasted == [SENTENCE]
    history.close()
    assert last_item(engine)["text"] == SENTENCE
    assert not any(m.get("detail") == "Abgebrochen" for m in engine.sent)


@pytest.mark.parametrize("use", ["fallback", "session"])
def test_the_small_cpu_model_is_announced_with_elevenlabs_too(engine, cloud, monkeypatch, use):  # noqa: F811
    monkeypatch.setattr(server, "SESSION_TICK_S", 0.01)

    class NoGraphicsCard(LocalModel):
        note = ""

        def load(self):
            super().load()
            self.model_name, self.device = "small", "cpu"

    engine.transcriber = NoGraphicsCard()
    cloud.error_at_start = "quota_exceeded"

    async def scenario():
        for _ in range(2):
            if use == "fallback":
                await engine.start_recording()
                await speak(engine, tone(2))
                await engine.stop_recording()
            else:
                await engine.api_session_start(source="mic")
                await speak(engine, tone(2))
                await engine.api_session_stop()
            await asyncio.sleep(0.05)
            engine.transcriber.unload()

    play(monkeypatch, cloud, scenario)

    assert sum("Grafikkarte" in text for text in notices(engine)) == 1  # told once, not with every dictation


def test_partials_without_a_final_text_go_to_the_local_model(engine, field, cloud, monkeypatch):  # noqa: F811
    cloud.partials, cloud.segments = ["Hallo", "Hallo Welt das ist ein"], [""]

    async def scenario():
        await engine.start_recording()
        await speak(engine, tone(3))
        await engine.stop_recording()

    play(monkeypatch, cloud, scenario)

    assert "okaler Text" in field.text + "".join(engine.pasted) and last_item(engine)["stt_fallback"]
