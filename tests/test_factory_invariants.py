"""The hedge factory's invariants: the ledger, K, the daily line, alerts.

68 scenarios, run as themselves. See `tests/_check_bridge.py` for why this is
four lines rather than a port.
"""

from __future__ import annotations

import pytest

from checks import factorycheck as _suite
# A sibling import, NOT `from tests...`: adding `tests/__init__.py` to make that
# work makes tests a package, and pytest then stops putting this directory on
# sys.path -- which broke test_http_bus and test_outbox, who import `fakehttp`
# from beside them.
from _check_bridge import adopt, failure_guard

pytestmark = pytest.mark.slow

_check_failures = failure_guard(_suite)
adopt(_suite, globals())
