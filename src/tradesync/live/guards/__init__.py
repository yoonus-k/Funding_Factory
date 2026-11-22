"""What stops the fleet, and what tells you.

`safety` holds the account limits and the alert lifecycle, `news`
the release blackout, `notify` the channel. They are grouped because
they are cross-cutting: every one of them is reached from the
request path and from the clock, and none of them owns a domain.
"""
