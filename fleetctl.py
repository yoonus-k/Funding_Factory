"""Entry point for the live fleet's CLI.

    python fleetctl.py account list
    python fleetctl.py seat --account 1 --phase eval1
    python fleetctl.py overlap

Everything lives in `tradesync.live.fleetctl`; this only puts the repo root on the
path so the package resolves without an install step. On the VPS the same
commands are `./venv/bin/python -m tradesync.live.fleetctl ...` -- identical code,
and the module form is what the systemd unit and the deploy script use.

Every command here is also a button in the control centre at `/`. The CLI is
the one that keeps working when the browser cannot reach the box.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tradesync.live.fleetctl import main  # noqa: E402

# Exit with the command's own code. Calling `main()` bare discarded it, so a
# refused edit -- a bad risk percent, an account that does not exist -- printed
# its error and still exited 0, which is a lie to anything scripting this.
raise SystemExit(main())
