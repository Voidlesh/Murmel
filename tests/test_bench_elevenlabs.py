"""The comparison script: both sides are judged on the same clips and by the same rules."""
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def bench():
    spec = importlib.util.spec_from_file_location("bench_elevenlabs", ROOT / "scripts/bench_elevenlabs.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wait_and_word_errors_cover_the_same_clips(bench):
    clips = [{"reference": "eins zwei"}, {"reference": "drei vier"}]
    results = [{"text": "eins zwei", "wait_s": 0.2}, {"text": "drei", "wait_s": 9.0}]
    row = bench.summary("lokal", clips, results, [0])  # the other side failed on the second clip
    assert (row["clips"], row["wait_median_s"], row["wait_p90_s"], row["wer_percent"]) == (1, 0.2, 0.2, 0.0)


def test_filler_words_count_for_nobody(bench):
    assert bench.normalize("Ähm, das ist, äh, gut.") == bench.normalize("Das ist gut.")


def test_results_do_not_land_in_the_repository(bench, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["bench", "ordner", "r.tsv", "base", "--key-file", "k"])
    assert bench.parse_args().out.parent == Path(tempfile.gettempdir())
    ignored = subprocess.run(["git", "check-ignore", "bench_elevenlabs.json"], cwd=ROOT, capture_output=True)
    assert ignored.returncode == 0
