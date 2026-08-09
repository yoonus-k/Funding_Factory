"""Push alerts out of the box.

Phase 4 of docs/production_plan.md. A dashboard that shows a red dot only helps
if someone is looking at it; an alert nobody sees is a log line.

Deliberately small and deliberately fail-soft:

  * **stdlib only.** `urllib.request`, no `requests` -- one fewer dependency on a
    box that manages real money.
  * **Never blocks a request.** Sending happens on a daemon thread with a short
    timeout. Telemetry arrives every five seconds from every terminal; a slow
    Telegram API must not become a slow `/slaves/sync`.
  * **Never raises.** A notification failure is logged and dropped. The alert is
    already durable in the `alert` table -- the push is the convenience, not the
    record.
  * **No-op when unconfigured**, so nothing has to be stubbed out in tests or in
    a local run.

    export WWA_TELEGRAM_BOT_TOKEN=123456:AA...
    export WWA_TELEGRAM_CHAT_ID=-1001234567890
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request

BOT_TOKEN = os.environ.get("WWA_TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("WWA_TELEGRAM_CHAT_ID", "").strip()
TIMEOUT_SECONDS = 5

# Below this, an alert is recorded but not pushed. Everything is worth storing;
# not everything is worth waking someone up for.
MIN_SEVERITY = os.environ.get("WWA_NOTIFY_MIN_SEVERITY", "warn").lower()
_RANK = {"info": 0, "warn": 1, "critical": 2}

ICON = {"info": "ℹ️", "warn": "⚠️", "critical": "\U0001f6a8"}


def configured() -> bool:
    return bool(BOT_TOKEN and CHAT_ID)


def _post(text: str) -> None:
    payload = urllib.parse.urlencode({
        "chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        with urllib.request.urlopen(url, data=payload, timeout=TIMEOUT_SECONDS) as response:
            if response.status != 200:
                print(f"[notify] telegram HTTP {response.status}", flush=True)
    except (urllib.error.URLError, OSError, ValueError) as error:
        # Swallowed on purpose: the alert row is the record, this is the push.
        print(f"[notify] telegram failed: {error}", flush=True)


def send(text: str, severity: str = "warn") -> bool:
    """Queue a message. Returns whether it was dispatched at all."""
    if not configured():
        return False
    if _RANK.get(severity, 1) < _RANK.get(MIN_SEVERITY, 1):
        return False
    threading.Thread(target=_post, args=(text,), daemon=True).start()
    return True


def alert(kind: str, severity: str, summary: str, detail: dict | None = None,
          account: str | None = None) -> bool:
    """Format and push one alert."""
    lines = [f"{ICON.get(severity, '')} <b>{severity.upper()}</b> — {kind}"]
    if account:
        lines.append(f"account: <code>{account}</code>")
    lines.append(summary)
    if detail:
        body = json.dumps(detail, indent=None, default=str)[:600]
        lines.append(f"<code>{body}</code>")
    return send("\n".join(lines), severity)
