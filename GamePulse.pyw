"""No-console Windows launcher for GamePulse."""

import os
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def _run() -> int:
    from gamepulse.server import main

    return main()


if __name__ == "__main__":
    try:
        raise SystemExit(_run())
    except SystemExit:
        raise
    except Exception:
        base = Path(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")) / "GamePulse"
        base.mkdir(parents=True, exist_ok=True)
        (base / "startup_error.log").write_text(traceback.format_exc(), encoding="utf-8")
        raise
