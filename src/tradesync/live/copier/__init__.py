"""The copier: who trades, what happened, and the fleet's own state.

`router` decides who copies a signal, `control` is every fleet
operation the API and the CLI share, `fleet` is the view the page
draws, and `seating_bridge` is the one place this half reaches into
the simulator -- so the live router cannot reimplement the seating
rules.
"""
