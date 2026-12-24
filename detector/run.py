"""Detector pass: fetch -> diff against every ID ever seen -> prefilter -> liveness -> push -> save state.

Usage:
  uv run python -m detector.run                 # live: pushes via ntfy (needs NTFY_TOPIC), writes state/
  uv run python -m detector.run --dry-run       # prints pushes, writes nothing
  uv run python -m detector.run --board Sarvam  # limit to one board (repeatable)

A board with no state yet is baselined: its current postings are recorded without alerting, so the
first run does not flood the phone. Use the on-demand sweep (later milestone) for existing postings.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

from urllib.parse import urlsplit
from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException
import yaml

from detector import jd, ledger, notify, outcomes, screen, state
from detector.prefilter import Prefilter
from detector.sources import FETCHERS, Job, client, detail_hooks, enrich_smartrecruiters_urls

ROOT = Path(__file__).resolve().parent.parent
CLOSED_URL = ("error=true", "/404", "job-not-found", "jobnotfound")  # closed jobs redirect here
APPLY_ENTRY = ("/oneclick-ui/",)  # ATS application entry paths that refuse non-browser clients
SIGNIN_APPLY_HOSTS = ("account.amazon.jobs",)  # apply links that always go to a sign-in (see live())
SCREEN_WORKERS = 4     # parallel Claude calls per pass
FULL_SWEEP_EVERY = 12  # 5-min slots; each incremental board (Workday, Amazon, Eightfold) is read in full once per 12, staggered so ~1/12 of boards per pass
CLOSED_TEXT = ("this job is no longer", "position has been filled", "no longer accepting applications",
               "job you are looking for is no longer")
# A pass where nearly every board fails is this machine's network, not the boards (2026-12-08: DNS down on
# the laptop for ~20 min, every board "getaddrinfo failed"). Such a pass changes no state: no failure
# counts, no liveness tries (3 failed tries mark a pending posting dead), no alerts.
OFFLINE_MIN_BOARDS = 10
OFFLINE_SHARE = 0.9
# Checked before the boards: an offline pass that tries every board takes ~20 min of timeouts (2026-12-08/09,
# a night of spotty internet), so the next pass, which might find the network back, starts that much later.
PROBE_URLS = ("https://ntfy.sh", "https://github.com")


def brief(e: Exception) -> str:
    """The error without curl's boilerplate, so truncated messages keep the part that says what happened."""
    return re.sub(r"^Failed to perform, |\s*See https://curl\.se/\S+ first for more details\.", "", str(e))


def online() -> tuple[bool, str]:
    """Whether this machine reaches the internet: any probe URL answering at all (any HTTP status)."""
    import os
    urls = [os.environ.get("NTFY_SERVER", "").rstrip("/") or PROBE_URLS[0], *PROBE_URLS[1:]]
    errors = []
    for url in urls:
        try:
            requests.head(url, timeout=8, allow_redirects=False)
            return True, url
        except RequestException as e:
            errors.append(f"{urlsplit(url).hostname}: {type(e).__name__}: {brief(e)[:60]}")
    return False, "; ".join(errors)


