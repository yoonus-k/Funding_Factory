"""Entry point for the Streamlit dashboard.

    streamlit run dashboard.py

Everything lives in `tradesync.app`; this only puts the repo root on the path so the
package resolves without an install step, and it keeps working from the parent
directory too (`streamlit run dashboard.py`).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tradesync.app.dashboard import main  # noqa: E402

main()
