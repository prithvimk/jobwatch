"""Status page, laptop only: private/status.html, rewritten at the end of every detector.sync pass.

Served by detector/web.py, so the roles can be checked and marked from a browser:
  - headline figures: roles to act on, applied in 30 days, posting-to-alert and alert-to-applied medians,
    applied roles that have closed, replies recorded
  - roles to act on: SHOWN ledger entries, best fit first, with the screener's verdict, gaps,
    stated closing date, kit and links. Applied / Skip / Undo buttons post to the service, which records
    the mark at once. This is the only place roles are marked besides the CLI: phone notifications only
    notify, and tapping one opens <JOBWATCH_DASHBOARD_URL>#<ledger.anchor(key)>. Every role row (to act
    on and resolved) has that id; on load the page scrolls to it and flashes it, says "Already marked"
    in a resolved row, and shows a note at the top for a role marked over 30 days ago (OLDER_MARKS) or not
    on the page at all. Under 600 px wide (a phone over Tailscale) both sections are stacked cards with
    44 px tap targets instead of a table.
  - trends: marks per day, apply rate by fit, alerts by company, posting-to-alert and alert-to-mark
    times, the hours relevant postings are first seen, and the skills this week's IN/STRETCH JDs asked
    for. Captions are fixed templates filled in by code (no Claude), and state facts, never causes.
  - runner: the last state commit and which runner made it, and problems logged by the current pass
    (the page warns once it was written over 15 min ago)
  - new postings in the last 7 days by status, the OUT roles queued for tonight's digest, recently
    resolved roles (APPLIED / SKIPPED, last 30 days), and boards (health, IDs tracked, new postings in
    the last 7 days, pending, alerted, last new posting)

Type is Archivo (Google Fonts; the system font when offline); the background is a soft gradient, light
grey by day and slate from 19:00 to 07:00 local time.
The page holds private role data, so it stays in private/ like the ledger.

  uv run python -m detector.status    # write it now and print its path
"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from urllib.parse import quote

import yaml

from detector import ledger, remind, screen, state
from detector.sources import FETCHERS

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "private" / "status.html"
LOG = ROOT / "private" / "logs" / "sync.log"
IST = remind.IST
STALE_MIN = 15
RECENT = timedelta(days=7)
RESOLVED_WINDOW = timedelta(days=30)
TREND_DAYS = 30
HEAT_DAYS = 28
PROBLEM = re.compile(r"failed|UNKNOWN|Traceback|Error|unavailable", re.I)
# workday.py logs a list row holding only a requisition id (no title or link). The board itself is fine,
# so these are counted in one muted line, never as problems.
SKIPPED_ROW = re.compile(r"(.+?): Workday list row with no link")
RUNNERS = {"laptop": "home server"}  # the state commits' "(laptop)" is the main runner, now on the home server
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
LAT_BINS = ((15, "under 15 min"), (30, "15–30 min"), (60, "30–60 min"), (180, "1–3 h"), (720, "3–12 h"),
            (None, "over 12 h"))
ACT_BINS = ((30, "under 30 min"), (120, "30 min–2 h"), (480, "2–8 h"), (1440, "8–24 h"), (4320, "1–3 days"),
            (None, "over 3 days"))


def _t(s: str | None) -> datetime | None:
    return remind.when(s)


def _ist(s: str | None, date_only: bool = False) -> str:
    t = _t(s)
    if not t:
        return ""
    if date_only or (s and len(s) == 10):
        return t.astimezone(IST).strftime("%d %b")
    return t.astimezone(IST).strftime("%d %b %H:%M")


def _ago(t: datetime | None, now: datetime) -> str:
    if not t:
        return ""
    m = int((now - t).total_seconds() // 60)
    if m < 60:
        return f"{m} min ago"
    if m < 48 * 60:
        return f"{m // 60} h ago"
    return f"{m // 1440} d ago"


def _link(url: str | None, text: str) -> str:
    if not url or not url.startswith(("http://", "https://", "kits/")):
        return escape(text)
    return f'<a href="{escape(url)}" target="_blank" rel="noopener">{escape(text)}</a>'


def _kit(board: str, job_id: str) -> Path | None:
    safe = re.sub(r"[^A-Za-z0-9]+", "-", f"{board}-{job_id}").strip("-")
    hits = sorted(screen.KITS.glob(f"*-{safe}.md")) if screen.KITS.is_dir() else []
    return hits[-1] if hits else None


def _load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default
    except (OSError, ValueError):
        return default


def _n(x: int) -> str:
    return f"{x:,}"


def _pct(a: int, b: int) -> int:
    return round(100 * a / b) if b else 0


# ---------------------------------------------------------------- metrics (pure, tested)

def latencies(roles: dict) -> list[float]:
    """Minutes from the stated posting time to the alert, for roles whose ATS states a time, not just a date."""
    out = []
    for e in roles.values():
        p, s = e.get("posted_at"), _t(e.get("shown_at"))
        if p and len(p) > 10 and s and (pt := _t(p)) and s >= pt:
            out.append((s - pt).total_seconds() / 60)
    return out


def act_times(roles: dict, only: tuple[str, ...] = ledger.RESOLVED) -> list[float]:
    """Minutes from the alert to the Applied/Skip mark."""
    out = []
    for e in roles.values():
        s, m = _t(e.get("shown_at")), _t(e.get("marked_at"))
        if e.get("status") in only and s and m and m >= s:
            out.append((m - s).total_seconds() / 60)
    return out


def bins(values: list[float], edges: tuple) -> list[tuple[str, int]]:
    out = []
    lo = 0.0
    for hi, label in edges:
        out.append((label, sum(lo <= v < hi for v in values) if hi is not None else sum(v >= lo for v in values)))
        lo = hi if hi is not None else lo
    return out


def marks_by_day(roles: dict, now: datetime, days: int = TREND_DAYS) -> list[tuple[datetime, int, int]]:
    """(IST date, applied, skipped) for each of the last `days` days, oldest first."""
    today = now.astimezone(IST).date()
    c: Counter = Counter()
    for e in roles.values():
        m = _t(e.get("marked_at"))
        if m and e.get("status") in ledger.RESOLVED:
            c[(m.astimezone(IST).date(), e["status"])] += 1
    out = []
    for i in range(days - 1, -1, -1):
        d = today - timedelta(days=i)
        out.append((datetime(d.year, d.month, d.day), c[(d, ledger.APPLIED)], c[(d, ledger.SKIPPED)]))
    return out


def fit_rates(roles: dict) -> list[tuple[int, int, int]]:
    """(fit, applied, marked) for fit 5 down to 1, over every resolved role with a fit."""
    c: Counter = Counter()
    for e in roles.values():
        if e.get("status") in ledger.RESOLVED and isinstance(e.get("fit"), int):
            c[(e["fit"], "all")] += 1
            c[(e["fit"], "a")] += e["status"] == ledger.APPLIED
    return [(f, c[(f, "a")], c[(f, "all")]) for f in range(5, 0, -1) if c[(f, "all")]]


def by_company(roles: dict, now: datetime, top: int = 12) -> tuple[int, list[tuple[str, int, int]]]:
    """(alerts in the last 30 days, [(board, alerts, applied)] for the boards with the most alerts)."""
    n: Counter = Counter()
    a: Counter = Counter()
    for e in roles.values():
        s = _t(e.get("shown_at"))
        if s and now - s <= timedelta(days=TREND_DAYS):
            n[e.get("board", "")] += 1
            a[e.get("board", "")] += e.get("status") == ledger.APPLIED
    return sum(n.values()), [(b, k, a[b]) for b, k in sorted(n.items(), key=lambda x: (-x[1], x[0]))[:top]]


def hour_grid(seen: dict, now: datetime, days: int = HEAT_DAYS) -> list[list[int]]:
    """7 x 24 counts (Monday first, IST hours) of postings that passed the prefilter (alerted or screened),
    by the time they were first seen, over the last `days` days."""
    grid = [[0] * 24 for _ in range(7)]
    for bs in seen.get("boards", {}).values():
        for j in bs.get("jobs", {}).values():
            t = _t(j.get("first_seen"))
            if j.get("status") in ("alerted", "screened") and t and now - t <= timedelta(days=days):
                ti = t.astimezone(IST)
                grid[ti.weekday()][ti.hour] += 1
    return grid


# ---------------------------------------------------------------- headline figures

def _tile(label: str, value: str, ctx: str, unit: str = "", red: bool = False) -> str:
    u = f"<small>{escape(unit)}</small>" if unit else ""
    return (f"<div class='tile'><div class='lab'>{escape(label)}</div><div class='val{' red' if red else ''}'>"
            f"{escape(value)}{u}</div><div class='ctx'>{ctx}</div></div>")


def _dur(minutes: float | None) -> tuple[str, str]:
    if minutes is None:
        return "–", ""
    if minutes < 90:
        return f"{round(minutes)}", "min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f}".rstrip("0").rstrip("."), "h"
    return f"{minutes / 1440:.1f}".rstrip("0").rstrip("."), "days"


def tiles(led: dict, verdicts: dict, now: datetime) -> str:
    roles = led["roles"]
    shown = {k: e for k, e in roles.items() if e.get("status") == ledger.SHOWN}
    vs = Counter(e.get("verdict") or verdicts.get(k, {}).get("verdict") or "unscreened" for k, e in shown.items())
    soon = sum(1 for e in shown.values() if (c := _t(e.get("closes_at"))) and now <= c <= now + timedelta(days=2)
               and not e.get("closed_at"))
    act_ctx = ", ".join(f"{vs[v]} {v}" for v in ("IN", "STRETCH", "unscreened") if vs[v]) or "nothing waiting"
    if shown:
        act_ctx += f"; {soon} closing within 2 days" if soon else "; none closing soon"

    marked = [e for e in roles.values() if e.get("status") in ledger.RESOLVED
              and (m := _t(e.get("marked_at"))) and now - m <= RESOLVED_WINDOW]
    applied30 = sum(e["status"] == ledger.APPLIED for e in marked)

    lat = latencies(roles)
    lv, lu = _dur(statistics.median(lat) if lat else None)
    acts_a, acts = act_times(roles, (ledger.APPLIED,)), act_times(roles)
    av, au = _dur(statistics.median(acts_a) if acts_a else None)
    allv, allu = _dur(statistics.median(acts) if acts else None)

    applied = [e for e in roles.values() if e.get("status") == ledger.APPLIED]
    closed = [(c - m).total_seconds() / 86400 for e in applied
              if (c := _t(e.get("closed_at"))) and (m := _t(e.get("marked_at")))]
    cd = round(statistics.median(closed)) if closed else 0
    closed_ctx = (("median " + ("under a day" if cd == 0 else f"{cd} day{'' if cd == 1 else 's'}") + " after applying")
                  if closed else "none seen closed yet")
    replies = sum(1 for e in applied if any(x.get("stage") != "acknowledged" for x in e.get("events") or []))

    return "<div class='tiles'>" + "".join((
        _tile("To act on", str(len(shown)), escape(act_ctx), red=bool(shown)),
        _tile("Applied, 30 days", str(applied30), f"{_pct(applied30, len(marked))}% of the {len(marked)} roles you marked"
              if marked else "nothing marked yet"),
        _tile("Posting to alert", lv, f"median of {len(lat)} role{'' if len(lat) == 1 else 's'} with a stated posting time"
              if lat else "no stated posting times yet", lu),
        _tile("Alert to applied", av, f"median; {allv} {allu} for all marks" if acts else "nothing marked yet", au),
        _tile("Closed after you applied", str(len(closed)), closed_ctx),
        _tile("Replies recorded", str(replies), f"of {len(applied)} applied; add them with detector.outcomes"),
    )) + "</div>"


# ---------------------------------------------------------------- trends

def _chart(title: str, take: str, body: str, full: bool = False, legend: str = "") -> str:
    """legend: the grey series' name, for the charts that split applied from the rest."""
    lg = ("<div class='legend'><span><i style='background:var(--acc)'></i>Applied</span>"
          f"<span><i style='background:var(--rest)'></i>{legend}</span></div>") if legend else ""
    return (f"<div class='chart{' full' if full else ''}'><h3>{escape(title)}</h3><p class='take'>{take}</p>"
            f"{lg}{body}</div>")


