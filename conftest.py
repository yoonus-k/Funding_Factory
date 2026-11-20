"""Make `src/` importable for a checkout that has not been installed.

With a src/ layout the packages are not beside the tests any more, so `import
tradesync` works only once something has put `src/` on the path. The right
answer is `pip install -e .`, which CI does and `python tasks.py install`
does -- this is the net under it, so a fresh clone can run the suite before
reading any instructions.

It only acts when the package is genuinely unreachable, so an installed
package always wins and nobody ends up testing the checkout while believing
they tested the install.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent / "src"

if SRC.is_dir() and importlib.util.find_spec("prop_hedge") is None:
    sys.path.insert(0, str(SRC))