def health_pushes(down: list[tuple[str, str, int, str]], back: list[tuple[str, str, int]]) -> list[tuple[str, str, list[str], list[str]]]:
    """(title, body, tags, boards) for this pass's board-health changes. `down`: (board, platform, fails, error) for
    boards that reached the alert threshold this pass; `back`: (board, platform, fails) for boards reachable
    again. Boards on one platform failing with the same error (URLs aside: each names its own host) get one
    push, as do boards coming back together, so a platform outage (Workday, 2026-11-28: 41 boards) is one
    alert, not one per board."""
    out: list[tuple[str, str, list[str], list[str]]] = []
    groups: dict[tuple[str, str], list[tuple[str, int, str]]] = {}
    for name, platform, fails, err in down:
        # URLs, curl's host names and its elapsed times differ per board in one outage
        key = re.sub(r"\s*(\bfrom\s+)?\bhttps?://\S+", "", err)
        key = re.sub(r"(resolve host:|connect to) \S+|\d+ (ms|milliseconds)\b", r"\1", key)
        groups.setdefault((platform, key), []).append((name, fails, err))
    for (platform, err), xs in groups.items():
        if len(xs) == 1:
            name, fails, full = xs[0]
            out.append((f"jobwatch: {name} unreachable", f"{fails} runs failed. Status unknown.\n{full}", ["warning"], [name]))
        else:
            names = ", ".join(n for n, _, _ in xs)
            out.append((f"jobwatch: {platform.capitalize()} unreachable ({len(xs)} boards)",
                        f"{xs[0][1]} runs failed. Status unknown.\n{err}\n{names}", ["warning"], [n for n, _, _ in xs]))
    by_platform: dict[str, list[tuple[str, int]]] = {}
    for name, platform, fails in back:
        by_platform.setdefault(platform, []).append((name, fails))
    for platform, xs in by_platform.items():
        if len(xs) == 1:
            out.append((f"jobwatch: {xs[0][0]} back", f"Reachable again after {xs[0][1]} failed runs.", [], [xs[0][0]]))
        else:
            out.append((f"jobwatch: {platform.capitalize()} back ({len(xs)} boards)",
                        "Reachable again: " + ", ".join(n for n, _ in xs), [], [n for n, _ in xs]))
    return out


def kind(b: dict) -> str:
    """Fetcher key: the ATS, or for custom-JSON boards the platform (amazon, eightfold, jibe, ...)."""
    return b.get("platform", "") if b.get("ats") == "custom" else b.get("ats", "")


def load_boards(names: list[str] | None) -> list[dict]:
    boards = yaml.safe_load((ROOT / "boards.yaml").read_text(encoding="utf-8"))["boards"]
    boards = [b for b in boards if kind(b) in FETCHERS]
    return [b for b in boards if b["name"] in names] if names else boards


def live(c: requests.Session, url: str) -> tuple[bool, str]:
    """The page loads (2xx after redirects) and doesn't land on a closed/404 page."""
    host = urlsplit(url).hostname if url else ""
    if host in SIGNIN_APPLY_HOSTS:
        # The apply link sends every job, open or not, through a long SSO redirect chain that drops
        # non-browser clients. Only the first hop says anything: it answers (2xx/3xx) at the entry page.
        try:
            r = c.get(url, allow_redirects=False)
        except RequestException as e:
            return False, f"{type(e).__name__}"
        if r.status_code < 400:
            return True, f"apply link answers ({r.status_code}) and leads to the {host} sign-in"
        return False, f"HTTP {r.status_code}"
    try:
        r = c.get(url)
    except RequestException as e:
        return False, f"{type(e).__name__}"
    final = str(r.url).lower()
    if r.status_code in (401, 403) and any(p in final for p in APPLY_ENTRY):
        return True, f"redirected to application entry page (bot-protected, HTTP {r.status_code})"
    if r.status_code >= 400:
        return False, f"HTTP {r.status_code}"
    head = r.text[:20000].lower() if "html" in r.headers.get("content-type", "") else ""
    for m in CLOSED_URL:
        if m in final:
            return False, f"redirected to closed page ({m})"
    for m in CLOSED_TEXT:
        if m in head:
            return False, f"page says {m!r}"
    return True, "ok"


# A board this well populated that suddenly lists nothing has moved or broken, so it is reported as failing
# (Atlassian's feed emptied with the iCIMS outage and ServiceNow left SmartRecruiters, both read as healthy).
EMPTY_SUSPECT = 20

# curl_cffi exception names for a request that got no HTTP answer (iCIMS was down from 2026-12-17 for days).
NO_ANSWER = re.compile(r"\b(Timeout|ConnectTimeout|ReadTimeout|ConnectionError|DNSError|SSLError|CertificateVerifyError)\b")


def blocked(why: str) -> bool:
    """A bot challenge, a site that never answers (timeout, DNS, TLS) or an outage page says nothing about
    the posting, so it never counts as a failed try. An HTTP error status still counts."""
    return "Cloudflare bot challenge" in why or "outage page" in why or bool(NO_ANSWER.search(why))


