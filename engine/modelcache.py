"""Keeps an int8 copy of the speech model on disk, so loading it does not convert it again every time.

The published models store float16 weights. CTranslate2 turns them into int8 on every load, which took about half of the
loading time and 1 GB of memory. This module does the same conversion once, with CTranslate2's own formula
(ctranslate2/specs/model_spec.py), so the copy holds exactly the weights the library would compute itself.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import numpy as np

from . import config

log = logging.getLogger(__name__)

MODEL_FILE = "model.bin"
BINARY_VERSION = 6  # the layout read and written here; another version is left to the library
TYPE_NAMES = ("float32", "int8", "int16", "int32", "float16", "bfloat16")  # CTranslate2's type ids, in order
FLOAT_TYPES = ("float32", "float16")
INT8_MAX = np.float32(127.0)


@dataclass(frozen=True)
class _Variable:
    name: str
    shape: tuple[int, ...]
    type_name: str
    offset: int
    size: int

    @property
    def to_int8(self) -> bool:
        """Matrices of linear and embedding layers. CTranslate2 keeps Whisper's (3-dimensional) convolutions as floats."""
        return len(self.shape) == 2 and self.name.endswith("weight") and self.type_name in FLOAT_TYPES


def prepared_model(name: str) -> Path | None:
    """Folder of the int8 copy, created on first use. None when there is none: then the original model is used."""
    if Path(name).is_dir():  # the user's own model folder: it may change, and nothing here would notice
        return None
    target = _target(name)
    if (target / MODEL_FILE).is_file():
        return target
    try:
        return _prepare(_downloaded(name), target)
    except Exception:  # noqa: BLE001 - the copy only saves time, the original model still works
        log.exception("Schnell ladende Modell-Kopie konnte nicht angelegt werden")
        return None


def discard(name: str) -> None:
    """Remove a copy that does not work; the next start creates it again."""
    try:
        shutil.rmtree(_target(name))
    except OSError:  # a file is in use; _prepare removes what is left
        log.exception("Beschädigte Modell-Kopie konnte nicht ganz gelöscht werden")


def _target(name: str) -> Path:
    return config.DATA_DIR / "models" / f"{re.sub(r'[^A-Za-z0-9._-]', '-', name)}-int8"


def _downloaded(name: str) -> Path:
    """The original model; asks the network only when it is not complete on this computer yet."""
    from faster_whisper.utils import download_model

    try:
        folder = Path(download_model(name, local_files_only=True))
        if (folder / MODEL_FILE).is_file():
            return folder
    except Exception:  # noqa: BLE001 - not downloaded yet
        log.debug("Modell noch nicht vorhanden: %s", name)
    return Path(download_model(name))


def _prepare(source: Path, target: Path) -> Path | None:
    started = time.monotonic()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():  # rest of a discarded copy; it would block the rename, so fail before the slow conversion
        shutil.rmtree(target)
    size = (source / MODEL_FILE).stat().st_size
    if shutil.disk_usage(target.parent).free < size:  # the copy needs about half of this
        log.warning("Zu wenig Speicherplatz für die schnell ladende Modell-Kopie")
        return None
    partial = target.with_name(f"{target.name}.partial")
    shutil.rmtree(partial, ignore_errors=True)  # left over from an interrupted run
    partial.mkdir()
    try:
        if not quantize(source / MODEL_FILE, partial / MODEL_FILE):
            return None
        for file in source.iterdir():
            if file.is_file() and file.name != MODEL_FILE:
                shutil.copyfile(file, partial / file.name)
        partial.rename(target)  # only a complete copy ever gets the final name
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    log.info("Schnell ladende Modell-Kopie angelegt: %s in %.1f s", target.name, time.monotonic() - started)
    return target


def quantize(source: Path, target: Path) -> bool:
    """Write source with int8 weights to target. False when it has no float weights or an unknown layout."""
    with open(source, "rb") as src:
        version = _unpack(src, "<I")
        if version != BINARY_VERSION:
            log.info("Unbekannte Modell-Version %d, keine Kopie", version)
            return False
        spec, revision = _read_string(src), _unpack(src, "<I")
        variables = [_read_variable(src) for _ in range(_unpack(src, "<I"))]
        aliases = src.read()  # stays as it is: the names do not change
        converted = sum(v.to_int8 for v in variables)
        if not converted:
            return False
        with open(target, "wb") as out:
            out.write(struct.pack("<I", version))
            _write_string(out, spec)
            out.write(struct.pack("<II", revision, len(variables) + converted))
            for variable in variables:
                src.seek(variable.offset)
                if not variable.to_int8:
                    _write_variable(out, variable.name, variable.shape, variable.type_name, src.read(variable.size))
                    continue
                weights, scale = _int8(np.frombuffer(src.read(variable.size), variable.type_name).reshape(variable.shape))
                _write_variable(out, variable.name, weights.shape, "int8", weights.tobytes())
                _write_variable(out, f"{variable.name}_scale", scale.shape, "float32", scale.tobytes())
            out.write(aliases)
            out.flush()
            os.fsync(out.fileno())  # the final name must never point to a file that a power cut left incomplete
    return True


def _int8(weights: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """One scale per row, so the largest value of each row becomes 127."""
    values = weights.astype(np.float32)
    largest = np.abs(values).max(axis=1)
    scale = INT8_MAX / np.where(largest == 0, INT8_MAX, largest)
    return np.rint(values * scale[:, None]).astype(np.int8), scale.astype(np.float32)


# --- CTranslate2's binary layout ---------------------------------------------------------
def _unpack(file: BinaryIO, fmt: str) -> int:
    return struct.unpack(fmt, file.read(struct.calcsize(fmt)))[0]


def _read_string(file: BinaryIO) -> str:
    return file.read(_unpack(file, "<H"))[:-1].decode("utf-8")  # the stored length counts the closing zero byte


def _write_string(file: BinaryIO, text: str) -> None:
    data = text.encode("utf-8")
    file.write(struct.pack("<H", len(data) + 1) + data + b"\0")


def _read_variable(file: BinaryIO) -> _Variable:
    name = _read_string(file)
    shape = tuple(_unpack(file, "<I") for _ in range(_unpack(file, "<B")))
    type_name = TYPE_NAMES[_unpack(file, "<B")]
    size = _unpack(file, "<I")
    offset = file.tell()
    file.seek(size, 1)
    return _Variable(name, shape, type_name, offset, size)


def _write_variable(file: BinaryIO, name: str, shape: tuple[int, ...], type_name: str, data: bytes) -> None:
    _write_string(file, name)
    file.write(struct.pack(f"<B{len(shape)}I", len(shape), *shape))
    file.write(struct.pack("<BI", TYPE_NAMES.index(type_name), len(data)))
    file.write(data)
