"""The live half: the MT5 trade copier that runs this model on real accounts.

`tradesync/` is the model. `tradesync/live/` is the same model with money attached -- a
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
unmodified, out of `tradesync/engine/seating.py`.

**FOUR SUBPACKAGES, AND THE FOUR MODULES THAT STAYED ARE THE ENTRY POINTS.**
    This was nineteen modules flat in one directory, 27,000 lines of it, with
    no boundary between the thing that decides who copies a trade and the thing
    that posts to Telegram about it.

    api.py        the FastAPI service. **systemd targets `tradesync.live.api:app`**,
                  so this one cannot move without the deploy moving with it
    fleetctl.py   the CLI -- `python -m tradesync.live.fleetctl`, named in the
                  `tradesync` wrapper and in a hundred help strings
    db.py         the connection and the WAL settings
    schema.py     the migrations

    copier/       the trade copier's own domain: `router` (who copies),
                  `control` (every fleet operation the API and the CLI share),
                  `fleet` (the state the page draws), `executions`, `views`,
                  `rehearse`, `wiring`, and `seating_bridge` -- the ONE place
                  this half reaches into the simulator
    hedge/        the funding factory: `factory` and `hedger`. Shares the
                  database with copier/ and nothing else
    guards/       what stops the fleet and what tells you: `safety`, `news`,
                  `notify`. Cross-cutting on purpose -- each is reached from
                  the request path AND from the clock, and none owns a domain
    routes/       the HTTP surface by audience: `auth`, `control_api`,
                  `factory_api`

    web/          the control centre the browser loads
    tools/        the Selenium UI auditor

    **Imports inside here are absolute**, `from tradesync.live.copier import
    router` rather than `from . import router`. With subpackages the relative
    form stops saying where a module lives, and a deferred import inside a
    function -- of which this package has a dozen, to break cycles -- becomes
    unreadable at the call site.

The service is `tradesync.live.api:app`; the CLI is `python -m tradesync.live.fleetctl`.
"""