def liveness(c: requests.Session, job: Job) -> tuple[bool, str]:
    if job.check_urls and "smartrecruiters" in job.check_urls[0]:
        enrich_smartrecruiters_urls(c, job)
    for label, url in [("api", u) for u in job.check_urls] + [("JD", job.url), ("apply", job.apply_url)]:
        ok, why = live(c, url)
        if not ok:
            return False, f"{label} {why}"
    return True, "JD and apply pages load"


def format_alert(job: Job, first_seen: str, why: str, verdict: dict | None = None,
                 note: str = "Screening pending.") -> tuple[str, str]:
    title = f"{job.board}: {job.title}"
    when = (f"Posted {notify.ist(job.posted_at)} (per ATS)" if job.posted_at
            else f"First seen {notify.ist(first_seen)} (posting date not stated)")
    if job.closes_at:
        when += f". Closes {notify.ist(job.closes_at)}"
    if verdict:
        clip = lambda g: g if len(g) <= 100 else g[:97].rstrip() + "..."  # full gaps are in the kit
        gaps = "; ".join(clip(g) for g in verdict["gaps"][:3]) or "none named"
        body = (f"{verdict['verdict']} · {screen.fit_text(verdict)} · {verdict['location']}\n"
                f"{verdict['one_line']}\nGaps: {gaps}\nAsks: {verdict['experience_asked']}\n{when}")
        return f"{verdict['verdict']} {title}", body
    loc = "; ".join(l for l in job.locations if l) or "location unknown"
    body = f"{loc}\n{when}\nPrefilter: {why}. {note}"
    return title, body


def retry_why(pf: Prefilter, job: Job, entry: dict) -> str:
    if entry.get("via") == "jd":
        return f"title missed, JD keyword score {entry.get('jd_score', '?')}"
    return pf.check(job)[1]


def jd_pass(c: requests.Session, pf: Prefilter, cfg: dict, seen: dict, queue: list[Job], ats_of: dict[str, str],
            enriched: set[str]) -> list[tuple[Job, str, str]]:
    """Read the JD of each title miss (status jdcheck) and send it on when its keyword score reaches the
    threshold. At most jd_max_per_pass per pass; the rest stay jdcheck. A JD that cannot be read is retried
    like liveness and then recorded as filtered with jd unknown (logged, never a guess)."""
    out = []
    for n, job in enumerate(queue):
        entry = seen["boards"][job.board]["jobs"][job.id]
        if n >= pf.jd_max_per_pass:
            print(f"  jd-check deferred to the next pass: {len(queue) - n} posting(s)")
            break
        hooks = detail_hooks(ats_of.get(job.board, ""))
        text, src = "", ""
        try:
            if hooks:
                hooks[0](c, job)
                enriched.add(f"{job.board}:{job.id}")
                if job.req_id:
                    entry["req"] = job.req_id
                if not pf.jd_eligible(job):  # the detail filled in locations (Workday "N Locations" rows)
                    entry["status"] = "filtered"
                    continue
            text, src = jd.get(c, job)
        except Exception as e:
            src = f"unknown ({type(e).__name__}: {str(e)[:80]})"
        if not text and blocked(src):
            print(f"  jd-check: blocked for {job.board} {job.id} {job.title!r}: {src} (retried next pass, not counted)")
            continue
        if not text:
            entry["tries"] = entry.get("tries", 0) + 1
            print(f"  jd-check: JD unreadable for {job.board} {job.id} {job.title!r}: {src} (try {entry['tries']})")
            if entry["tries"] >= cfg["max_liveness_tries"]:
                entry["status"], entry["jd_score"] = "filtered", "unknown"
                entry.pop("tries", None)
            continue
        score, hits = pf.jd_score(text)
        entry["jd_score"] = score
        if score >= pf.jd_threshold:
            entry.update(status="pending", via="jd")
            entry.pop("tries", None)
            why = f"title missed, JD names {', '.join(hits[:5])} (score {score})"
            print(f"  jd-check passed: {job.board} {job.id} {job.title!r}: {why}")
            out.append((job, why, entry["first_seen"]))
        else:
            entry["status"] = "filtered"
            entry.pop("tries", None)
    return out


