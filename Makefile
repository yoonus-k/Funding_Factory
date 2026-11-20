# Thin delegation to tasks.py, which holds the recipes.
#
# `make` is not installed on the Windows box this is developed on, so the
# commands cannot live here: they would describe something unrunnable where
# the work happens. They live in tasks.py, which needs only Python -- the one
# interpreter present on the dev box, the control host and the Wine agent
# host alike. This file exists so `make test` works where make does.

PY ?= python

.DEFAULT_GOAL := help
.PHONY: help install lint typecheck test test-all check audit deploy clean

help:
	@$(PY) tasks.py

install lint typecheck test test-all check audit deploy clean:
	@$(PY) tasks.py $@
