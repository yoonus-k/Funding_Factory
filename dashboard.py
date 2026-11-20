"""Entry point for the Streamlit dashboard.

    streamlit run dashboard.py

Everything lives in `tradesync.app`; this only puts `src/` on the path so the
package resolves without an install step, and it keeps working from the parent
directory too (`streamlit run dashboard.py`).
"""

import sys
from pathlib import Path

# **`src`, NOT the repo root.** The packages moved under src/ in the layout
# change and this line did not follow them, so it has been inserting a
# directory that contains no package at all. It kept working only because a
# dev box has `pip install -e .`; a fresh clone running this file got
# ModuleNotFoundError, which is the one case the line exists for.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from tradesync.app.dashboard import main  # noqa: E402

main()
