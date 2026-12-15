"""faster-whisper wrapper that keeps the model warm on the GPU (CPU fallback). Runs inside the model process (sttproc)."""
from __future__ import annotations

import logging
import os
import site
import sys
import threading
import time
from pathlib import Path

import numpy as np

from .sttproc import MAX_CONTEXT_CHARS, SttResult

log = logging.getLogger(__name__)

CPU_FALLBACK_MODEL = "small"
# Measured on a GTX 1660 Super: int8_float32 ~1.0 s vs float16 ~7.5 s for 10 s of speech.
# GTX 16xx cards have crippled FP16 paths, so int8 weights + fp32 compute wins.
CUDA_COMPUTE_TYPE = "int8_float32"
MAX_PROMPT_WORDS = 60
# Whisper's own quality signals; the same thresholds the reference implementation uses to reject output.
NO_SPEECH_PROB = 0.6
LOW_LOGPROB = -1.0
MAX_COMPRESSION = 2.4  # highly compressible text is a repetition loop


def _cuda_roots() -> list[str]:
    """Where the nvidia-* DLLs live: site-packages in dev, the bundle folder in the PyInstaller build."""
    bundle_dir = getattr(sys, "_MEIPASS", None)
    return ([bundle_dir] if bundle_dir else []) + site.getsitepackages()


def _register_cuda_dlls() -> None:
    """pip's nvidia-* wheels ship DLLs that Windows will not find on its own."""
    for root in _cuda_roots():
        for sub in ("cublas", "cudnn", "cuda_nvrtc"):
            bin_dir = Path(root) / "nvidia" / sub / "bin"
            if bin_dir.is_dir():
                os.add_dll_directory(str(bin_dir))
                os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"


_register_cuda_dlls()

from faster_whisper import WhisperModel  # noqa: E402  (needs the DLL paths above)


class Transcriber:
    def __init__(self, model_name: str, device: str = "auto") -> None:
        self.model_name = model_name
        self.device = "cpu"
        self._lock = threading.Lock()
        self._model = self._load(model_name, device)

    def _load(self, model_name: str, device: str) -> WhisperModel:
        if device in ("auto", "cuda"):
            try:
                model = WhisperModel(model_name, device="cuda", compute_type=CUDA_COMPUTE_TYPE)
                self.device = "cuda"
                self._warmup(model)
                return model
            except Exception:  # noqa: BLE001 - any CUDA/cuDNN failure means fall back
                log.exception("CUDA nicht nutzbar, falle auf CPU zurück")
                if device == "cuda":
                    raise
        self.model_name = model_name if device == "cpu" else CPU_FALLBACK_MODEL
        model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
        self._warmup(model)
        return model

    @staticmethod
    def _warmup(model: WhisperModel) -> None:
        segments, _ = model.transcribe(np.zeros(16000, dtype=np.float32), beam_size=1, language="de")
        list(segments)

    def transcribe(
        self, audio: np.ndarray, language: str | None, beam_size: int, vocabulary: list[str], strict: bool = False,
        context: str = "",
    ) -> SttResult:
        """strict: drop pieces Whisper itself marks as no speech or as a loop (long recordings with music/silence).
        context: the text spoken just before this audio, so a dictation cut at a pause reads as one text."""
        with self._lock:  # live previews and the final text may run at the same time, the model is not thread-safe
            return self._transcribe(audio, language, beam_size, vocabulary, strict, context)

    def _transcribe(
        self, audio: np.ndarray, language: str | None, beam_size: int, vocabulary: list[str], strict: bool = False,
        context: str = "",
    ) -> SttResult:
        started = time.perf_counter()
        prompt = build_prompt(vocabulary, context)
        segments, info = self._model.transcribe(
            audio,
            language=None if language in (None, "", "auto") else language,
            beam_size=max(1, int(beam_size)),
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
            without_timestamps=True,
            # hotwords biased too hard in tests ("das Team" -> "das Tim"); the prompt alone is enough
            initial_prompt=prompt,
        )
        text = " ".join(s.text.strip() for s in segments if not (strict and is_unreliable(s))).strip()
        return SttResult(text, info.language, int((time.perf_counter() - started) * 1000))


def build_prompt(vocabulary: list[str], context: str = "") -> str | None:
    """Whisper's initial prompt: the user's words first, then the end of what was said before this audio."""
    words = ", ".join(vocabulary[:MAX_PROMPT_WORDS])
    tail = context.strip()[-MAX_CONTEXT_CHARS:]
    if tail and len(context.strip()) > MAX_CONTEXT_CHARS:
        tail = tail.split(" ", 1)[-1]  # no cut-off word at the start
    prompt = f"{words}. {tail}" if words and tail else words or tail
    return prompt or None


def is_unreliable(segment) -> bool:
    """True for a Whisper segment that is most likely not speech or a hallucinated loop."""
    no_speech = getattr(segment, "no_speech_prob", 0.0) > NO_SPEECH_PROB
    low_conf = getattr(segment, "avg_logprob", 0.0) < LOW_LOGPROB
    return (no_speech and low_conf) or getattr(segment, "compression_ratio", 0.0) > MAX_COMPRESSION
