# Funding Factory — one place that knows how to run things.
#
# Before this, "how do I test it" had five answers in three files and none of
# them was complete: pytest for the agents, `python -m checks.X` nine times for
# the control plane and the simulator, a separate audit script, and no linter
# at all. CI and a person should run the SAME command, or a green local run
# means nothing.
#
# Windows: use `make` from Git Bash, or read the recipe and run it by hand.

PY ?= python

.DEFAULT_GOAL := help
.PHONY: help install lint typecheck test test-all check audit deploy clean

help:  ## show this
	@grep -hE '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) \
	  | awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:  ## dev dependencies (ruff, mypy, pytest)
	$(PY) -m pip install -e ".[dev]"

lint:  ## ruff — syntax errors, undefined names, dead stores
	$(PY) -m ruff check .

typecheck:  ## mypy — a REPORT, not a gate; it is lenient on purpose
	-$(PY) -m mypy prop_hedge tradesync

test:  ## the fast suite: the agents, no MT5 and no VPS needed
	$(PY) -m pytest tests -q -m "not slow and not live and not gui"

test-all:  ## everything pytest can see, including the slow and GUI ones
	$(PY) -m pytest tests -q

# Not yet pytest -- Phase 3 converts these. Until then they are named here so
# `make check` is still the one command that runs everything.
check: lint  ## lint + every check suite (several minutes)
	$(PY) -m checks.parity
	$(PY) -m checks.grid
	$(PY) -m checks.doctrine
	$(PY) -m checks.store
	$(PY) -m checks.app
	$(PY) -m checks.css
	$(PY) -m checks.livecheck
	$(PY) -m checks.controlcheck
	$(PY) -m checks.factorycheck
	$(PY) Tools/audit_benchmark.py

audit:  ## the 83 wiring claims from the edge-case audit
	$(PY) Tools/audit_benchmark.py

deploy:  ## ship tradesync/ to the control host (needs -VpsHost set below)
	powershell -NoProfile -File tradesync/live/push.ps1 -VpsHost 31.97.125.105

clean:  ## remove caches and build output
	rm -rf build dist .pytest_cache .ruff_cache .mypy_cache *.egg-info
	find . -name __pycache__ -type d -prune -not -path "./.venv/*" -exec rm -rf {} +
