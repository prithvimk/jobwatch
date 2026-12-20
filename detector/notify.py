"""ntfy push. Topic comes from NTFY_TOPIC (a secret: anyone who knows it can read the alerts).
Without NTFY_TOPIC, or with dry_run, messages are printed instead of sent.

Notifications only notify. A role push (run.py alert, remind.py closing-soon reminder) clicks through to
the role's row on the dashboard (ledger.click_url), carries view-only Apply / JD buttons (ledger.buttons)
and a sequence id, so marking the role on the dashboard deletes it (ledger.dismiss). Other pushes
(digest, weekly list, follow-up, board health) carry neither."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

IST = timezone(timedelta(hours=5, minutes=30))


def ist(ts: str) -> str:
    if len(ts) == 10:  # date only (e.g. Workday startDate): no time to convert
        return datetime.fromisoformat(ts).strftime("%d %b")
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(IST).strftime("%d %b %H:%M IST")


def push(title: str, message: str, click: str | None = None, actions: list[dict] | None = None,
         tags: list[str] | None = None, priority: int = 3, dry_run: bool = False, sequence_id: str | None = None) -> bool:
    topic = os.environ.get("NTFY_TOPIC")
    if dry_run or not topic:
        print(f"[push{' dry-run' if dry_run else ' skipped: NTFY_TOPIC unset'}] {title}\n    " + message.replace("\n", "\n    ")
              + (f"\n    -> {click}" if click else ""))
        return dry_run  # unset topic is not success: the posting stays pending and is retried
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    body = {"topic": topic, "title": title, "message": message, "priority": priority}
    if click:
        body["click"] = click
    if actions:
        body["actions"] = actions
    if tags:
        body["tags"] = tags
    if sequence_id:
        body["sequence_id"] = sequence_id
    headers = {"Authorization": f"Bearer {os.environ['NTFY_TOKEN']}"} if os.environ.get("NTFY_TOKEN") else {}
    try:
        r = requests.post(server, json=body, headers=headers, timeout=15, allow_redirects=False)
        r.raise_for_status()
        if r.status_code >= 300:  # a redirect is not a delivery
            raise RequestException(f"HTTP {r.status_code}")
        return True
    except RequestException as e:
        print(f"[push failed] {title}: {e}")
        return False
