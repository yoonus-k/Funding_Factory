"""Verification scripts. There is no test runner -- each one is `python checks/<name>.py`.

    common   the shared fixture; every other script builds its configs from it
    parity   the CLI and the dashboard must be the same model
    grid     model and tier-grid invariants, including one trader / one trade
    store    ledger round-trip, schema migrations, cascade delete
    app      exception sweep over every dashboard state

`python checks/run_all.py` runs the lot.
"""
