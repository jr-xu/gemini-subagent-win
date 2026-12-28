"""Isolated-safe entrypoint (`python -I -B -X utf8 gemini_bus/run.py ...`)."""
from pathlib import Path
import sys

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from gemini_bus.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
