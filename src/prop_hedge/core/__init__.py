"""The agent's domain core: what it is allowed to do, and how it decides.

`mandate` is the authority the control host grants, `sizing` turns it into
lots, `standing` is the dead-man, `store` is the agent's own SQLite record,
`supervisor` is the poll loop, and `events`/`config` are the vocabulary.

What stayed outside: `__main__` (the `python -m prop_hedge` entry point),
`setup_gui` (a console script AND what `factory gui` launches), and the four
adapter packages -- `bus/`, `mt5/`, `roles/`, `gui/` -- which are edges, not
core.
"""