def _hist(rows: list[tuple[str, int]], unit: str) -> str:
    mx = max((n for _, n in rows), default=0) or 1
    cols = "".join(f"<div class='c' data-tip='{escape(lab)}: {n} {unit}'><i style='height:{n / mx * 100:.1f}%;"
                   f"background:var(--acc)'></i><span class='v' style='bottom:calc({n / mx * 100:.1f}% + 3px)'>{n}</span>"
                   "</div>" for lab, n in rows)
    return (f"<div class='cols hist'>{cols}</div><div class='xax'>"
            + "".join(f"<span>{escape(lab)}</span>" for lab, _ in rows) + "</div>")


def _hbar(label: str, parts: list[tuple[float, str]], right: str, tip: str) -> str:
    bars = "".join(f"<i style='width:{w:.1f}%;background:{c}'></i>" for w, c in parts if w > 0)
    return (f"<span class='nm'>{label}</span><div class='bar' data-tip='{escape(tip)}'>{bars}</div>"
            f"<span class='n'>{right}</span>")


def chart_days(roles: dict, now: datetime) -> str:
    rows = marks_by_day(roles, now)
    a_tot, s_tot = sum(r[1] for r in rows), sum(r[2] for r in rows)
    if not a_tot + s_tot:
        return _chart("What you marked each day", "Nothing marked in the last 30 days.", "", full=True)
    take = f"About {round((a_tot + s_tot) / len(rows))} marks a day: <b>{a_tot} applied</b> and {s_tot} skipped in 30 days."
    d, _, s = max(rows, key=lambda r: r[2])
    if s >= max(10, 3 * s_tot / len(rows)):
        take += f" Most skips in one day: {s}, on {d:%d %b}."
    mx = max(a + s for _, a, s in rows) or 1
    cols = "".join(f"<div class='c' data-tip='{d:%d %b}: {a} applied, {s} skipped'><i style='height:{a / mx * 100:.1f}%;"
                   f"background:var(--acc)'></i><i style='height:{s / mx * 100:.1f}%;background:var(--rest)'></i></div>"
                   for d, a, s in rows)
    ticks = "".join(f"<span>{d:%d %b}</span>" if i % 5 == 0 else "<span></span>" for i, (d, _, _) in enumerate(rows))
    body = f"<div class='cols' style='height:170px'>{cols}</div><div class='xax'>{ticks}</div>"
    return _chart("What you marked each day", take, body, full=True, legend="Skipped")


