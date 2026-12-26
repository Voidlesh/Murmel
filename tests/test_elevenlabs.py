"""The ElevenLabs client against a local server that behaves like the real service."""
import asyncio
import logging

import numpy as np
import pytest

from engine import elevenlabs
from engine.audio import SAMPLE_RATE
from fake_elevenlabs import KEY, FakeElevenLabs
from test_dictation_live import silence, tone


def run(monkeypatch, fake, scenario):
    async def main():
        async with fake as url:
            monkeypatch.setattr(elevenlabs, "REALTIME_URL", url)
            return await scenario()

    return asyncio.run(main())


async def dictate(samples, language="de", vocabulary=(), timeout_s=5.0) -> str:
    live = elevenlabs.LiveTranscription(KEY, language, list(vocabulary))
    for start in range(0, samples.size, 1600):
        live.feed(samples[start:start + 1600])
    live.finish()
    return await live.result(timeout_s)


def test_a_short_dictation_brings_its_text_without_any_partial(monkeypatch):
    fake = FakeElevenLabs()

    text = run(monkeypatch, fake, lambda: dictate(tone(0.8), vocabulary=["Murmel", "Jordan-Normalform"]))

    assert text == "Hallo Welt, das ist ein Test."
    assert fake.manual_commits == [0.8]
    query = fake.queries[0]
    assert query["model_id"] == ["scribe_v3_live"] and query["audio_format"] == ["pcm_16000"]
    assert query["language_code"] == ["de"] and query["keyterms"] == ["Murmel", "Jordan-Normalform"]
    assert "no_verbatim" not in query


def test_automatic_language_is_left_to_the_service(monkeypatch):
    fake = FakeElevenLabs()
    run(monkeypatch, fake, lambda: dictate(tone(1), language="auto"))
    assert "language_code" not in fake.queries[0]


def test_a_tiny_rest_is_filled_up_so_it_can_be_committed(monkeypatch):
    fake = FakeElevenLabs()
    run(monkeypatch, fake, lambda: dictate(tone(0.1)))
    assert fake.manual_commits == [0.5]


def test_a_long_dictation_is_committed_at_pauses_before_the_server_does_it(monkeypatch):
    fake = FakeElevenLabs()
    fake.segments = ["Eins.", "Zwei.", "Drei."]
    speech = np.concatenate([tone(12), silence(0.6), tone(11), silence(0.6), tone(24), silence(0.5), tone(3)])

    text = run(monkeypatch, fake, lambda: dictate(speech))

    assert text == "Eins. Zwei. Drei."
    assert fake.auto_commits == 0
    assert fake.manual_commits[0] == pytest.approx(23.9, abs=0.2)  # not at the first pause, that is too early
    assert fake.biggest_chunk_s <= 1.0


def test_speech_without_any_pause_is_committed_before_the_server_does_it(monkeypatch):
    fake = FakeElevenLabs()
    fake.segments = ["Eins.", "Zwei.", "Drei."]
    assert run(monkeypatch, fake, lambda: dictate(tone(70))) == "Eins. Zwei. Drei."
    assert fake.auto_commits == 0 and max(fake.manual_commits) <= 32


def test_a_commit_by_the_server_is_not_taken_for_the_final_answer(monkeypatch):
    fake = FakeElevenLabs()
    fake.auto_commit_s = 3
    fake.segments = ["Eins", "zwei."]

    async def scenario():
        live = elevenlabs.LiveTranscription(KEY, "de", [])
        live.feed(tone(4))
        while not live.committed:
            await asyncio.sleep(0.01)
        settled_early = await live.settled(0.05)
        live.feed(tone(1))
        live.finish()
        return settled_early, await live.result(5)

    assert run(monkeypatch, fake, scenario) == (False, "Eins zwei.")


def test_the_result_waits_for_the_answer_to_the_last_commit(monkeypatch):
    fake = FakeElevenLabs()
    fake.segments = ["Eins.", "Zwei."]
    fake.answer_delay_s = 0.2  # the release comes while the answer to the first commit is still missing
    speech = np.concatenate([tone(21), silence(0.5), tone(1)])
    assert run(monkeypatch, fake, lambda: dictate(speech)) == "Eins. Zwei."


