"""Stands in for `murmel-engine --stt-worker` in tests: the real worker loop with a fake model instead of Whisper."""
import os
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from engine.sttproc import SttResult, serve  # noqa: E402


class Transcriber:
    def __init__(self, model_name: str, device: str) -> None:
        if model_name == "kaputt":
            raise RuntimeError("Modell fehlt")
        self.model_name = model_name
        self.device = "cpu" if device == "cpu" else "cuda"

    def transcribe(self, audio, language, beam_size, vocabulary, strict=False, context="", draft=False):
        if audio.size == 13:
            os._exit(3)  # simulate a crash in the GPU driver
        return SttResult(f"{audio.size}|{language}|{','.join(vocabulary)}|{context}{'|draft' if draft else ''}", language or "de", 1)


fake = types.ModuleType("engine.stt")
fake.Transcriber = Transcriber
sys.modules["engine.stt"] = fake

if __name__ == "__main__":
    serve(int(sys.argv[2]), sys.argv[3], sys.argv[4])
