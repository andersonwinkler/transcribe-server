# server package
from pathlib import Path as _Path

try:
    # Single source of truth: the VERSION file at the repo root.
    __version__ = (_Path(__file__).resolve().parent.parent / "VERSION").read_text().strip()
except OSError:  # bare package copy without the repo root
    __version__ = "0.0.0+unknown"
