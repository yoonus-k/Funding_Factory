"""Entry point for the live service -- the API the EAs talk to and the control
centre you manage the fleet from.

    python serve.py                 # http://127.0.0.1:8080
    python serve.py --host 0.0.0.0 --port 8080 --reload

On the VPS this is not what runs: systemd runs uvicorn against
`tradesync.live.api:app` directly, behind Caddy. This exists so the same service can
be brought up on a laptop against a copy of `tradesync.db` -- which is how you
try a settings change before it touches real accounts.

Point it at a database with `TRADESYNC_DB=/path/to/tradesync.db`.
"""

import argparse
import os
import sys
from pathlib import Path

# **`src`, NOT the repo root.** The packages moved under src/ in the layout
# change and this line did not follow them, so it has been inserting a
# directory that contains no package at all. It kept working only because a
# dev box has `pip install -e .`; a fresh clone running this file got
# ModuleNotFoundError, which is the one case the line exists for.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))


def load_env(path: Path) -> list[str]:
    """Read KEY=value lines into the environment, without overriding a real one.

    A hand-rolled five-line parser rather than python-dotenv, because this is
    the only place that needs it and the live service has no business gaining a
    dependency for a laptop convenience. Anything already exported wins, so
    `TRADESYNC_DB=... python serve.py` still points where you said.
    """
    if not path.exists():
        return []
    loaded = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value
            loaded.append(key)
    return loaded


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--host", default="127.0.0.1",
                        help="127.0.0.1 by default: without TLS in front, a key "
                             "posted to this box crosses the network in cleartext")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--reload", action="store_true", help="restart on edit")
    parser.add_argument("--env", default="local.env",
                        help="KEY=value file read before startup (default local.env)")
    args = parser.parse_args()

    loaded = load_env(Path(__file__).resolve().parent / args.env)
    if loaded:
        print(f"[env] {args.env}: {', '.join(loaded)}")

    import uvicorn
    uvicorn.run("tradesync.live.api:app", host=args.host, port=args.port, reload=args.reload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