def run(names: list[str] | None, dry_run: bool, screen_roles: bool | None = None) -> int:
    """screen_roles: judge each live hit with Claude before alerting (laptop; default from JOBWATCH_SCREEN)."""
    import os
    if screen_roles is None:
        screen_roles = os.environ.get("JOBWATCH_SCREEN") == "1"
    pf = Prefilter.load()
    cfg = yaml.safe_load((Path(__file__).with_name("config.yaml")).read_text(encoding="utf-8"))
    seen, health = state.load_seen(), state.load_health()
    ts = state.now_iso()
    alerts: list[tuple[Job, str, str]] = []
    jd_queue: list[Job] = []  # title misses whose JD gets a keyword read (status jdcheck)
    pass_no = int(time.time() // 300)  # a 5-min slot number: rotates Workday full sweeps across boards
    ats_of: dict[str, str] = {}
    went_down: list[tuple[str, str, int, str]] = []  # boards reaching the failure-alert threshold this pass
    came_back: list[tuple[str, str, int]] = []        # alerted boards reachable again this pass
    attempted = failed = 0
    up, why = online()
    if not up:
        print(f"offline: no internet ({why}); pass skipped, no state written")
        return 1

    with client() as c:
        for i, b in enumerate(load_boards(names)):
            name = b["name"]
            ats_of[name] = kind(b)
            # health.json changes only when a board starts/stops failing, so healthy runs commit nothing.
            h = health.setdefault(name, {"ok": True, "fails": 0})
            bs = seen["boards"].setdefault(name, {"jobs": {}})
            known = bs["jobs"]
            baseline = "baseline_at" not in bs
            full = baseline or (pass_no - i) % FULL_SWEEP_EVERY == 0
            skip = {k for k, e in known.items() if e.get("status") not in ("pending", "jdcheck")}
            attempted += 1
            try:
                jobs = FETCHERS[kind(b)](c, b, skip=skip, location_ok=pf.location_ok, full=full)
                if not jobs and len(known) >= EMPTY_SUSPECT:
                    raise RuntimeError(f"list is empty, but {len(known)} postings were seen before")
            except Exception as e:
                h.update(ok=False, error=f"{type(e).__name__}: {brief(e)[:150]}", fails=h.get("fails", 0) + 1)
                h.setdefault("failing_since", ts)
                failed += 1
                print(f"{name:<14} UNKNOWN (fetch failed: {h['error']})")
                # alerted is set only once the push is delivered, so an undelivered alert is retried
                if h["fails"] >= cfg["board_fail_alert_after"] and not h.get("alerted"):
                    went_down.append((name, kind(b), h["fails"], h["error"]))
                continue

            new = [j for j in jobs if j.id not in known]
            retry = [j for j in jobs if known.get(j.id, {}).get("status") == "pending"]
            passed = jd_wait = 0
            for j in new:
                ok, why = pf.check(j)
                status = "baseline" if baseline else "pending" if ok else "jdcheck" if pf.jd_eligible(j) else "filtered"
                known[j.id] = {"first_seen": ts, "status": status}
                if j.req_id:
                    known[j.id]["req"] = j.req_id
                if status == "pending":
                    passed += 1
                    alerts.append((j, why, known[j.id]["first_seen"]))
                elif status == "jdcheck":
                    jd_wait += 1
                    jd_queue.append(j)
            for j in retry:
                alerts.append((j, retry_why(pf, j, known[j.id]), known[j.id]["first_seen"]))
            jd_queue += [j for j in jobs if known.get(j.id, {}).get("status") == "jdcheck" and j not in jd_queue]
            if baseline:
                bs["baseline_at"] = ts
            if not h.get("ok", True) and h.get("alerted"):  # no "back" for an outage never reported
                came_back.append((name, kind(b), h["fails"]))
            health[name] = {"ok": True, "fails": 0}
            print(f"{name:<14} fetched={len(jobs):<4} new={len(new):<4} passed={passed:<3} "
                  + (f"jd-check={jd_wait} " if jd_wait else "")
                  + ("(baseline: recorded, no alerts)" if baseline else ""))
        if attempted >= OFFLINE_MIN_BOARDS and failed >= OFFLINE_SHARE * attempted:
            print(f"offline: {failed} of {attempted} boards failed; this machine's network looks down, so the pass "
                  "is not counted (no board-health change, no liveness tries, no alerts, no state written)")
            return 1
        for title, body, tags, boards in health_pushes(went_down, came_back):
            if notify.push(title, body, tags=tags or None, dry_run=dry_run) and tags:  # tags: an "unreachable" push
                for n in boards:
                    health[n]["alerted"] = True

        # Employers with an application limit (laptop, needs the ledger): at the limit their hits wait as pending,
        # unscreened and unpushed, so no detail lookups or Claude calls are spent on them.
        caps = cfg.get("company_caps") or {}
        led = ledger.load() if caps and ledger.enabled() else None
        room: dict[str, int] = {}
        if led is not None:
            for board, cap in caps.items():
                room[board], frees = ledger.cap_room(led, board, cap)
                if room[board] <= 0 and any(a[0].board == board for a in alerts):
                    print(f"  at the {board} limit ({cap['max']} per {cap['days']} days)"
                          + (f", next slot {frees}" if frees else "") + ": its hits are held")
            alerts = [a for a in alerts if room.get(a[0].board, 1) > 0]
            jd_queue = [j for j in jd_queue if room.get(j.board, 1) > 0]

        enriched: set[str] = set()  # board:id already given its detail lookup this pass
        alerts += jd_pass(c, pf, cfg, seen, jd_queue, ats_of, enriched)

        ready: list[tuple[Job, str, str, dict]] = []
        for job, why, first_seen in alerts:
            entry = seen["boards"][job.board]["jobs"][job.id]
            via_jd = entry.get("via") == "jd"
            hooks = detail_hooks(ats_of.get(job.board, ""))
            if hooks:
                enrich, check_live = hooks
                try:  # stated dates and every location; the location check is redone with them
                    if f"{job.board}:{job.id}" not in enriched:
                        enrich(c, job)
                except Exception as e:
                    ok, live_why = False, f"detail API {type(e).__name__}: {str(e)[:100]}"
                else:
                    if job.req_id:  # some ATSs state the requisition only on the detail page (Radancy)
                        entry["req"] = job.req_id
                    ok, w = pf.check(job, title_ok=via_jd)
                    why = why if via_jd and ok else w
                    if not ok:
                        entry["status"] = "filtered"
                        print(f"  filtered after detail: {job.board} {job.id} {job.title!r}: {why}")
                        continue
                    ok, live_why = check_live(c, job)
            else:
                ok, live_why = liveness(c, job)
            if not ok and blocked(live_why):
                print(f"  blocked: {job.board} {job.id} {job.title!r}: {live_why} (retried next pass, not counted)")
                continue
            if not ok:
                entry["tries"] = entry.get("tries", 0) + 1
                if entry["tries"] >= cfg["max_liveness_tries"]:
                    entry["status"] = "dead"
                print(f"  not live yet: {job.board} {job.id} {job.title!r}: {live_why} (try {entry['tries']})")
                continue
            ready.append((job, why, first_seen, entry))

        # Ledger (laptop): a repost of a role the user already applied to or skipped is never shown again.
        if led is None and ledger.enabled():
            led = ledger.load()
        reposts: dict[str, dict] = {}
        led_changed = False
        if led is not None:
            kept = []
            for item in ready:
                job, entry = item[0], item[3]
                prior = ledger.same_req(led, job)
                if prior and prior["status"] in ledger.RESOLVED:
                    print(f"  repost of a {prior['status']} role, not shown: {job.board} {job.id} {job.title!r} (req {job.req_id})")
                    entry["status"] = "repost"
                    entry.pop("tries", None)
                    continue
                if prior:
                    reposts[f"{job.board}:{job.id}"] = prior
                kept.append(item)
            ready = kept

        # Screen (laptop), then push best fit first, newest within a fit level. OUT roles are not pushed:
        # they go to the daily digest. A screening failure sends the plain alert with the reason.
        verdicts = screen.load_verdicts() if screen_roles else {}
        # JDs are fetched in order (shared HTTP client, paced sites); the Claude calls run in parallel.
        todo = []
        jd_texts: dict[str, tuple[str, str]] = {}  # kept for the JD copy saved at alert time
        if screen_roles:
            for job, *_ in ready:
                if f"{job.board}:{job.id}" not in verdicts:
                    todo.append((job, *jd.get(c, job)))
                    jd_texts[f"{job.board}:{job.id}"] = todo[-1][1:]
        notes: dict[str, str] = {}

        def _screen(item):
            job, text, src = item
            try:
                return job, screen.screen(job, text, src), None
            except screen.ScreenError as e:
                return job, None, e

        if todo:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(SCREEN_WORKERS, len(todo))) as pool:
                for job, v, err in pool.map(_screen, todo):
                    key = f"{job.board}:{job.id}"
                    if v is not None:
                        verdicts[key] = v
                    else:
                        notes[key] = f"Screening unavailable: {str(err)[:120]}."
                        print(f"  screening failed: {job.board} {job.id}: {err}")
        results = []
        for job, why, first_seen, entry in ready:
            key = f"{job.board}:{job.id}"
            v = verdicts.get(key) if screen_roles else None
            results.append((job, why, first_seen, entry, v, notes.get(key, "Screening pending.")))
        results.sort(key=lambda r: (screen.rank(r[4]), r[0].posted_at or "", r[2]), reverse=True)
        pushed_for: dict[str, int] = {}
        for job, why, first_seen, entry, v, note in results:
            if v and v["verdict"] == "OUT":
                print(f"  OUT (digest): {job.board} {job.title!r}: {v['out_reason'] or v['one_line']}")
                if not dry_run:
                    screen.queue_out(job, v)
                entry["status"] = "screened"
                entry.pop("tries", None)
                continue
            if job.board in room and pushed_for.get(job.board, 0) >= room[job.board]:
                print(f"  held ({job.board} has {room[job.board]} free slot(s), better fits went first): {job.id} {job.title!r}")
                continue  # stays pending, already screened (verdict cached), retried when a slot frees
            title, body = format_alert(job, first_seen, why, v, note)
            prior = reposts.get(f"{job.board}:{job.id}")
            if prior:
                body += (f"\nRepost: same requisition first shown {notify.ist(prior['shown_at'])}"
                         if prior.get("shown_at") else "\nRepost of a requisition shown before")
            if v and not dry_run:
                print(f"  kit: {screen.save_kit(job, v)}")
            sent = notify.push(title, body, click=ledger.click_url(f"{job.board}:{job.id}", job.url),
                               tags=["briefcase"], dry_run=dry_run,
                               priority=4 if v and v["verdict"] == "IN" else 3,
                               actions=ledger.actions(job),
                               sequence_id=ledger.sequence_id(f"{job.board}:{job.id}"))
            if sent:
                pushed_for[job.board] = pushed_for.get(job.board, 0) + 1
                entry["status"] = "alerted"
                entry["alerted_at"] = state.now_iso()
                entry.pop("tries", None)
                if led is not None:
                    e = ledger.record_shown(led, job, v, entry["alerted_at"])
                    led_changed = True
                    if not dry_run and not e.get("jd_file"):
                        try:  # a JD copy that outlives the posting (outcomes); caught up later if this fails
                            text, src = jd_texts.get(f"{job.board}:{job.id}") or jd.get(c, job)
                            outcomes.save_alert_jd(e, f"{job.board}:{job.id}", text, src)
                        except Exception as err:
                            print(f"  JD copy failed: {job.board} {job.id}: {type(err).__name__}: {err}")
        if screen_roles and not dry_run:
            screen.save_verdicts(verdicts)
        if led_changed and not dry_run:
            ledger.save(led)

    if dry_run:
        print("dry-run: state not written")
    else:
        state.save_seen(seen)
        state.save_health(health)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", action="append")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--screen", action=argparse.BooleanOptionalAction, default=None,
                    help="screen hits with the Claude Code CLI before alerting (default: JOBWATCH_SCREEN=1)")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    load_env()
    return run(args.board, args.dry_run, args.screen)


def load_env() -> None:
    """Local runs read private/ntfy.env; Actions passes NTFY_TOPIC as a secret."""
    import os
    env_file = ROOT / "private" / "ntfy.env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() and v.strip():
                os.environ.setdefault(k.strip(), v.strip())


if __name__ == "__main__":
    sys.exit(main())
