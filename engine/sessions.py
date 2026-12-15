"""Cuts a long recording into segments at pauses, so each piece transcribes cleanly."""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .audio import SAMPLE_RATE, SILENCE_RMS, is_silent

SEGMENT_MIN_S = 5.0  # no cut before this, so segments are not too short
SEGMENT_MAX_S = 30.0  # hard cut if there is no pause
PAUSE_MIN_S = 0.6  # a silence this long is a natural break
BLOCK_S = 0.1  # resolution for finding pauses
SOFT_CUT_WINDOW_S = 5.0  # without a pause, cut at the quietest moment of the last seconds before the maximum


@dataclass(frozen=True)
class Segment:
    start_s: float
    end_s: float
    samples: np.ndarray


class Segmenter:
    def __init__(
        self, sample_rate: int = SAMPLE_RATE, min_s: float = SEGMENT_MIN_S, max_s: float = SEGMENT_MAX_S,
        pause_s: float = PAUSE_MIN_S,
    ) -> None:
        self._rate = sample_rate
        self._min_s, self._max_s, self._pause_s = min_s, max_s, pause_s
        self._buffer = np.zeros(0, dtype=np.float32)
        self._offset = 0  # samples already handed out, so timestamps stay absolute

    def feed(self, samples: np.ndarray) -> list[Segment]:
        self._buffer = np.concatenate([self._buffer, samples.astype(np.float32, copy=False)])
        out: list[Segment] = []
        while (cut := self._cut_index()) is not None:
            out.append(self._take(cut))
        return out

    @property
    def position_s(self) -> float:
        """Time of the newest sample fed in, on the session timeline."""
        return (self._offset + self._buffer.size) / self._rate

    def pending(self, max_samples: int) -> tuple[float, np.ndarray]:
        """The not yet cut tail of the audio, so a live preview only ever transcribes the newest part."""
        tail = self._buffer[-max_samples:]
        return (self._offset + self._buffer.size - tail.size) / self._rate, tail

    def flush(self) -> Segment | None:
        if is_silent(self._buffer):
            self._buffer = np.zeros(0, dtype=np.float32)
            return None
        return self._take(self._buffer.size) if self._buffer.size else None

    def _take(self, cut: int) -> Segment:
        piece, self._buffer = self._buffer[:cut], self._buffer[cut:]
        start = self._offset
        self._offset += cut
        return Segment(start / self._rate, self._offset / self._rate, piece)

    def _cut_index(self) -> int | None:
        block = int(BLOCK_S * self._rate)
        min_len, max_len = int(self._min_s * self._rate), int(self._max_s * self._rate)
        if self._buffer.size < min_len:
            return None
        pause_blocks = math.ceil(round(self._pause_s / BLOCK_S, 6))
        silent = self._silent_blocks(block)
        run = 0
        for index in range(min_len // block, silent.size):
            run = run + 1 if silent[index] else 0
            if run == pause_blocks:
                return (index - run // 2 + 1) * block  # cut in the middle of the pause
        if self._buffer.size >= max_len:
            return self._soft_cut(silent_rms=self._block_rms(block), block=block, max_len=max_len)
        return None

    def _soft_cut(self, silent_rms: np.ndarray, block: int, max_len: int) -> int:
        """No pause long enough: cut where it is quietest shortly before the limit, so no word is split."""
        last = max_len // block
        first = max(int(self._min_s * self._rate) // block, last - int(SOFT_CUT_WINDOW_S / BLOCK_S))
        window = silent_rms[first:last]
        if not window.size:
            return max_len
        return (first + int(np.argmin(window))) * block + block // 2

    def _block_rms(self, block: int) -> np.ndarray:
        count = self._buffer.size // block
        frames = self._buffer[: count * block].reshape(count, block)
        return np.sqrt(np.mean(frames**2, axis=1))

    def _silent_blocks(self, block: int) -> np.ndarray:
        return self._block_rms(block) < SILENCE_RMS