def chart_fit(roles: dict) -> str:
    rows = fit_rates(roles)
    if not rows:
        return _chart("How often you apply, by fit", "No marked role has a fit yet.", "")
    solid = [r for r in rows if r[2] >= 5]
    if len(solid) >= 2:
        hi, lo = solid[0], solid[-1]
        take = (f"You applied to <b>{_pct(hi[1], hi[2])}% of fit-{hi[0]} roles</b> and {_pct(lo[1], lo[2])}% of "
                f"fit-{lo[0]}. Every marked role.")
    else:
        take = "Every marked role, by the screener's fit."
    body = "".join(_hbar(f"Fit {f}", [(a / n * 100, "var(--acc)"), ((n - a) / n * 100, "var(--rest)")],
                         f"<b>{_pct(a, n)}%</b> of {n}", f"Fit {f}: applied to {a} of {n} marked")
                   for f, a, n in rows)
    return _chart("How often you apply, by fit", take, f"<div class='rows'>{body}</div>")


def chart_companies(roles: dict, now: datetime) -> str:
    total, rows = by_company(roles, now)
    if not rows:
        return _chart("Where the alerts come from", "No alerts in the last 30 days.", "")
    share = _pct(sum(n for _, n, _ in rows), total)
    take = f"{len(rows)} compan{'y' if len(rows) == 1 else 'ies'} sent {share}% of the {total} alerts in 30 days."
    big = [r for r in rows if r[1] >= 8]
    if big:
        b, n, a = min(big, key=lambda r: (r[2] / r[1], -r[1]))
        take += f" Lowest apply rate: <b>{escape(b)}</b>, {a} of {n}."
    mx = rows[0][1]
    body = "".join(_hbar(escape(b), [(a / mx * 100, "var(--acc)"), ((n - a) / mx * 100, "var(--rest)")],
                         f"<b>{a}</b> of {n}", f"{b}: {n} alerts, {a} applied") for b, n, a in rows)
    return _chart("Where the alerts come from", take, f"<div class='rows'>{body}</div>", legend="Not applied")


def chart_latency(roles: dict) -> str:
    lat = latencies(roles)
    if not lat:
        return _chart("Posting to alert", "No alerted role has a stated posting time yet.", "")
    fast = sum(v < 30 for v in lat)
    take = (f"<b>{fast} of {len(lat)}</b> roles with a stated posting time reached your phone within 30 minutes."
            + (f" {n} took over 12 hours." if (n := sum(v >= 720 for v in lat)) else ""))
    return _chart("Posting to alert", take, _hist(bins(lat, LAT_BINS), "roles"))


def chart_act(roles: dict) -> str:
    acts = act_times(roles)
    if not acts:
        return _chart("Alert to your mark", "Nothing marked yet.", "")
    take = (f"You marked <b>{_pct(sum(v < 30 for v in acts), len(acts))}% within 30 minutes</b>"
            + (f"; {n} waited more than 3 days." if (n := sum(v >= 4320 for v in acts)) else "."))
    return _chart("Alert to your mark", take, _hist(bins(acts, ACT_BINS), "marks"))


def chart_hours(seen: dict, now: datetime) -> str:
    grid = hour_grid(seen, now)
    total = sum(map(sum, grid))
    if not total:
        return _chart("When relevant roles appear", "No posting has passed the prefilter in the last 4 weeks.", "", full=True)
    d, h = max(((d, h) for d in range(7) for h in range(24)), key=lambda x: grid[x[0]][x[1]])
    weekend = sum(map(sum, grid[5:]))
    take = (f"{_n(total)} postings that passed the prefilter in the last 4 weeks, by the hour they were first seen (IST). "
            f"Busiest hour: <b>{WEEKDAYS[d]} {h:02d}:00</b>, with {grid[d][h]}. {_pct(weekend, total)}% at weekends.")
    nz = sorted(n for row in grid for n in row if n)
    cap = max(1, nz[int(0.9 * (len(nz) - 1))])

    def shade(n: int) -> str:
        return (f"color-mix(in srgb,var(--acc) {round(12 + 88 * min(n, cap) / cap)}%,transparent)" if n
                else "var(--head)")
    head = "<span></span>" + "".join(f"<span>{h:02d}</span>" if h % 3 == 0 else "<span></span>" for h in range(24))
    cells = "".join(f"<span>{WEEKDAYS[d]}</span>" + "".join(
        f"<i style='background:{shade(n)}' data-tip='{WEEKDAYS[d]} {h:02d}:00–{(h + 1) % 24:02d}:00: {n} "
        f"posting{'' if n == 1 else 's'}'></i>" for h, n in enumerate(grid[d])) for d in range(7))
    scale = ("<div class='scale'>Fewer" + "".join(f"<i style='background:{shade(round(cap * f))}'></i>"
                                                  for f in (0, .15, .35, .55, .75, 1))
             + f"More ({cap} or more an hour)</div>")
    return _chart("When relevant roles appear", take, f"<div class='heat'>{head}{cells}</div>{scale}", full=True)


def chart_skills(verdicts: dict, now: datetime) -> str:
    resume = screen.PRIVATE / "resume.md"
    text = resume.read_text(encoding="utf-8") if resume.exists() else ""
    n, rows = remind.skill_counts(verdicts, text, now, keep=("IN", "STRETCH"), top=14)
    title = "Skills this week's IN and STRETCH roles asked for"
    if not rows:
        return _chart(title, "No IN or STRETCH role screened in the last 7 days.", "", full=True)
    missing = [(s, k) for s, k, on in rows if not on]
    take = f"From {n} JD{'s' if n != 1 else ''}. " + (
        f"Your resume mentions {len(rows) - len(missing)} of the top {len(rows)}. Not on it: "
        + ", ".join(f"<b>{escape(s)}</b> ({k})" for s, k in missing) + "." if text and missing
        else f"Your resume mentions all of the top {len(rows)}." if text else "No resume found to compare.")
    mx = rows[0][1]
    body = "".join(_hbar(escape(s) + ("" if on or not text else "<em>not on resume</em>"),
                         [(k / mx * 100, "var(--acc)" if on or not text else "var(--red)")],
                         f"<b>{k}</b>", f"{s}: asked by {k} JD{'s' if k != 1 else ''}") for s, k, on in rows)
    return _chart(title, take, f"<div class='rows' style='max-width:760px'>{body}</div>", full=True)


def trends_section(led: dict, verdicts: dict, seen: dict, now: datetime) -> tuple[str, str]:
    roles = led["roles"]
    html = "<div class='charts'>" + "".join((
        chart_days(roles, now), chart_fit(roles), chart_companies(roles, now), chart_latency(roles),
        chart_act(roles), chart_hours(seen, now), chart_skills(verdicts, now))) + "</div>"
    return html, "last 30 days unless stated"


# ---------------------------------------------------------------- sections

# Gap markers, inline SVG in currentColor (coloured by CSS per theme): a cross for a requirement the
# resume lacks, a half-filled circle for one it partly meets. data-tip feeds the page's hover tip.
GAP_ICONS = {
    "miss": ("Missing from your resume",
             "<path d='M3.5 3.5l7 7M10.5 3.5l-7 7' fill='none' stroke='currentColor' stroke-width='2' "
             "stroke-linecap='round'/>"),
    "part": ("Partly on your resume",
             "<circle cx='7' cy='7' r='5.25' fill='none' stroke='currentColor' stroke-width='1.5'/>"
             "<path d='M7 1.75a5.25 5.25 0 0 0 0 10.5z' fill='currentColor'/>"),
}


