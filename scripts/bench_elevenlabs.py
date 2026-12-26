"""Compare a local model with ElevenLabs on recordings with reference texts: wait after the end of the file and word errors.

    .venv\\Scripts\\python.exe scripts\\bench_elevenlabs.py <folder> <references.tsv> large-v3-turbo --key-file <file>

The TSV has no header, two columns (file name, reference text) and UTF-8; the WAV files (16 kHz mono PCM16) lie in the
folder. Both sides run through the code of the app. ElevenLabs gets the audio in real time, several clips at once; that
costs credits for the length of all clips. The wait counts from the end of the file, silence at its end included.
Wait and word errors cover the clips that both sides recognized; filler words are removed as in the app, for everyone. The local model runs afterwards, alone, so the two do not slow each other.
The local wait is calculated from measured model times: a piece starts when the app would cut it, and a long dictation
only waits for the last one. Live text while speaking is left out; it can add up to one draft pass to the local wait.
The API key is read from the file and nowhere else. Numbers are not normalized ("drei" and "3" count as different).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
import unicodedata
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from engine import audio, elevenlabs, secretstore, server, textproc  # noqa: E402
from engine.sttproc import SttService  # noqa: E402

RESULT_TIMEOUT_S = 30.0  # longer than in the app: a slow answer is a measurement here, not a reason to fall back


def normalize(text: str) -> list[str]:
    """No filler words, lower case, no punctuation, hyphens split words, ß as ss: the same for every side."""
    folded = unicodedata.normalize("NFKC", textproc.remove_fillers(text)).casefold()
    return "".join(c if c.isalnum() else "" if c in "'’" else " " for c in folded).split()


def word_errors(reference: list[str], spoken: list[str]) -> int:
    """Levenshtein distance in words."""
    row = list(range(len(spoken) + 1))
    for i, expected in enumerate(reference, 1):
        previous, row[0] = row[0], i
        for j, word in enumerate(spoken, 1):
            previous, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, previous + (expected != word))
    return row[-1]


def percentile(values: list[float], share: float) -> float:
    return float(np.percentile(values, share * 100)) if values else 0.0


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (audio.SAMPLE_RATE, 1, 2):
            raise ValueError(f"{path.name}: nur 16 kHz mono PCM16")
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype(np.float32) / 32768


def read_clips(folder: Path, references: Path) -> list[dict]:
    rows = [line.split("\t", 1) for line in references.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
    return [{"file": name.strip(), "reference": text.strip(), "samples": read_wav(folder / name.strip())}
            for name, text in rows]


async def cloud_clip(clip: dict, key: str, args: argparse.Namespace, slots: asyncio.Semaphore) -> dict:
    async with slots:
        samples, tick = clip["samples"], int(server.CLOUD_TICK_S * audio.SAMPLE_RATE)
        live = elevenlabs.LiveTranscription(key, args.language, args.term)
        started = time.perf_counter()
        for end in range(tick, samples.size + tick, tick):  # paced by the clock, so small delays do not add up
            due = started + min(end, samples.size) / audio.SAMPLE_RATE
            await asyncio.sleep(max(0.0, due - time.perf_counter()))
            live.feed(samples[end - tick:end])
        live.finish()
        spoken = time.perf_counter()
        try:
            text = await live.result(RESULT_TIMEOUT_S)
        except elevenlabs.ElevenLabsError as exc:
            return {"error": exc.kind}
        return {"text": text, "wait_s": time.perf_counter() - spoken}


async def run_cloud(clips: list[dict], key: str, args: argparse.Namespace) -> list[dict]:
    slots = asyncio.Semaphore(args.parallel)
    return await asyncio.gather(*(cloud_clip(c, key, args, slots) for c in clips))


def local_clip(clip: dict, service: SttService, args: argparse.Namespace) -> dict:
    """The clip as a dictation of the app: same cutting, same context, final quality."""
    engine = SimpleNamespace(
        transcriber=service, settings={"language": args.language},
        _require_store=lambda: SimpleNamespace(vocabulary=lambda: args.term),
    )
    d = server._new_dictation(False, service.model_name, service.device)
    samples, tick = clip["samples"], int(server.DICTATION_TICK_S * audio.SAMPLE_RATE)
    free_at = 0.0  # when the model has finished the pieces so far, on the clock of the recording
    for end in range(tick, samples.size + tick, tick):
        d.feed(samples[end - tick:end])
        if end >= samples.size and (last := d.segmenter.flush()):
            d.pending.append(last)
        while d.pending:
            started = time.perf_counter()
            text = server.Engine._transcribe_piece(engine, d, d.pending.pop(0).samples, args.beam)
            free_at = max(free_at, min(end, samples.size) / audio.SAMPLE_RATE) + time.perf_counter() - started
            if text:
                d.texts.append(text)
    return {"text": d.text, "wait_s": max(0.0, free_at - samples.size / audio.SAMPLE_RATE)}


def run_local(clips: list[dict], args: argparse.Namespace) -> tuple[list[dict], str]:
    service = SttService(args.model, args.device)
    service.load()
    results = []
    try:
        for clip in clips:
            try:
                results.append(local_clip(clip, service, args))
            except Exception as exc:  # noqa: BLE001 - one bad clip must not end the comparison
                results.append({"error": str(exc)})
        return results, f"{service.model_name} ({service.device})"
    finally:
        service.unload()


def summary(name: str, clips: list[dict], results: list[dict], shared: list[int]) -> dict:
    """Wait and word errors only over the clips that every side recognized, so all sides are judged on the same ones."""
    waits = [results[i]["wait_s"] for i in shared]
    words = sum(len(normalize(clips[i]["reference"])) for i in shared)
    errors = sum(word_errors(normalize(clips[i]["reference"]), normalize(results[i]["text"])) for i in shared)
    return {
        "name": name, "clips": len(shared), "failed": sum("error" in r for r in results),
        "wait_median_s": round(statistics.median(waits), 3) if waits else None,
        "wait_p90_s": round(percentile(waits, 0.9), 3) if waits else None,
        "wer_words": words, "wer_errors": errors,
        "wer_percent": round(100 * errors / words, 2) if words else None,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("folder", type=Path, help="Ordner mit den WAV-Dateien")
    parser.add_argument("references", type=Path, help="TSV: Dateiname<TAB>Referenztext, ohne Kopfzeile")
    parser.add_argument("model", help="lokales Modell, z. B. large-v3-turbo oder parakeet-tdt-0.6b-v3")
    parser.add_argument("--key-file", type=Path, required=True, help="Datei, die nur den API-Schlüssel enthält")
    parser.add_argument("--device", default="auto", choices=("auto", "cuda", "cpu"))
    parser.add_argument("--language", default="de")
    parser.add_argument("--beam", type=int, default=1, help="Genauigkeit des lokalen Modells (Standard der App: 1)")
    parser.add_argument("--parallel", type=int, default=8, help="Clips, die gleichzeitig an ElevenLabs gestreamt werden")
    parser.add_argument("--term", action="append", default=[], help="Wörterbuch-Begriff für beide Seiten (Aufpreis)")
    parser.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "bench_elevenlabs.json",
                        help="Rohtexte und Werte als JSON (Standard: Temp-Ordner)")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    key = secretstore.clean_key(args.key_file.read_text(encoding="utf-8-sig"))
    clips = read_clips(args.folder, args.references)
    seconds = sum(c["samples"].size for c in clips) / audio.SAMPLE_RATE
    print(f"{len(clips)} Clips, {seconds / 60:.1f} min Ton")
    cloud = asyncio.run(run_cloud(clips, key, args))
    local, local_name = run_local(clips, args)
    shared = [i for i in range(len(clips)) if "error" not in cloud[i] and "error" not in local[i]]
    rows = [summary(elevenlabs.MODEL_ID, clips, cloud, shared), summary(local_name, clips, local, shared)]
    args.out.write_text(json.dumps({
        "summary": rows, "audio_s": round(seconds, 1),
        "clips": [{"file": c["file"], "seconds": round(c["samples"].size / audio.SAMPLE_RATE, 2),
                   "reference": c["reference"], "elevenlabs": e, "local": o}
                  for c, e, o in zip(clips, cloud, local)],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    for row in rows:
        print(f"{row['name']}: Warten Median {row['wait_median_s']} s, p90 {row['wait_p90_s']} s · "
              f"Wortfehler {row['wer_percent']} % ({row['wer_errors']} von {row['wer_words']}) · "
              f"{row['failed']} fehlgeschlagen")
    print(f"Rohtexte: {args.out}")


if __name__ == "__main__":
    main()
