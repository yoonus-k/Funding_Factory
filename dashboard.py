"""Entry point for the Streamlit dashboard.

    streamlit run dashboard.py

Everything lives in `wwa.app`; this only puts the repo root on the path so the
package resolves without an install step, and it keeps working from the parent
directory too (`streamlit run wwa_simulator/dashboard.py`).
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wwa.app.dashboard import main  # noqa: E402

main()