def _gap_icon(kind: str) -> str:
    label, shape = GAP_ICONS[kind]
    return (f"<svg class='gi' viewBox='0 0 14 14' width='14' height='14' role='img' aria-label='{label}' "
            f"data-tip='{label}'>{shape}</svg>")


def _gaps(gaps: list[str]) -> str:
    items = []
    for g in gaps:
        part = g.lower().startswith("partial:")
        text = g.split(":", 1)[1].strip() if part else g
        kind = "part" if part else "miss"
        items.append(f"<li class='{kind}'>{_gap_icon(kind)}{escape(text)}</li>")
    return f"<ul class='gaps'>{''.join(items)}</ul>" if items else ""


def roles_section(led: dict, verdicts: dict, now: datetime) -> str:
    shown = [(k, e) for k, e in led["roles"].items() if e.get("status") == ledger.SHOWN]
    shown.sort(key=lambda r: (screen.rank(verdicts.get(r[0]) or (r[1] if r[1].get("verdict") else None)),
                              r[1].get("shown_at") or ""), reverse=True)
    if not shown:
        return '<p class="muted">Nothing waiting on you.</p>'
    rows = []
    for k, e in shown:
        v = verdicts.get(k, {})
        closes = _t(e.get("closes_at"))
        close = ""
        if closes:
            soon = closes - now <= timedelta(days=2)
            close = (f"<div class='closes{' urgent' if soon else ''}'>Closes {_ist(e['closes_at'])}"
                     + (" (closed?)" if closes < now else "") + "</div>")
        if e.get("closed_at"):
            close = f"<div class='closes urgent'>Closed early, seen {_ist(e['closed_at'])}</div>"
        verdict = e.get("verdict") or v.get("verdict")
        m = re.match(r"fit (\S+)/5(?: \((.*)\))?", screen.fit_text(v if v.get("verdict") else e))
        if verdict and m:
            vcell = (f"<div class='v {escape(verdict.lower())}'>{escape(verdict)}</div>"
                     f"<div class='fit'>{escape(m.group(1))}<small>/5</small></div>"
                     + (f"<div class='cov'>{escape(m.group(2))}</div>" if m.group(2) else ""))
        else:
            vcell = '<span class="muted">not screened</span>'
        facts = " · ".join(x for x in (
            f"<b>{escape(v['location'])}</b>" if v.get("location") else "",
            "experience " + escape(v["experience_asked"]) if v.get("experience_asked") else "") if x)
        detail = (f"<p class='why'>{escape(v.get('one_line', ''))}</p>" if v.get("one_line") else "") + _gaps(v.get("gaps") or [])
        if facts:
            detail += f"<div class='facts'>{facts}</div>"
        kit = _kit(e.get("board", ""), e.get("id", ""))
        links = "".join(x for x in (
            _link(e.get("apply_url"), "Apply"), _link(e.get("url"), "JD"),
            _link(f"kits/{quote(kit.name)}", "Kit") if kit else "") if x)
        meta = " · ".join(x for x in (escape(e.get("req") or e.get("id", "")), f"shown {_ist(e.get('shown_at'))}",
                                      f"posted {_ist(e['posted_at'])}" if e.get("posted_at") else "") if x)
        rows.append(f"""<tr id="{ledger.anchor(k)}" data-key="{escape(k)}">
<td><div class="co">{escape(e.get('board', ''))}</div><div class="title">{escape(e.get('title', '(title unknown: alerted from Actions)'))}</div>
<div class="meta">{meta}</div>{close}</td>
<td>{vcell}</td>
<td>{detail}</td>
<td class="links nowrap">{links}</td>
<td class="act"><span class="nowrap"><button class="go" data-s="applied">Applied</button> <button data-s="skipped">Skip</button></span>
<span class="pending"></span></td></tr>""")
    return ("<table><thead><tr><th style='width:25%'>Role</th><th style='width:12%'>Verdict</th><th>Fit notes</th>"
            "<th style='width:9%'>Links</th><th style='width:150px'>Mark</th></tr></thead><tbody>"
            + "".join(rows) + "</tbody></table>")


def _mark_note(e: dict) -> str:
    """'applied 21 Nov 15:30': what a notification tap shows for a role already marked."""
    return f"{e['status'].lower()} {_ist(e.get('marked_at'))}".strip()


def older_marks(led: dict, now: datetime) -> dict[str, str]:
    """Row anchor -> mark note for resolved roles not listed (marked over 30 days ago), so a tap on an old
    notification still says what happened to the role instead of finding nothing."""
    return {ledger.anchor(k): _mark_note(e) for k, e in led["roles"].items()
            if e.get("status") in ledger.RESOLVED
            and not ((t := _t(e.get("marked_at"))) and now - t <= RESOLVED_WINDOW)}


def resolved_section(led: dict, now: datetime) -> tuple[str, str]:
    rows = [(k, e) for k, e in led["roles"].items()
            if e.get("status") in ledger.RESOLVED and (t := _t(e.get("marked_at"))) and now - t <= RESOLVED_WINDOW]
    if not rows:
        return '<p class="muted">None in the last 30 days.</p>', "0"
    rows.sort(key=lambda r: r[1].get("marked_at", ""), reverse=True)
    by = Counter(e["status"] for _, e in rows)
    count = f"{len(rows)}: " + ", ".join(f"{by[s]} {s.lower()}" for s in sorted(by))
    out = []
    for k, e in rows:
        follow = f"follow-up sent {_ist(e['followed_up_at'])}" if e.get("followed_up_at") else ""
        out.append(f"""<tr id="{ledger.anchor(k)}" data-key="{escape(k)}" data-mark="{escape(_mark_note(e))}"><td><span class="co">{escape(e.get('board', ''))}</span> &nbsp;{escape(e.get('title', ''))}</td>
<td class="mark-{e['status'][0].lower()}">{e['status']}</td><td class="nowrap">{_ist(e.get('marked_at'))}</td>
<td class="muted small">{follow}</td><td class="nowrap">{_link(e.get('url'), 'JD')}</td>
<td class="act"><button data-s="shown">Undo</button> <span class="pending"></span></td></tr>""")
    return ("<table><thead><tr><th>Role</th><th style='width:110px'>Mark</th><th style='width:130px'>When</th>"
            "<th style='width:170px'></th><th style='width:50px'></th><th style='width:90px'></th></tr></thead><tbody>"
            + "".join(out) + "</tbody></table>"), count


