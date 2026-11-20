#!/usr/bin/env python
"""Entry point for the batch CLI.

    python simulate.py --profile declining --cycles 12 --no-sweep --monte-carlo-runs 50

Everything lives in `tradesync.cli.main`; this only puts the repo root on the path so
the package resolves without an install step.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tradesync.cli.main import main  # noqa: E402

if __name__ == "__main__":
    main()
