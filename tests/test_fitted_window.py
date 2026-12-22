"""Drafts compute a window that fits short audio, everything else and every doubtful draft the full 30 s."""
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from engine import stt

FULL = 3000


def features(seconds: float) -> np.ndarray:
    """Like faster-whisper hands them over: real frames, then zeros up to 30 s."""
    padded = np.zeros((128, FULL), dtype=np.float32)
    padded[:, : int(seconds * stt.FRAMES_PER_S)] = 0.5
    return padded


@pytest.mark.parametrize("seconds", [0, 1, 5, 9.99, 14.5])
def test_the_window_always_leaves_room_after_the_speech(seconds):
    window = stt.fitted_window(features(seconds))
    assert window % 2 == 0
    assert window >= stt.WINDOW_MIN_FRAMES
    assert window >= seconds * stt.FRAMES_PER_S + stt.WINDOW_MARGIN_FRAMES
    assert window < FULL


def test_long_audio_gets_the_full_window():
    assert stt.fitted_window(features(stt.WINDOW_MAX_FRAMES / stt.FRAMES_PER_S)) == FULL
    assert stt.fitted_window(features(30)) == FULL


@dataclass(frozen=True)
class Options:
    temperatures: tuple = (0.0, 0.2, 0.4)
    max_new_tokens: int | None = None


@pytest.fixture
def whisper(monkeypatch):
    """FittedWhisper without a model: records the encoded windows and answers with the prepared results."""
    model = object.__new__(stt.FittedWhisper)
    model.fit = True
    model.max_length = 448
    model.windows, model.options, model.answers = [], [], []

    def encode(_self, feats):
        model.windows.append(feats.shape[-1])
        return feats.shape[-1]

    def generate(_self, _encoded, _prompt, _tokenizer, options):
        model.options.append(options)
        return model.answers.pop(0)

    monkeypatch.setattr(stt.WhisperModel, "encode", encode)
    monkeypatch.setattr(stt.WhisperModel, "generate_with_fallback", generate)
    return model


def answer(tokens=10, logprob=-0.2, compression=1.2, no_speech=0.01):
    return SimpleNamespace(sequences_ids=[[1] * tokens], no_speech_prob=no_speech), logprob, 0.0, compression


GOOD = answer()


def run(model, seconds=5.0):
    return model.generate_with_fallback(model.encode(features(seconds)), [1, 2, 3], None, Options())


def test_a_clear_result_needs_only_the_short_window(whisper):
    whisper.answers = [GOOD]
    assert run(whisper) is GOOD
    assert whisper.windows == [stt.WINDOW_MIN_FRAMES]


@pytest.mark.parametrize("doubtful", [
    answer(logprob=-1.5), answer(compression=3.0), answer(no_speech=0.9), answer(tokens=448),
], ids=["unsure", "repetition", "no speech", "endless"])
def test_a_doubtful_result_is_computed_again_with_the_full_window(whisper, doubtful):
    final = answer(logprob=-0.5)
    whisper.answers = [doubtful, final]

    assert run(whisper) is final
    assert whisper.windows == [stt.WINDOW_MIN_FRAMES, FULL]
    assert whisper.options[0].temperatures == [0.0]  # one quick try, limited in length
    assert whisper.options[0].max_new_tokens < 448
    assert whisper.options[1] == Options()  # the second pass is the library's own behaviour


def test_without_a_draft_the_library_works_as_before(whisper):
    whisper.fit = False
    whisper.answers = [GOOD]
    run(whisper)
    assert whisper.windows == [FULL]
    assert whisper.options == [Options()]


@pytest.mark.parametrize("language, draft, fit", [
    ("de", True, True), ("de", False, False), ("auto", True, False), (None, True, False),
])
def test_only_drafts_in_a_known_language_use_the_short_window(language, draft, fit):
    seen = []

    def transcribe(_audio, **_options):
        seen.append(transcriber._model.fit)
        return [], SimpleNamespace(language="de")

    transcriber = object.__new__(stt.Transcriber)
    transcriber._lock = threading.Lock()
    transcriber._model = SimpleNamespace(fit=None, transcribe=transcribe)
    transcriber.transcribe(np.zeros(16000, dtype=np.float32), language, 1, [], draft=draft)
    assert seen == [fit]


def test_the_engine_turns_off_the_unused_math_threads_before_numpy_loads():
    code = (
        "import sys, os; os.environ.pop('OPENBLAS_NUM_THREADS', None); import engine.__main__;"
        "print(os.environ['OPENBLAS_NUM_THREADS'], 'numpy' in sys.modules)"
    )
    root = Path(__file__).resolve().parent.parent
    out = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["1", "False"]