def _last_state_commit() -> tuple[datetime | None, str]:
    try:
        r = subprocess.run(["git", "log", "-1", "--format=%cI%x09%s"], cwd=state.STATE_DIR, capture_output=True,
                           text=True, encoding="utf-8", timeout=10, creationflags=NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    if r.returncode or "\t" not in r.stdout:
        return None, ""
    when, subject = r.stdout.strip().split("\t", 1)
    runner = re.search(r"\((\w+)\)\s*$", subject)
    return datetime.fromisoformat(when), runner.group(1) if runner else subject


def _pass_log() -> tuple[list[str], Counter]:
    """Problem lines logged since the last pass header (the pass writing this page, when run by sync), and
    the Workday rows skipped for having no link, counted by board."""
    if not LOG.exists():
        return [], Counter()
    with LOG.open(encoding="utf-8", errors="replace") as f:
        lines = f.readlines()[-600:]
    start = max((i for i, ln in enumerate(lines) if ln.startswith("--- ")), default=0)
    probs, skipped = [], Counter()
    for ln in lines[start:]:
        if m := SKIPPED_ROW.match(ln):
            skipped[m.group(1).strip()] += 1
        elif PROBLEM.search(ln):
            probs.append(ln.rstrip())
    return probs[:30], skipped


def runner_section(now: datetime) -> tuple[str, str]:
    commit_at, runner = _last_state_commit()
    probs, skipped = _pass_log()
    ok_screen, why = screen.available()
    items = (
        "<dt>Last state commit</dt><dd>" + (f"{commit_at.astimezone(IST):%d %b %H:%M} IST by {escape(RUNNERS.get(runner, runner))} "
                                           f"<span class='muted'>· {_ago(commit_at, now)}; healthy passes commit nothing</span>"
                                           if commit_at else "<span class='muted'>unknown</span>") + "</dd>"
        f"<dt>Screening</dt><dd>{'On' if ok_screen else 'Off (' + escape(why) + ')'}</dd>")
    log = ""
    if probs:
        rows = []
        for ln in probs:
            m = re.match(r"(\S.*?)\s{2,}(.*)", ln)
            who, what = (m.group(1), m.group(2)) if m else ("", ln)
            rows.append(f"<tr><td>{escape(who)}</td><td>{escape(what)}</td></tr>")
        log = f"<table class='log'><tbody>{''.join(rows)}</tbody></table>"
    else:
        log = '<p class="muted">No problems logged this pass.</p>'
    if skipped:
        n = sum(skipped.values())
        log += (f'<p class="muted small">{n} Workday row{"" if n == 1 else "s"} skipped (no title or link yet): '
                + escape(", ".join(f"{b} {k}" for b, k in skipped.most_common())) + "</p>")
    return f"<dl>{items}</dl>{log}", f"{len(probs)} problem{'' if len(probs) == 1 else 's'} this pass"


def boards_section(seen: dict, health: dict, now: datetime) -> tuple[str, str]:
    cfg = yaml.safe_load((ROOT / "boards.yaml").read_text(encoding="utf-8"))["boards"]
    rows = []
    for b in cfg:
        name = b["name"]
        k = b.get("platform", "") if b.get("ats") == "custom" else b.get("ats", "")
        if k not in FETCHERS:
            rows.append((2, name, f"<tr class='dim'><td>{escape(name)}</td><td>{escape(k or 'unknown')}</td>"
                                  "<td>unknown · not watched</td><td colspan=6></td></tr>"))
            continue
        bs = seen.get("boards", {}).get(name, {})
        jobs = bs.get("jobs", {})
        h = health.get(name, {})
        if not h.get("ok", True):
            st = (f"<span class='bad'>Failing</span> <span class='muted'>{h.get('fails', 0)} passes since "
                  f"{_ist(h.get('failing_since'))}</span><div class='small muted'>{escape(h.get('error', ''))}</div>")
            rank = 0
        elif not bs:
            st, rank = "<span class='muted'>no state yet</span>", 1
        else:
            st, rank = "<span class='ok'>OK</span>", 3
        later = [e for e in jobs.values() if e.get("status") != "baseline"]
        recent = [e for e in later if (t := _t(e.get("first_seen"))) and now - t <= RECENT]
        c = Counter(e.get("status") for e in jobs.values())
        last_new = max((e["first_seen"] for e in later if e.get("first_seen")), default="")
        rows.append((rank, name, f"<tr><td>{escape(name)}</td><td class='muted'>{escape(k)}</td><td>{st}</td>"
                                 f"<td class='nowrap'>{_ist(bs.get('baseline_at'), True)}</td><td class='num'>{len(jobs)}</td>"
                                 f"<td class='num'>{len(recent) or ''}</td><td class='num'>{c['pending'] or ''}</td>"
                                 f"<td class='num'>{c['alerted'] or ''}</td><td class='nowrap'>{_ist(last_new) or '–'}</td></tr>"))
    rows.sort(key=lambda r: (r[0], r[1].lower()))
    n = Counter(r[0] for r in rows)
    count = " · ".join(x for x in (f"{len(rows) - n[2]} watched", f"{n[0]} failing" if n[0] else "",
                                   f"{n[2]} not watched" if n[2] else "") if x)
    return ("<table><thead><tr><th>Board</th><th>Source</th><th>Health</th><th>Tracked since</th><th class='num'>IDs</th>"
            "<th class='num'>New 7d</th><th class='num'>Pending</th><th class='num'>Alerted</th><th>Last new</th></tr></thead>"
            "<tbody>" + "".join(r[2] for r in rows) + "</tbody></table>"), count


def activity_section(seen: dict, now: datetime) -> tuple[str, str]:
    c: Counter = Counter()
    for bs in seen.get("boards", {}).values():
        for e in bs.get("jobs", {}).values():
            if e.get("status") != "baseline" and (t := _t(e.get("first_seen"))) and now - t <= RECENT:
                c[e.get("status")] += 1
    if not c:
        return '<p class="muted">No new postings in the last 7 days.</p>', "0 new"
    names = {"alerted": "alerted", "screened": "screened out", "filtered": "filtered", "jdcheck": "JD check waiting",
             "pending": "pending", "dead": "closed before alert", "repost": "repost"}
    figs = "".join(f"<div><b>{_n(c[s])}</b><span>{names[s]}</span></div>" for s in names if c[s])
    return f"<div class='figs'>{figs}</div>", f"{_n(sum(c.values()))} new"


def digest_section() -> tuple[str, str]:
    d = _load_json(screen.DIGEST, {"pending": [], "last_sent": ""})
    if not d.get("pending"):
        return f'<p class="muted">Nothing queued. Last digest sent: {escape(d.get("last_sent") or "never")}.</p>', "0"
    rows = "".join(f"<tr><td><span class='co'>{escape(x['board'])}</span> &nbsp;{_link(x.get('url'), x['title'])}</td>"
                   f"<td>{escape(screen.short_reason(x))}</td></tr>" for x in d["pending"])
    return (f"<p class='sub'>Sent as one push after 20:00 IST.</p><table><thead><tr><th style='width:46%'>Role</th>"
            f"<th>Why out</th></tr></thead><tbody>{rows}</tbody></table>", str(len(d["pending"])))


# ---------------------------------------------------------------- page

FONT = ('<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" '
        'crossorigin><link href="https://fonts.googleapis.com/css2?family=Archivo:wdth,wght@62..125,400..800&display=swap" '
        'rel="stylesheet">')

THEME = """<script>
const jwTheme = () => document.documentElement.dataset.theme = (h => h >= 19 || h < 7)(new Date().getHours()) ? 'night' : 'day';
jwTheme(); setInterval(jwTheme, 60000);
</script>"""

CSS = """
:root,[data-theme=day]{--bg1:#eef0f3;--bg2:#e0e3e8;--ink:#15171a;--mute:#5d636b;--line:rgba(20,24,30,.13);--head:rgba(20,24,30,.045);
 --side:rgba(255,255,255,.42);--on-bg:#15171a;--on-fg:#eef0f3;--hover:rgba(20,24,30,.05);--in:#1d6b38;--str:#8f5c00;--red:#c4122f;
 --link:#1d4ea8;--btn:rgba(255,255,255,.55);--acc:#2f5f93;--rest:rgba(20,24,30,.18);--tip:#15171a;--tipfg:#eef0f3}
[data-theme=night]{--bg1:#2f343c;--bg2:#23272e;--ink:#e4e6ea;--mute:#9aa1ab;--line:rgba(255,255,255,.10);--head:rgba(255,255,255,.035);
 --side:rgba(255,255,255,.035);--on-bg:#e4e6ea;--on-fg:#23272e;--hover:rgba(255,255,255,.04);--in:#79cf95;--str:#e2b562;--red:#ff7a8a;
 --link:#9dbcff;--btn:rgba(255,255,255,.05);--acc:#8db6e6;--rest:rgba(255,255,255,.16);--tip:#e4e6ea;--tipfg:#23272e}
*{box-sizing:border-box}
html{background:linear-gradient(170deg,var(--bg1) 0%,var(--bg2) 100%) fixed;min-height:100%}
body{margin:0;color:var(--ink);font:14.5px/1.5 Archivo,system-ui,sans-serif;font-variant-numeric:tabular-nums}
a{color:var(--link);text-decoration:none} a:hover{text-decoration:underline;text-underline-offset:2px}
h1,h2{font-stretch:115%;font-weight:800;letter-spacing:-.015em}
h1{font-size:30px;margin:0 0 2px;line-height:1.1}
h2{font-size:21px;margin:40px 0 10px;padding-bottom:6px;border-bottom:2px solid var(--ink);line-height:1.2}
h2 .count{color:var(--mute);font-weight:500;font-stretch:100%;font-size:16px;letter-spacing:0}
.muted{color:var(--mute)} .small{font-size:12.5px} .nowrap{white-space:nowrap}
main{max-width:1480px;margin:0 auto;padding:26px 28px 80px 236px}
section{scroll-margin-top:12px}
.sub{color:var(--mute);margin:0 0 6px}
#side{position:fixed;top:0;left:0;bottom:0;width:204px;padding:24px 12px;background:var(--side);border-right:1px solid var(--line);display:flex;flex-direction:column;gap:2px;overflow-y:auto}
#side a{display:flex;justify-content:space-between;gap:8px;padding:8px 12px;color:var(--ink);font-weight:600;text-decoration:none}
#side a:hover{background:var(--hover)}
#side a.on{background:var(--on-bg);color:var(--on-fg)} #side a.on .count{color:inherit;opacity:.75}
#side a.top{font-stretch:115%;font-weight:800;font-size:19px;margin-bottom:14px}
#side .count{color:var(--mute);font-weight:600} #side .count.red{color:var(--red)}
#menu,#scrim{display:none} @media (max-width:900px){#scrim{display:block}}
#stale{display:none;margin:14px 0 0;padding:10px 14px;border-left:5px solid var(--red);background:var(--head);color:var(--red);font-weight:700}
#rolenote{display:none;margin:14px 0 0;padding:10px 14px;border-left:5px solid var(--acc);background:var(--head);font-weight:600}
tr[id]{scroll-margin:64px 0 0}
@keyframes flash{from{background:color-mix(in srgb,var(--acc) 26%,transparent)}to{background:transparent}}
tr.flash td{animation:flash 2.6s ease-out}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;vertical-align:top;padding:12px 14px 12px 0;border-bottom:1px solid var(--line)}
th{font-size:12.5px;font-weight:700;color:var(--mute);padding-top:6px;padding-bottom:8px}
tbody tr:hover td{background:var(--hover)}
td.num,th.num{text-align:right}
tr.dim td{color:var(--mute)}
.co{font-stretch:115%;font-weight:800;font-size:14.5px}
.title{font-weight:600;font-size:15.5px;line-height:1.35;margin-top:1px}
.meta{font-size:12.5px;color:var(--mute);margin-top:5px}
.closes{font-weight:600;font-size:13px;margin-top:5px;color:var(--mute)} .closes.urgent{font-weight:700;color:var(--red)}
.v{font-stretch:115%;font-weight:800;font-size:13px;letter-spacing:.04em}
.v.in{color:var(--in)} .v.stretch{color:var(--str)} .v.out{color:var(--red)}
.fit{font-stretch:115%;font-weight:800;font-size:24px;line-height:1.05;margin-top:2px}
.fit small{font-size:14px;color:var(--mute);font-weight:600}
.cov{font-size:12.5px;color:var(--mute);margin-top:4px;line-height:1.35}
.why{margin:0 0 6px}
.gaps{margin:0;padding:0;list-style:none;font-size:13.5px}
.gaps li{padding-left:20px;position:relative}
.gaps .gi{position:absolute;left:0;top:calc(.75em - 7px);width:14px;height:14px;display:block}
.gaps li.miss .gi{color:var(--red)} .gaps li.part .gi{color:var(--str)}
.facts{font-size:13px;color:var(--mute);margin-top:6px} .facts b{color:var(--ink);font-weight:600}
.links a{font-weight:700;margin-right:12px}
button{font:700 13px Archivo,system-ui,sans-serif;color:var(--ink);background:var(--btn);border:1.5px solid var(--ink);padding:6px 12px;cursor:pointer;border-radius:0}
button:hover{background:var(--hover)}
button.go{background:var(--ink);color:var(--bg1)} button.go:hover{opacity:.88}
button:disabled{opacity:.35;cursor:default}
tr.marked td{opacity:.5}
.pending{display:block;font-size:12.5px;color:var(--mute);margin-top:6px}
.pending.fail{color:var(--red);font-weight:700}
.pending.fail span{display:block;color:var(--ink);font-weight:500;user-select:all;word-break:break-all;margin-top:2px}
.mark-a{font-stretch:115%;font-weight:800;color:var(--in);font-size:13px;letter-spacing:.04em}
.mark-s{font-stretch:115%;font-weight:800;color:var(--mute);font-size:13px;letter-spacing:.04em}
.ok{font-weight:700;color:var(--in)} .bad{font-weight:700;color:var(--red)}
.figs{display:flex;flex-wrap:wrap;gap:0 44px;margin-top:4px}
.figs b{display:block;font-stretch:115%;font-weight:800;font-size:30px;line-height:1.15;font-variant-numeric:proportional-nums}
.figs span{color:var(--mute);font-size:13.5px}
dl{display:grid;grid-template-columns:170px 1fr;margin:0}
dt,dd{margin:0;padding:8px 0;border-bottom:1px solid var(--line)} dt{color:var(--mute)}
.log{margin-top:14px} .log td{padding:7px 14px 7px 0;font-size:13.5px}
.log td:first-child{font-weight:700;color:var(--red);white-space:nowrap;width:1%}
.tiles{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));margin:22px 0 0;border-top:2px solid var(--ink)}
.tile{padding:12px 18px 12px 0;border-right:1px solid var(--line);margin-right:18px}
.tile:last-child{border-right:0;margin-right:0}
.tile .lab{font-size:13px;font-weight:600;color:var(--mute)}
.tile .val{font-stretch:115%;font-weight:800;font-size:34px;line-height:1.1;margin:4px 0 2px;font-variant-numeric:proportional-nums;letter-spacing:-.02em}
.tile .val small{font-size:17px;font-weight:700;color:var(--mute);letter-spacing:0;margin-left:3px}
.tile .val.red{color:var(--red)}
.tile .ctx{font-size:12.5px;color:var(--mute);line-height:1.35}
.charts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:0 48px}
.chart{padding:18px 0 26px;border-bottom:1px solid var(--line)}
.chart.full{grid-column:1/-1}
.chart h3{font-stretch:115%;font-weight:800;font-size:16px;margin:0;letter-spacing:-.01em}
.chart .take{margin:3px 0 14px;color:var(--mute);font-size:13.5px;max-width:75ch}
.chart .take b{color:var(--ink);font-weight:600}
.legend{display:flex;gap:18px;font-size:12.5px;color:var(--mute);margin:-6px 0 10px}
.legend i{display:inline-block;width:10px;height:10px;margin-right:6px;vertical-align:-1px}
.cols{display:flex;align-items:flex-end;gap:2px;height:150px;border-bottom:1px solid var(--line)}
.cols .c{flex:1;display:flex;flex-direction:column-reverse;gap:2px;height:100%;position:relative}
.cols .c>i{display:block} .cols .c:hover>i{filter:brightness(1.15)}
.xax{display:flex;gap:2px;font-size:11.5px;color:var(--mute);margin-top:5px}
.xax span{flex:1;text-align:center;white-space:nowrap}
.hist{margin-top:24px;height:140px}
.hist .c{justify-content:flex-start}
.hist .c .v{position:absolute;left:0;right:0;text-align:center;font-size:12px;font-weight:700;color:var(--ink)}
.rows{display:grid;grid-template-columns:auto minmax(0,1fr) auto;gap:5px 12px;align-items:center;font-size:13.5px}
.rows .bar{display:flex;gap:2px;height:14px} .rows .bar i{display:block;height:100%}
.rows .n{color:var(--mute);font-size:12.5px;text-align:right;white-space:nowrap} .rows .n b{color:var(--ink)}
.rows .nm{white-space:nowrap}
.rows .nm em{font-style:normal;color:var(--red);font-weight:700;font-size:12px;margin-left:6px}
.heat{display:grid;grid-template-columns:34px repeat(24,minmax(0,1fr));gap:2px;font-size:11.5px;color:var(--mute)}
.heat i{display:block;aspect-ratio:1.5;min-height:14px} .heat span{align-self:center}
.scale{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--mute);margin-top:10px}
.scale i{width:22px;height:10px;display:inline-block}
#tip{position:fixed;pointer-events:none;background:var(--tip);color:var(--tipfg);font-size:12.5px;padding:6px 9px;display:none;z-index:9;max-width:280px;line-height:1.35}
@media (max-width:1200px){.tiles{grid-template-columns:repeat(3,minmax(0,1fr))}.tile:nth-child(3){border-right:0}}
@media (max-width:900px){main{padding:14px 14px 84px}
 section{scroll-margin-top:14px}
 #side{width:min(78vw,280px);padding:20px 12px;background:var(--bg1);z-index:8;transform:translateX(-100%);transition:transform .22s ease;
  box-shadow:none;padding-bottom:calc(20px + env(safe-area-inset-bottom))}
 body.nav #side{transform:none;box-shadow:4px 0 24px rgba(0,0,0,.25)}
 #side a{padding:13px 12px;font-size:16px}
 #menu{display:flex;position:fixed;left:16px;bottom:calc(16px + env(safe-area-inset-bottom));z-index:7;width:52px;height:52px;align-items:center;
  justify-content:center;border:0;border-radius:50%;background:var(--on-bg);color:var(--on-fg);font-size:22px;box-shadow:0 2px 10px rgba(0,0,0,.3);cursor:pointer}
 #menu .dot{position:absolute;top:8px;right:8px;width:10px;height:10px;border-radius:50%;background:var(--red)}
 #scrim{position:fixed;inset:0;z-index:7;background:rgba(0,0,0,.35);opacity:0;pointer-events:none;transition:opacity .22s}
 body.nav #scrim{opacity:1;pointer-events:auto} body.nav #menu{display:none}
 table{display:block;overflow-x:auto} td{min-width:110px}
 .charts{grid-template-columns:minmax(0,1fr)} .tiles{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (max-width:600px){
 #act table,#resolved table{display:block;overflow:visible}
 #act thead,#resolved thead{display:none}
 #act tbody,#resolved tbody{display:block}
 #act tr,#resolved tr{display:block;padding:16px 0;border-bottom:1px solid var(--line)}
 #act td,#resolved td{display:block;min-width:0;width:auto;padding:0;border:0;background:none}
 #act td:nth-child(2){display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 12px;margin-top:10px}
 #act .fit{margin-top:0} #act .cov{margin-top:0}
 #act td:nth-child(3){margin-top:8px}
 #act td.links,#resolved td:nth-child(5){display:flex;gap:8px;margin-top:12px}
 #act td.links a,#resolved td:nth-child(5) a{flex:1;display:flex;align-items:center;justify-content:center;min-height:44px;margin:0;
  border:1.5px solid var(--line);background:var(--btn);font-size:15px}
 #act td.act{margin-top:8px} #act td.act .nowrap{display:flex;gap:8px}
 #act td.act button,#resolved td.act button{flex:1;min-height:44px;font-size:15px}
 #resolved tr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:6px 12px;align-items:baseline}
 #resolved td:first-child,#resolved td:nth-child(4){grid-column:1/-1}
 #resolved td:empty{display:none}
 #resolved td:nth-child(5),#resolved td.act{margin-top:6px;align-self:start}
 #resolved td.act{display:flex;flex-wrap:wrap;gap:4px 8px}
 #resolved td.act .pending{flex-basis:100%;margin-top:0}
 tr.flash{animation:flash 2.6s ease-out} tr.flash td{animation:none}}
"""

# Home-screen and tab icons (detector/icons, served by detector/web.py). No manifest: a Chrome
# "Add to home screen" shortcut is enough, and a manifest would turn it into an install.
ICONS = ('<link rel="icon" type="image/png" sizes="192x192" href="icon-192.png">'
         '<link rel="icon" type="image/png" sizes="512x512" href="icon-512.png">'
         '<link rel="apple-touch-icon" href="icon-180.png"><meta name="theme-color" content="#23272e">')

JS = """
const label = s => ({applied: 'Applied', skipped: 'Skipped', shown: 'Undone'})[s] || s;
document.querySelectorAll('tr[data-key]').forEach(tr => {
  const buttons = tr.querySelectorAll('button'), p = tr.querySelector('.pending');
  buttons.forEach(b => b.onclick = async () => {
    const s = b.dataset.s, k = tr.dataset.key;
    buttons.forEach(x => x.disabled = true);
    try {
      const r = await fetch('mark', {method: 'POST', body: `${s} ${k}`, headers: {'X-Jobwatch': '1'}});
      if (!r.ok) throw new Error('HTTP ' + r.status);
      tr.classList.add('marked');
      p.className = 'pending';
      p.textContent = label(s);
    } catch (e) {
      buttons.forEach(x => x.disabled = false);
      p.className = 'pending fail';
      p.textContent = `Not saved (${e.message}).`;
    }
  });
});
function focusRole() {
  // a notification tap opens <dashboard>#<anchor>: bring that role's row into view and flash it
  const id = decodeURIComponent(location.hash.slice(1)), note = document.getElementById('rolenote');
  if (!id.startsWith('r-')) return;
  const tr = document.getElementById(id);
  note.style.display = 'none';
  if (tr) {
    tr.scrollIntoView({block: 'start'});  // scroll-margin keeps it clear of the phone's top bar
    tr.classList.remove('flash'); void tr.offsetWidth; tr.classList.add('flash');
    setTimeout(() => tr.classList.remove('flash'), 2600);
    if (tr.dataset.mark) {
      const p = tr.querySelector('.pending');
      p.className = 'pending'; p.textContent = `Already marked: ${tr.dataset.mark}.`;
    }
  } else {
    note.textContent = OLDER_MARKS[id]
      ? `That role was already marked (${OLDER_MARKS[id]}), over 30 days ago, so it is not listed.`
      : 'That role is not on this page. If its alert just arrived, reload in a minute; alerts sent from GitHub Actions never reach the ledger.';
    note.style.display = 'block';
    scrollTo(0, 0);  // the note sits at the top; the page may already be scrolled (another tap, same tab)
  }
  history.replaceState(null, '', location.pathname + location.search);  // the 2-min reload keeps your place
}
addEventListener('hashchange', focusRole); focusRole();
const tip = document.getElementById('tip');
document.addEventListener('mousemove', e => {
  const t = e.target.closest('[data-tip]');
  if (!t) { tip.style.display = 'none'; return; }
  tip.textContent = t.dataset.tip; tip.style.display = 'block';
  tip.style.left = Math.min(e.clientX + 14, innerWidth - 290) + 'px'; tip.style.top = (e.clientY + 14) + 'px';
});
function age() {
  const m = Math.floor((Date.now() - GENERATED) / 60000);
  document.getElementById('age').textContent = `· ${m} min ago`;
  const st = document.getElementById('stale');
  st.style.display = m > STALE ? 'block' : 'none';
  st.textContent = `No pass for ${m} min. Check private/logs/sync.log on the server.`;
}
age(); setInterval(age, 30000);
const navLinks = [...document.querySelectorAll('#side a[href^="#"]:not(.top)')];
function onSection() {
  let cur = navLinks[0];
  for (const a of navLinks) if (document.querySelector(a.getAttribute('href')).getBoundingClientRect().top < 90) cur = a;
  if (innerHeight + scrollY >= document.body.scrollHeight - 2) cur = navLinks[navLinks.length - 1];
  navLinks.forEach(a => a.classList.toggle('on', a === cur));
}
addEventListener('scroll', onSection, {passive: true}); onSection();
// Narrow screens: the sidebar is a drawer, opened by the menu button or a swipe right, closed by a swipe left,
// the scrim, Escape or picking a section.
const narrow = matchMedia('(max-width:900px)');
function nav(open) { document.body.classList.toggle('nav', open); document.getElementById('menu').setAttribute('aria-expanded', open); }
document.getElementById('menu').addEventListener('click', () => nav(true));
document.getElementById('scrim').addEventListener('click', () => nav(false));
document.querySelectorAll('#side a').forEach(a => a.addEventListener('click', () => nav(false)));
addEventListener('keydown', e => { if (e.key === 'Escape') nav(false); });
let t0 = null;
function scrollsSideways(el) {
  for (; el && el !== document.body; el = el.parentElement) if (el.scrollWidth > el.clientWidth + 1 && getComputedStyle(el).overflowX !== 'visible') return true;
  return false;
}
addEventListener('touchstart', e => {
  const t = e.touches[0];
  t0 = e.touches.length === 1 && narrow.matches && !scrollsSideways(e.target) ? {x: t.clientX, y: t.clientY} : null;
}, {passive: true});
addEventListener('touchend', e => {
  if (!t0) return;
  const t = e.changedTouches[0], dx = t.clientX - t0.x, dy = Math.abs(t.clientY - t0.y);
  t0 = null;
  if (Math.abs(dx) < 70 || dy > Math.abs(dx) / 2) return;
  const open = document.body.classList.contains('nav');
  if (dx > 0 && !open) nav(true); else if (dx < 0 && open) nav(false);
}, {passive: true});
setTimeout(() => location.reload(), 120000);
"""


def _h2(title: str, section: tuple[str, str], sid: str) -> str:
    """Heading with the section's count, then the section, wrapped so the sidebar can link to it."""
    html, count = section
    return (f"<section id='{sid}'><h2>{escape(title, quote=False)} "
            f"<span class='count'>({escape(count, quote=False)})</span></h2>{html}</section>")


def _sidebar(items: list[tuple[str, str, str, bool]]) -> str:
    """Section links (id, label, count, alarm), fixed at the left; on narrow screens a drawer behind a menu button."""
    links = "".join(f"<a href='#{sid}'>{escape(label, quote=False)}"
                    f"<span class='count{' red' if red else ''}'>{escape(count, quote=False)}</span></a>"
                    for sid, label, count, red in items)
    dot = "<span class='dot'></span>" if any(red for *_, red in items) else ""
    return (f"<nav id='side'><a class='top' href='#'>jobwatch</a>{links}</nav><div id='scrim'></div>"
            f"<button id='menu' type='button' aria-label='Sections' aria-controls='side' aria-expanded='false'>&#9776;{dot}</button>")


def build(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    led = ledger.load()
    verdicts = screen.load_verdicts()
    seen, health = state.load_seen(), state.load_health()
    n_shown = sum(e.get("status") == ledger.SHOWN for e in led["roles"].values())
    marks = json.dumps(older_marks(led, now), sort_keys=True).replace("</", "<\\/")
    consts = f"const GENERATED={int(now.timestamp() * 1000)}, STALE={STALE_MIN}, OLDER_MARKS={marks};"
    runner = runner_section(now)
    sections = [
        ("act", "To act on", "To act on", (roles_section(led, verdicts, now), str(n_shown)), n_shown > 0),
        ("trends", "Trends", "Trends", trends_section(led, verdicts, seen, now), False),
        ("runner", "Runner", "Runner", runner, not runner[1].startswith("0 ")),
        ("recent", "Last 7 days", "Last 7 days", activity_section(seen, now), False),
        ("digest", "Screened out, queued for tonight's digest", "Tonight's digest", digest_section(), False),
        ("resolved", "Resolved, last 30 days", "Resolved", resolved_section(led, now), False),
        ("boards", "Boards", "Boards", boards_section(seen, health, now), False),
    ]
    nav = _sidebar([(sid, short, re.match(r"[\d,]*", sec[1]).group(), red) for sid, _, short, sec, red in sections])
    body = "\n".join(_h2(title, sec, sid) for sid, title, _, sec, _ in sections)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>jobwatch ({n_shown} to act on)</title>{ICONS}{FONT}{THEME}<style>{CSS}</style></head><body>
{nav}
<main>
<h1>jobwatch</h1>
<p class="sub">Written {now.astimezone(IST):%d %b %H:%M} IST <span id="age"></span></p>
<div id="stale"></div>
<div id="rolenote" role="status"></div>
{tiles(led, verdicts, now)}
{body}
</main>
<div id="tip"></div>
<script>{consts}{JS}</script>
</body></html>
"""


def write(now: datetime | None = None) -> Path:
    with ledger.locked(OUT.with_name(".status.lock")):  # build inside it, so a stale page never lands last
        tmp = OUT.with_name(".status.html.tmp")
        tmp.write_text(build(now), encoding="utf-8")
        tmp.replace(OUT)
    return OUT


def rewrite() -> Path:
    """Rebuild after a click, keeping the last pass's time so the no-pass warning still works."""
    m = re.search(r"const GENERATED=(\d+)", OUT.read_text(encoding="utf-8")) if OUT.exists() else None
    return write(datetime.fromtimestamp(int(m.group(1)) / 1000, timezone.utc) if m else None)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    from detector.run import load_env
    load_env()
    print(write().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
