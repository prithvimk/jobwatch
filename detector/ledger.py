"""Ledger (M4): what happened to every role alerted to the phone. Private: private/ledger.json, never committed.

One entry per posting, keyed "<board>:<job id>" (the same key as private/verdicts.json), carrying the
employer requisition id when the ATS exposes one. States:
    SHOWN    pushed to the phone, no reaction yet
    APPLIED  the user applied
    SKIPPED  the user decided not to
APPLIED and SKIPPED are never recommended again: a new posting on the same board with the same
requisition id (a repost under a new job id) is suppressed. A repost of a SHOWN role is alerted again
with a note saying when it was first shown.

Phone notifications only notify: tapping a role alert or a closing-soon reminder opens that role's row
on the dashboard (JOBWATCH_DASHBOARD_URL + "#" + anchor(key)), or the JD where the dashboard URL is
unset (GitHub Actions). Their buttons only open pages: Apply and JD.

Marking a role:
  - dashboard (detector/status.py, served by detector/web.py; PC or phone browser over Tailscale):
    Applied / Skip / Undo write the ledger at once.
  - phone, legacy: alerts sent before 2026-12-20 carry "Applied" / "Skip" buttons that POST
    "<status> <key>" to the reply topic (NTFY_REPLY_TOPIC, default "<NTFY_TOPIC>-reply"); `pull` still
    reads it each pass. ntfy.sh keeps messages 12 h, so it can go once those notifications have aged out.
  - laptop:
      uv run python -m detector.ledger list            # unresolved (SHOWN) roles, newest first
      uv run python -m detector.ledger list --all
      uv run python -m detector.ledger applied <ref>   # ref: board:id, job id, or requisition id
      uv run python -m detector.ledger skipped <ref>
      uv run python -m detector.ledger shown <ref>     # undo a mark
      uv run python -m detector.ledger pull            # read legacy phone taps now
      uv run python -m detector.ledger caps            # per-employer application limits (config.yaml company_caps)
Actions has no private/ directory, so it neither reads nor writes the ledger.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from detector import state
from detector.sources import Job

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = ROOT / "private"
LEDGER_FILE = PRIVATE / "ledger.json"
SHOWN, APPLIED, SKIPPED = "SHOWN", "APPLIED", "SKIPPED"
STATUSES = (SHOWN, APPLIED, SKIPPED)
RESOLVED = (APPLIED, SKIPPED)


def enabled() -> bool:
    return PRIVATE.is_dir()


def key(board: str, job_id: str) -> str:
    return f"{board}:{job_id}"


def load() -> dict:
    if LEDGER_FILE.exists():
        return json.loads(LEDGER_FILE.read_text(encoding="utf-8"))
    return {"version": 1, "roles": {}, "reply_since": ""}


@contextmanager
def locked(path: Path):
    """An exclusive lock between processes (the pass and the dashboard service share private/)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)  # released when the file closes
            yield


def _changed(e: dict) -> datetime:
    """When the role's status last changed; entries from before `updated_at` only have `marked_at`."""
    return _when(e.get("updated_at") or e.get("marked_at")) or datetime.min.replace(tzinfo=timezone.utc)


def _keep_newer(d: dict, disk: dict) -> None:
    """Take into `d` any role or newer mark that another process saved since `d` was loaded."""
    for k, other in disk["roles"].items():
        e = d["roles"].setdefault(k, other)
        if _changed(other) > _changed(e):
            for f in ("status", "marked_at", "updated_at"):
                if f in other:
                    e[f] = other[f]
                else:
                    e.pop(f, None)


def save(d: dict) -> None:
    with locked(LEDGER_FILE.with_name(".ledger.lock")):
        _keep_newer(d, load())
        _write(d)


