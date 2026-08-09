"""The live half: the MT5 trade copier that runs this model on real accounts.

`wwa/` is the model. `wwa/live/` is the same model with money attached -- a
FastAPI service on a VPS, a Master EA that reports the trades you take, Slave
EAs that copy the ones the router says to copy, and the control centre you
manage the fleet from.

**It is one package on purpose.** This was a separate `Master_Slave_Copy/`
directory that reached into the simulator by file path for the three modules it
needed, and the seam showed everywhere: two READMEs, two ideas of what a "phase"
was, a chart the operator could only see by copying a database to another
machine, and a fleet you could only administer over SSH. The keystone that makes
one package honest is that a **signal's sequence number IS the simulator's
`step`** -- so `on_duty`, `first_activation` and `start_step_for` run live,
unmodified, out of `wwa/engine/seating.py`.

    api.py             the FastAPI service -- EA endpoints, control, live chart
    control.py         every fleet operation, as functions the API and the CLI share
    views.py           the live fleet as the simulator's own derivations
    fleetctl.py        the CLI over the same functions in control.py
    keys.py            mint and revoke API keys
    auth.py db.py schema.py        identity, connection, migrations
    executions.py fleet.py         the trade record and the fleet's state
    router.py safety.py notify.py  who copies, what is wrong, and telling you
    ea/                the MQL5 expert advisors
    web/               the control centre the browser loads

The service is `wwa.live.api:app`; the CLI is `python -m wwa.live.fleetctl`.
"""
