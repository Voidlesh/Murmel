"""The ElevenLabs API key of one account, encrypted with Windows DPAPI: only this Windows user on this PC can read it.

Murmel brings no key of its own and takes none from the environment. Every user enters their own."""
from __future__ import annotations

import ctypes
import logging
import re
from pathlib import Path

log = logging.getLogger(__name__)

KEY_FILE = "elevenlabs.key"
KEY_RE = re.compile(r"[!-~]{16,200}")  # visible ASCII: it goes into a request header
CRYPTPROTECT_UI_FORBIDDEN = 0x1


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(function: str, data: bytes) -> bytes:
    """CryptProtectData or CryptUnprotectData; both take the same arguments."""
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buffer = ctypes.create_string_buffer(data, len(data))
    source, target = _Blob(len(data), ctypes.addressof(buffer)), _Blob()
    done = getattr(crypt32, function)(
        ctypes.byref(source), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(target),
    )
    if not done:
        raise OSError(f"{function} fehlgeschlagen ({ctypes.get_last_error()})")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        kernel32.LocalFree(target.data)


def clean_key(raw: str) -> str:
    key = str(raw).strip()
    if not KEY_RE.fullmatch(key):
        raise ValueError("Das sieht nicht wie ein API-Schlüssel aus. Kopiere ihn vollständig und ohne Leerzeichen.")
    return key


def save_key(account_dir: Path, key: str) -> None:
    path = account_dir / KEY_FILE
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(_dpapi("CryptProtectData", key.encode()))
    tmp.replace(path)


def load_key(account_dir: Path | None) -> str | None:
    """None without a key, or when it cannot be decrypted (the folder was copied from another PC or Windows user)."""
    if account_dir is None or not (account_dir / KEY_FILE).exists():
        return None
    try:
        return _dpapi("CryptUnprotectData", (account_dir / KEY_FILE).read_bytes()).decode()
    except (OSError, UnicodeDecodeError):
        log.warning("Der ElevenLabs-Schlüssel ist nicht lesbar")
        return None


def delete_key(account_dir: Path) -> None:
    (account_dir / KEY_FILE).unlink(missing_ok=True)