def _write(d: dict) -> None:
    PRIVATE.mkdir(exist_ok=True)
    tmp = LEDGER_FILE.with_name(".ledger.json.tmp")
    tmp.write_text(json.dumps(d, indent=1, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(LEDGER_FILE)


def record_shown(d: dict, job: Job, verdict: dict | None = None, at: str | None = None) -> dict:
    """Called after a successful push. Never downgrades an APPLIED/SKIPPED mark."""
    e = d["roles"].setdefault(key(job.board, job.id), {"status": SHOWN})
    e.update(board=job.board, id=job.id, title=job.title, url=job.url, apply_url=job.apply_url)
    e.setdefault("shown_at", at or state.now_iso())
    if job.check_urls:
        e["check_url"] = job.check_urls[0]  # ATS detail API: decides whether it is still open (reminders)
    for k, v in (("req", job.req_id), ("closes_at", job.closes_at), ("posted_at", job.posted_at)):
        if v:
            e[k] = v
    if verdict:
        # coverage fields let the shared sort key (screen.rank) order ledger entries like verdicts
        e.update(verdict=verdict["verdict"], fit=verdict["fit"], coverage=verdict.get("coverage"),
                 pref_coverage=verdict.get("pref_coverage"))
    return e


def same_req(d: dict, job: Job) -> dict | None:
    """An earlier ledger entry for the same requisition on the same board under a different job id."""
    if not job.req_id:
        return None
    hits = [e for k, e in d["roles"].items()
            if e.get("board") == job.board and e.get("req") == job.req_id and k != key(job.board, job.id)]
    hits.sort(key=lambda e: e["status"] in RESOLVED, reverse=True)  # a resolved mark wins
    return hits[0] if hits else None


def _when(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


def cap_room(d: dict, board: str, cap: dict, now: datetime | None = None) -> tuple[int, str | None]:
    """Applications left under an employer's rolling limit (cap: max, days), and the date the next slot frees.

    A slot is used by an APPLIED role marked within `days`, or by a SHOWN role (alerted, no reaction yet) shown
    within `days`: an alert you have not answered already holds the slot it would take. SKIPPED frees it.
    Returns (room, frees_on): frees_on is set only when room <= 0 (when applications age out far enough).
    """
    now = now or datetime.now(timezone.utc)
    horizon = int(cap["days"]) * 86400
    applied, shown = [], 0
    for e in d["roles"].values():
        if e.get("board") != board:
            continue
        if e["status"] == APPLIED and (t := _when(e.get("marked_at"))) and (now - t).total_seconds() < horizon:
            applied.append(t)
        elif e["status"] == SHOWN and (t := _when(e.get("shown_at"))) and (now - t).total_seconds() < horizon:
            shown += 1
    room = int(cap["max"]) - len(applied) - shown
    frees = None
    if room <= 0:
        applied.sort()
        need = len(applied) + shown - int(cap["max"]) + 1  # applications that must age out (SHOWN ones go via Skip)
        if 0 < need <= len(applied):
            frees = (applied[need - 1] + timedelta(seconds=horizon)).date().isoformat()
    return room, frees


def mark(d: dict, k: str, status: str, at: str | None = None) -> dict:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {STATUSES}")
    board, _, jid = k.rpartition(":")
    e = d["roles"].setdefault(k, {"board": board, "id": jid, "status": SHOWN})
    at = at or state.now_iso()
    if (t := _when(at)) and t < _changed(e):
        return e  # the latest change wins: a phone tap read late does not undo a later click
    e["status"] = status
    e["marked_at"] = e["updated_at"] = at
    if status == SHOWN:
        e.pop("marked_at")
    return e


def find(d: dict, ref: str, seen: dict | None = None) -> list[str]:
    """Resolve a CLI ref: exact key, else a job id or requisition id in the ledger, else a job id in state."""
    r = ref.strip()
    if r in d["roles"]:
        return [r]
    low = r.lower()
    hits = [k for k, e in d["roles"].items() if k.lower() == low or str(e.get("id", "")).lower() == low
            or str(e.get("req", "")).lower() == low]
    if hits:
        return hits
    seen = seen if seen is not None else state.load_seen()
    out = []
    for board, bs in seen.get("boards", {}).items():
        for jid, e in bs.get("jobs", {}).items():
            if key(board, jid).lower() == low or jid.lower() == low or str(e.get("req", "")).lower() == low:
                out.append(key(board, jid))
    return out


# ---------------------------------------------------------------- phone notifications

def sequence_id(k: str) -> str:
    """One ntfy sequence per role, so a later push replaces the notification and a mark can delete it."""
    return "jw-" + hashlib.sha1(k.encode()).hexdigest()[:20]


def anchor(k: str) -> str:
    """The id of a role's row on the dashboard: readable, URL-safe, and unique ("Bank of America:R-1" and
    "Bank of America-R:1" slug alike, so a short hash of the exact key follows the slug)."""
    slug = re.sub(r"[^a-z0-9]+", "-", k.lower()).strip("-")[:48].strip("-")
    return f"r-{slug}-{hashlib.sha1(k.encode()).hexdigest()[:6]}"


def click_url(k: str, fallback: str | None) -> str | None:
    """Where tapping a role's notification goes: its row on the dashboard (JOBWATCH_DASHBOARD_URL, the
    home server's tailnet address), else `fallback` (the JD) where no dashboard is set, as on Actions."""
    base = os.environ.get("JOBWATCH_DASHBOARD_URL", "").strip()
    return f"{base}#{anchor(k)}" if base else fallback


def dismiss(k: str, c: requests.Session | None = None) -> None:
    """Delete a marked role's notification from the phone. Errors are printed, never raised."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    headers = {"Authorization": f"Bearer {os.environ['NTFY_TOKEN']}"} if os.environ.get("NTFY_TOKEN") else {}
    url = f"{_server()}/{topic}/{sequence_id(k)}"
    try:
        r = c.delete(url, headers=headers) if c else requests.delete(url, headers=headers, timeout=10)
        r.raise_for_status()
    except RequestException as e:
        print(f"ledger: removing the notification for {k} failed: {type(e).__name__}")


def set_status(k: str, status: str) -> dict:
    """Record a dashboard click now, under the lock."""
    with locked(LEDGER_FILE.with_name(".ledger.lock")):
        d = load()
        e = mark(d, k, status)
        _write(d)
    return e


def actions(job: Job) -> list[dict]:
    return buttons(job.apply_url, job.url)


def buttons(apply_url: str | None, url: str | None) -> list[dict]:
    """A role notification's buttons only open pages: Apply (the form) and JD. Marking happens on the
    dashboard, which tapping the notification opens (click_url)."""
    return [{"action": "view", "label": label, "url": u} for label, u in (("Apply", apply_url), ("JD", url)) if u]


# ---------------------------------------------------------------- legacy phone replies via ntfy
# Alerts sent before 2026-12-20 carry Applied / Skip buttons that POST to the reply topic. `pull` keeps
# reading it so those still work; ntfy.sh keeps messages 12 h, so this can go once they have aged out.

def _server() -> str:
    return os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")


def reply_topic() -> str | None:
    if os.environ.get("NTFY_REPLY_TOPIC"):
        return os.environ["NTFY_REPLY_TOPIC"]
    return f"{os.environ['NTFY_TOPIC']}-reply" if os.environ.get("NTFY_TOPIC") else None


def parse_reply(text: str) -> tuple[str, str] | None:
    verb, _, k = text.strip().partition(" ")
    status = {"applied": APPLIED, "skipped": SKIPPED, "skip": SKIPPED, "shown": SHOWN}.get(verb.lower())
    return (status, k.strip()) if status and ":" in k else None


def fetch_replies(c: requests.Session, since: str) -> list[dict]:
    topic = reply_topic()
    if not topic:
        return []
    headers = {"Authorization": f"Bearer {os.environ['NTFY_TOKEN']}"} if os.environ.get("NTFY_TOKEN") else {}
    r = c.get(f"{_server()}/{topic}/json", params={"poll": "1", "since": since or "12h"}, headers=headers)
    r.raise_for_status()
    msgs = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    return [m for m in msgs if m.get("event") == "message"]


def apply_replies(d: dict, msgs: list[dict]) -> list[tuple[str, str]]:
    done = []
    for m in sorted(msgs, key=lambda m: m.get("time", 0)):
        p = parse_reply(m.get("message", ""))
        if p:
            status, k = p
            at = datetime.fromtimestamp(m["time"], timezone.utc).isoformat(timespec="seconds") if m.get("time") else None
            mark(d, k, status, at)
            done.append((k, status))
        if m.get("id"):
            d["reply_since"] = m["id"]
    return done


def pull(c: requests.Session | None = None) -> list[tuple[str, str]]:
    """Read phone taps since the last one read and record them. Errors are printed, never raised."""
    if not enabled() or not reply_topic():
        return []
    d = load()
    read_at = state.now_iso()  # taken before the request: a tap after this is not in the reply
    try:
        if c is None:
            with requests.Session(timeout=15) as cc:
                msgs = fetch_replies(cc, d.get("reply_since", ""))
        else:
            msgs = fetch_replies(c, d.get("reply_since", ""))
    except RequestException as e:
        print(f"ledger: reading phone replies failed: {type(e).__name__}: {str(e)[:150]}")
        return []
    done = apply_replies(d, msgs)
    d["reply_read_at"] = read_at  # the status page shows a tap made after this as still to be read
    save(d)
    for k, status in done:
        print(f"ledger: {k} -> {status} (phone)")
    for k in {k for k, _ in done}:
        if d["roles"][k]["status"] in RESOLVED:
            dismiss(k, c)
    return done


# ---------------------------------------------------------------- CLI

def _line(k: str, e: dict) -> str:
    v = f" {e['verdict']} fit {e['fit'] if e.get('fit') is not None else '?'}" if e.get("verdict") else ""
    closes = f" closes {e['closes_at'][:10]}" if e.get("closes_at") else ""
    shown = (e.get("shown_at") or "")[:10]
    return f"{e['status']:<8} {shown:<10} {k}  {e.get('title', '(title unknown: alerted from Actions)')}{v}{closes}"


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(prog="detector.ledger")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--all", action="store_true")
    for name in ("applied", "skipped", "shown"):
        p = sub.add_parser(name)
        p.add_argument("refs", nargs="+")
    sub.add_parser("pull")
    sub.add_parser("caps")
    args = ap.parse_args(argv)

    from detector.run import load_env
    load_env()
    if args.cmd == "pull":
        done = pull()
        print(f"{len(done)} mark(s) read from the phone")
        return 0
    d = load()
    if args.cmd == "caps":
        import yaml
        caps = yaml.safe_load((Path(__file__).with_name("config.yaml")).read_text(encoding="utf-8")).get("company_caps") or {}
        for board, cap in caps.items():
            room, frees = cap_room(d, board, cap)
            print(f"{board}: {max(room, 0)} of {cap['max']} free in {cap['days']} days"
                  + (f", next slot {frees}" if frees else ""))
        return 0
    if args.cmd == "list":
        rows = [(k, e) for k, e in d["roles"].items() if args.all or e["status"] == SHOWN]
        rows.sort(key=lambda r: r[1].get("shown_at") or "", reverse=True)
        for k, e in rows:
            print(_line(k, e))
        print(f"{len(rows)} role(s)")
        return 0
    rc = 0
    for ref in args.refs:
        hits = find(d, ref)
        if len(hits) != 1:
            print(f"{ref!r}: {'no match' if not hits else 'ambiguous: ' + ', '.join(hits)}")
            rc = 1
            continue
        e = mark(d, hits[0], args.cmd.upper())
        print(_line(hits[0], e))
        if e["status"] in RESOLVED:
            dismiss(hits[0])
    save(d)
    return rc


if __name__ == "__main__":
    sys.exit(main())
