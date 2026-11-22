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

# **`python dashboard.py` IS NOT HOW THIS RUNS, AND IT USED TO LOOK LIKE IT
# ALMOST WAS.** Streamlit builds the page by executing this file itself, so
# running it with a bare interpreter calls every `st.*` with no script run
# context: nothing is served, nothing opens, and the output is a wall of
# `missing ScriptRunContext` warnings that reads like a broken install rather
# than like the wrong command. One line is cheaper than that confusion.
if __name__ == "__main__":
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        _inside = get_script_run_ctx() is not None
    except Exception:          # noqa: BLE001  -- a private API; never fatal
        _inside = True         # cannot tell, so do not get in the way
    if not _inside:
        sys.exit("This is a Streamlit app, so Streamlit has to run it:\n\n"
                 "    streamlit run dashboard.py\n")

main()