@pytest.mark.parametrize("message, kind", sorted(elevenlabs.SERVER_ERRORS.items()))
def test_every_documented_error_ends_the_dictation_without_leaking_the_key(monkeypatch, caplog, message, kind):
    fake = FakeElevenLabs()
    fake.error_after_s = (0.5, message)
    caplog.set_level(logging.DEBUG)

    with pytest.raises(elevenlabs.ElevenLabsError) as caught:
        run(monkeypatch, fake, lambda: dictate(tone(1)))

    assert caught.value.kind == kind
    assert KEY not in str(caught.value) and "secret details" not in str(caught.value)
    own_logs = [r.getMessage() for r in caplog.records if r.name.startswith("engine")]
    assert own_logs and not any(KEY in m or "secret details" in m for m in own_logs)


def test_a_lost_connection_is_an_error_not_half_a_text(monkeypatch):
    fake = FakeElevenLabs()
    fake.error_after_s = (0.5, "")
    with pytest.raises(elevenlabs.ElevenLabsError) as caught:
        run(monkeypatch, fake, lambda: dictate(tone(1)))
    assert caught.value.kind == "connection"


def test_no_server_and_slow_server(monkeypatch):
    monkeypatch.setattr(elevenlabs, "REALTIME_URL", "ws://127.0.0.1:9/")
    with pytest.raises(elevenlabs.ElevenLabsError) as caught:
        asyncio.run(dictate(tone(1)))
    assert caught.value.kind in ("connection", "timeout")

    fake = FakeElevenLabs()
    fake.answer_delay_s = 1
    with pytest.raises(elevenlabs.ElevenLabsError) as caught:
        run(monkeypatch, fake, lambda: dictate(tone(1), timeout_s=0.2))
    assert caught.value.kind == "timeout"


def test_checking_a_key_sends_no_audio(monkeypatch):
    fake = FakeElevenLabs()
    run(monkeypatch, fake, lambda: elevenlabs.check_key(KEY))
    assert fake.connections == 1 and fake.audio_s == 0

    with pytest.raises(elevenlabs.ElevenLabsError) as caught:
        run(monkeypatch, FakeElevenLabs(), lambda: elevenlabs.check_key("falscher-schluessel-123"))
    assert caught.value.kind == "auth"


def test_keyterms_stay_within_the_limits():
    assert len(elevenlabs.keyterms([f"w{i}" for i in range(150)])) == 100
    long = elevenlabs.keyterms(["x" * 400, "y" * 400, "z" * 400, "kurz", "  "])
    assert long == ["x" * 400, "y" * 400, "kurz"]  # 1000 characters in total, the rest is left out


def test_the_planner_keeps_every_sample():
    samples = np.concatenate([tone(25), silence(1), tone(9.03)])
    pieces = elevenlabs.CommitPlanner().split(samples)
    assert np.array_equal(np.concatenate([p for p, _ in pieces]), samples)
    assert sum(commit for _, commit in pieces) == 1
    assert max(p.size for p, _ in pieces) <= SAMPLE_RATE


def test_an_empty_final_text_after_partials_is_an_error_not_silence(monkeypatch):
    fake = FakeElevenLabs()
    fake.partials, fake.segments = ["Hallo Welt"], [""]
    with pytest.raises(elevenlabs.ElevenLabsError) as caught:
        run(monkeypatch, fake, lambda: dictate(tone(3)))
    assert caught.value.kind == "empty"


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("message", ["invalid_request", "invalid_keyterm"])
def test_refused_terms_cost_the_terms_not_the_dictation(monkeypatch, message, late):
    fake = FakeElevenLabs()
    fake.terms_error, fake.terms_error_late = message, late

    text = run(monkeypatch, fake, lambda: dictate(tone(3), vocabulary=["Murmel"]))

    assert text == "Hallo Welt, das ist ein Test."
    assert ["keyterms" in q for q in fake.queries] == [True, False]
    assert fake.manual_commits == [3.0]  # nothing of the audio is missing in the second connection


def test_a_refused_request_without_terms_is_not_repeated(monkeypatch):
    fake = FakeElevenLabs()
    fake.error_at_start = "invalid_request"
    with pytest.raises(elevenlabs.ElevenLabsError):
        run(monkeypatch, fake, lambda: dictate(tone(1)))
    assert fake.connections == 1
