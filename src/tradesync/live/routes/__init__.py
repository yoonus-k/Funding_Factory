"""The HTTP surface, split by who is allowed to call it.

`auth` is the two credentials; `control` and `factory` are the
route modules behind the dashboard key. The app itself stays at
`tradesync.live.api` because that is what systemd targets.
"""
