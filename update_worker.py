"""Standalone installed update worker; bundled separately from the desktop process."""

from pathlib import Path
import sys

from app.update_install import run_helper


if __name__ == "__main__":
    raise SystemExit(run_helper(Path(sys.argv[1]).resolve()) if len(sys.argv) == 2 else 2)
