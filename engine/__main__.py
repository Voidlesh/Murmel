"""Entry point: python -m engine"""
import os

# numpy's math library reserves about 30 MB per CPU thread when it is imported. The engine never needs those threads,
# and the model process, which inherits this, is faster without them. Must run before anything imports numpy.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler

from . import config


def _write_default_loopback(target: str) -> None:
    """Child-process mode for the session watchdog: write the current playback device to a file and exit."""
    from pathlib import Path

    from .audio import query_default_loopback_name

    try:
        name = query_default_loopback_name()
    except Exception:  # noqa: BLE001 - no playback device right now
        sys.exit(1)
    Path(target).write_text(name, encoding="utf-8")
    sys.exit(0)


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--default-loopback":
        _write_default_loopback(sys.argv[2])
    if len(sys.argv) >= 5 and sys.argv[1] == "--stt-worker":
        from .sttproc import serve

        serve(int(sys.argv[2]), sys.argv[3], sys.argv[4])
        sys.exit(0)
    if len(sys.argv) >= 4 and sys.argv[1] == "--convert-audio":
        from .sttproc import convert

        try:
            convert(sys.argv[2], sys.argv[3])
        except Exception:  # noqa: BLE001 - the engine only needs the exit code
            logging.getLogger(__name__).exception("Umwandlung fehlgeschlagen")
            sys.exit(1)
        sys.exit(0)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    handlers: list[logging.Handler] = [
        RotatingFileHandler(config.DATA_DIR / "engine.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    ]
    if sys.stderr:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=handlers)
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)

    from .server import Engine

    try:
        asyncio.run(Engine().run())
    except OSError as exc:
        logging.error("Engine-Start fehlgeschlagen (läuft sie schon?): %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
