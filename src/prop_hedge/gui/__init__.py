"""The setup and control window.

    python -m prop_hedge.setup_gui

Four files: `theme` (tokens), `widgets` (the kit), `system` (terminals,
brokers, the control host, the two agent processes) and `app` (the window).
`prop_hedge.setup_gui` is a shim over this package so the .bat and the console
script keep working.
"""

from .app import App, main

__all__ = ["App", "main"]
