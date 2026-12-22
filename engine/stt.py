"""faster-whisper wrapper that keeps the model warm on the GPU (CPU fallback). Runs inside the model process (sttproc)."""
from __future__ import annotations

import logging
import os
import site
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

from . import modelcache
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
# Whisper always computes a 30 s window, however short the audio is. A window that fits the audio takes about half the
# time, but costs accuracy: against reference texts (3188 words) 5.1 % wrong words instead of 4.6 %, and tighter values
# are clearly worse. So only drafts use it, the live text that the final pass replaces.
FRAMES_PER_S = 100
WINDOW_MIN_FRAMES = 15 * FRAMES_PER_S
WINDOW_MARGIN_FRAMES = 5 * FRAMES_PER_S  # silence after the last word
WINDOW_MAX_FRAMES = 25 * FRAMES_PER_S  # longer audio saves too little, it gets the full window
MAX_TOKENS_PER_S = 12  # about twice as fast as anyone speaks; more is a loop
MAX_TOKENS_BASE = 24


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

import ctranslate2  # noqa: E402  (needs the DLL paths above)
from faster_whisper import WhisperModel  # noqa: E402


def fitted_window(features: np.ndarray) -> int:
    """How many frames of the padded features to compute; all of them for long audio.
    The padding consists of zeros, real frames never do."""
    total = features.shape[-1]
    used = np.flatnonzero(np.any(features != 0, axis=-2))
    speech = int(used[-1]) + 1 if used.size else 0
    window = max(WINDOW_MIN_FRAMES, speech + WINDOW_MARGIN_FRAMES)
    window += window % 2  # the encoder halves the frames
    return window if window <= min(WINDOW_MAX_FRAMES, total) else total


class FittedWhisper(WhisperModel):
    """Whisper that can compute a window fitting short audio. A doubtful result (a loop, no speech, low confidence) is
    computed again with the full window, exactly as the library does it."""

    fit = False
    _full: np.ndarray | None = None  # features of the current window while only a part of them is encoded
    _window = 0

    def encode(self, features: np.ndarray) -> ctranslate2.StorageView:
        window = fitted_window(features) if self.fit else features.shape[-1]
        self._full = features if window < features.shape[-1] else None
        self._window = window
        return super().encode(features[..., :window])

    def generate_with_fallback(self, encoder_output, prompt, tokenizer, options):
        if self._full is None:
            return super().generate_with_fallback(encoder_output, prompt, tokenizer, options)
        limit = min(MAX_TOKENS_BASE + MAX_TOKENS_PER_S * self._window // FRAMES_PER_S, self.max_length - len(prompt))
        quick = super().generate_with_fallback(
            encoder_output, prompt, tokenizer, replace(options, temperatures=[0.0], max_new_tokens=limit),
        )
        result, avg_logprob, _temperature, compression = quick
        looped = len(result.sequences_ids[0]) >= limit or compression > MAX_COMPRESSION
        if not looped and avg_logprob >= LOW_LOGPROB and result.no_speech_prob <= NO_SPEECH_PROB:
            return quick
        features, self._full = self._full, None
        return super().generate_with_fallback(super().encode(features), prompt, tokenizer, options)


class Transcriber:
    def __init__(self, model_name: str, device: str = "auto") -> None:
        self.model_name = model_name
        self.device = "cpu"
        self._lock = threading.Lock()
        self._model = self._load(model_name, device)

    def _load(self, model_name: str, device: str) -> FittedWhisper:
        if device in ("auto", "cuda"):
            try:
                if not ctranslate2.get_cuda_device_count():  # before a large download that could not be used
                    raise RuntimeError("Keine nutzbare NVIDIA-Grafikkarte gefunden")
                model = self._open(model_name, "cuda", CUDA_COMPUTE_TYPE)
                self.device = "cuda"
                return model
            except Exception:  # noqa: BLE001 - any CUDA/cuDNN failure means fall back
                log.exception("CUDA nicht nutzbar, falle auf CPU zurück")
                if device == "cuda":
                    raise
        self.model_name = model_name if device == "cpu" else CPU_FALLBACK_MODEL
        return self._open(self.model_name, "cpu", "int8")

    @classmethod
    def _open(cls, model_name: str, device: str, compute_type: str) -> FittedWhisper:
        """Load the int8 copy, or the original when there is no copy or it is damaged."""
        copy = modelcache.prepared_model(model_name)
        if copy is None:
            return cls._ready(model_name, device, compute_type)
        try:
            return cls._ready(str(copy), device, compute_type)
        except Exception:  # noqa: BLE001 - only a damaged copy if the original works
            log.exception("Modell-Kopie funktioniert nicht, versuche das Original")
        model = cls._ready(model_name, device, compute_type)
        modelcache.discard(model_name)
        return model

    @staticmethod
    def _ready(model: str, device: str, compute_type: str) -> FittedWhisper:
        """Load a model and run it once: some faults (cuDNN, a missing file) only show when it computes."""
        whisper = FittedWhisper(model, device=device, compute_type=compute_type)
        segments, _ = whisper.transcribe(np.zeros(16000, dtype=np.float32), beam_size=1, language="de")
        list(segments)
        return whisper

    def transcribe(
        self, audio: np.ndarray, language: str | None, beam_size: int, vocabulary: list[str], strict: bool = False,
        context: str = "", draft: bool = False,
    ) -> SttResult:
        """strict: drop pieces Whisper itself marks as no speech or as a loop (long recordings with music/silence).
        context: the text spoken just before this audio, so a dictation cut at a pause reads as one text.
        draft: live text that is replaced soon; about twice as fast and slightly less accurate."""
        with self._lock:  # live previews and the final text may run at the same time, the model is not thread-safe
            return self._transcribe(audio, language, beam_size, vocabulary, strict, context, draft)

    def _transcribe(
        self, audio: np.ndarray, language: str | None, beam_size: int, vocabulary: list[str], strict: bool = False,
        context: str = "", draft: bool = False,
    ) -> SttResult:
        started = time.perf_counter()
        prompt = build_prompt(vocabulary, context)
        self._model.fit = draft and language not in (None, "", "auto")  # recognizing the language needs all 30 s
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
