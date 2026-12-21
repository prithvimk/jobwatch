"""Status page: built from the ledger, verdicts, state and digest. Files live in tmp; time is fixed."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from detector import ledger, screen, state, status

NOW = datetime(2026, 11, 23, 6, 0, tzinfo=timezone.utc)


def iso(t):
    return t.isoformat(timespec="seconds")


@pytest.fixture
def env(tmp_path, monkeypatch):
    priv = tmp_path / "private"
    (priv / "kits").mkdir(parents=True)
    monkeypatch.setattr(screen, "PRIVATE", priv)
    monkeypatch.setattr(screen, "KITS", priv / "kits")
    monkeypatch.setattr(screen, "VERDICTS_FILE", priv / "verdicts.json")
    monkeypatch.setattr(screen, "DIGEST", priv / "digest.json")
    monkeypatch.setattr(state, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(status, "LOG", priv / "logs" / "sync.log")
    monkeypatch.setattr(status, "OUT", priv / "status.html")
    monkeypatch.setattr(status, "ROOT", tmp_path)
    monkeypatch.setattr(screen, "available", lambda: (True, "ok"))
    (tmp_path / "boards.yaml").write_text(
        "boards:\n- {name: JPMC, ats: oracle}\n- {name: Sarvam, ats: ashby}\n- {name: Google, ats: custom, platform: google-careers}\n",
        encoding="utf-8")
    return tmp_path


def seed(env):
    d = ledger.load()
    base = {"url": "https://jd/x", "apply_url": "https://apply/x", "shown_at": iso(NOW - timedelta(days=1))}
    d["roles"] = {
        "JPMC:1": {**base, "board": "JPMC", "id": "1", "status": "SHOWN", "title": "ML <Engineer>", "verdict": "STRETCH",
                   "fit": 3, "closes_at": iso(NOW + timedelta(days=1)), "req": "REQ1"},
        "JPMC:2": {**base, "board": "JPMC", "id": "2", "status": "SHOWN", "title": "Applied Scientist", "verdict": "IN", "fit": 5},
        "JPMC:3": {**base, "board": "JPMC", "id": "3", "status": "APPLIED", "title": "Data Scientist",
                   "marked_at": iso(NOW - timedelta(days=2))},
        "JPMC:4": {**base, "board": "JPMC", "id": "4", "status": "SKIPPED", "title": "Old Role",
                   "marked_at": iso(NOW - timedelta(days=40))},
    }
    ledger.save(d)
    screen.save_verdicts({"JPMC:2": {"verdict": "IN", "fit": 5, "one_line": "Strong RAG match", "gaps": ["Spark"],
                                     "location": "Mumbai", "experience_asked": "2+ years"}})
    (screen.KITS / "2026-11-22-JPMC-2.md").write_text("kit", encoding="utf-8")
    state.save_seen({"version": 1, "boards": {"JPMC": {"baseline_at": iso(NOW - timedelta(days=5)), "jobs": {
        "0": {"first_seen": iso(NOW - timedelta(days=5)), "status": "baseline"},
        "1": {"first_seen": iso(NOW - timedelta(days=1)), "status": "alerted"},
        "9": {"first_seen": iso(NOW - timedelta(days=2)), "status": "pending"},
        "8": {"first_seen": iso(NOW - timedelta(days=20)), "status": "filtered"}}}}})
    state.save_health({"JPMC": {"ok": True, "fails": 0},
                       "Sarvam": {"ok": False, "fails": 4, "error": "ConnectTimeout: boom", "failing_since": iso(NOW)}})


def test_roles_best_fit_first_escaped_with_verdict_kit_and_closing(env):
    seed(env)
    html = status.build(NOW)
    todo = html.split("<h2>To act on <span class='count'>(2)</span></h2>")[1].split("<h2>")[0]
    assert todo.index("Applied Scientist") < todo.index("ML &lt;Engineer&gt;")  # fit 5 before fit 3
    assert "<Engineer>" not in html
    assert "Strong RAG match" in todo and "Spark" in todo and "Mumbai" in todo
    assert "2026-11-22-JPMC-2.md" in todo  # kit link
    row1 = todo.split('data-key="JPMC:1"')[1].split("</tr>")[0]
    assert "class='closes urgent'" in row1 and "REQ1" in row1  # closes within 2 days
    resolved = html.split("<h2>Resolved, last 30 days <span class='count'>(1: 1 applied)</span></h2>")[1].split("<h2>")[0]
    assert "Data Scientist" in resolved and "Old Role" not in resolved


def test_gaps_get_a_cross_or_half_circle_with_a_label(env):
    html = status._gaps(["Spark <3>", "partial: PyTorch & JAX", "Hard bar: PhD (partly shown)"])
    miss, part, hard = html.split("<li ")[1:]
    assert miss.startswith("class='miss'>") and "aria-label='Missing from your resume'" in miss
    assert "data-tip='Missing from your resume'" in miss and "M3.5 3.5l7 7" in miss and "Spark &lt;3&gt;</li>" in miss
    assert part.startswith("class='part'>") and "aria-label='Partly on your resume'" in part
    assert "<circle" in part and "PyTorch &amp; JAX</li>" in part and "partial:" not in part
    assert hard.startswith("class='miss'>")  # only the "partial:" prefix makes a part
    assert status._gaps([]) == ""
    assert "--red:" in status.CSS and ".gaps li.part .gi{color:var(--str)}" in status.CSS
    assert ".gaps li::before" not in status.CSS  # the old squares are gone


def test_buttons_post_to_the_service_and_leak_no_topic(env, monkeypatch):
    monkeypatch.setenv("NTFY_TOPIC", "secret-topic")
    html = status.build(NOW)
    assert "fetch('mark'" in html and "secret-topic" not in html and "file:" not in html


def test_every_role_row_has_the_anchor_a_notification_opens(env):
    seed(env)
    html = status.build(NOW)
    for k in ("JPMC:1", "JPMC:2", "JPMC:3"):  # to act on, and resolved
        assert html.count(f'id="{ledger.anchor(k)}"') == 1
    resolved = html.split("<h2>Resolved")[1].split("<h2>")[0]
    assert f'id="{ledger.anchor("JPMC:3")}" data-key="JPMC:3" data-mark="applied 21 Nov 11:30"' in resolved
    # the skip 40 days ago is not listed, but a tap on its old notification still gets a note
    marks = json.loads(html.split("OLDER_MARKS=")[1].split(";", 1)[0])
    assert marks == {ledger.anchor("JPMC:4"): "skipped 14 Oct 11:30"}
    assert "<div id=\"rolenote\" role=\"status\"></div>" in html and "focusRole" in html
    assert "not on this page" in html and "Already marked" in html


def test_phone_layout_only_under_600px(env):
    css = status.CSS
    phone = css.split("@media (max-width:600px){")[1]
    assert "#act thead,#resolved thead{display:none}" in phone and "min-height:44px" in phone
    assert "min-height:44px" not in css.split("@media")[0]  # desktop rules unchanged
    assert "monospace" not in css and "border-radius:0" in css


def test_boards_failing_first_unknown_visible_and_counts(env):
    seed(env)
    boards = status.build(NOW).split("<h2>Boards <span class='count'>(")[1]
    assert boards.startswith("2 watched · 1 failing · 1 not watched)")
    assert boards.index("Sarvam") < boards.index("Google") < boards.index("JPMC")
    assert "ConnectTimeout: boom" in boards and "not watched" in boards
    jpmc = boards.split("<td>JPMC</td>")[1].split("</tr>")[0]
    cells = [c.split(">", 1)[1] for c in jpmc.split("</td>")[:-1]]
    assert cells[3:6] == ["4", "2", "1"]  # IDs, new in 7 days (alerted + pending), pending
    activity = status.build(NOW).split("<h2>Last 7 days <span class='count'>(2 new)</span></h2>")[1].split("<h2>")[0]
    assert "<b>1</b><span>alerted</span>" in activity and "<b>1</b><span>pending</span>" in activity
    assert "filtered" not in activity


def test_problems_only_from_the_last_pass_and_digest(env):
    seed(env)
    status.LOG.parent.mkdir(parents=True)
    status.LOG.write_text("--- old\nJPMC UNKNOWN (fetch failed: old)\n--- new\nSarvam UNKNOWN (fetch failed: x)\nok line\n",
                          encoding="utf-8")
    screen.DIGEST.write_text(json.dumps({"pending": [{"board": "Amazon", "title": "Risk Lead", "url": "https://a/1",
                                                      "reason": "7+ years"}], "last_sent": ""}), encoding="utf-8")
    html = status.build(NOW)
    assert "Sarvam UNKNOWN (fetch failed: x)" in html and "fetch failed: old" not in html and "ok line" not in html
    assert "Risk Lead" in html and "7+ years" in html
    assert "Runner <span class='count'>(1 problem this pass)</span>" in html
    assert "Screened out, queued for tonight's digest <span class='count'>(1)</span>" in html


def test_write_with_no_private_data(env):
    p = status.write(NOW)
    html = p.read_text(encoding="utf-8")
    assert "Nothing waiting on you." in html and "no state yet" in html


def test_no_code_font_and_no_dialogs(env):
    seed(env)
    html = status.build(NOW)
    assert "Archivo" in html and "monospace" not in html and "Consolas" not in html
    assert "prompt(" not in html and "Not saved" in html  # a failed click says so in the row


def test_headline_figures(env):
    seed(env)
    d = ledger.load()
    d["roles"]["JPMC:3"].update(posted_at=iso(NOW - timedelta(days=1, minutes=20)),
                                closed_at=iso(NOW - timedelta(days=1)),
                                events=[{"at": "2026-11-22", "stage": "recruiter_screen"}])
    d["roles"]["JPMC:2"]["posted_at"] = (NOW - timedelta(days=1)).date().isoformat()  # a date only: no latency
    ledger.save(d)
    tiles = status.build(NOW).split("class='tiles'")[1].split("<section")[0]
    assert "1 IN, 1 STRETCH; 1 closing within 2 days" in tiles
    assert ">20<small>min</small>" in tiles and "median of 1 role with a stated posting time" in tiles
    assert "100% of the 1 roles you marked" in tiles  # the skip 40 days ago is outside 30 days
    assert "median 1 day after applying" in tiles
    assert "Replies recorded</div><div class='val'>1<" in tiles


def test_metric_helpers():
    roles = {
        "a": {"status": "APPLIED", "fit": 5, "board": "X", "shown_at": iso(NOW - timedelta(hours=3)),
              "marked_at": iso(NOW - timedelta(hours=2, minutes=50)), "posted_at": iso(NOW - timedelta(hours=3, minutes=10))},
        "b": {"status": "SKIPPED", "fit": 5, "board": "X", "shown_at": iso(NOW - timedelta(days=5)),
              "marked_at": iso(NOW - timedelta(days=1))},
        "c": {"status": "SKIPPED", "fit": 1, "board": "Y", "shown_at": iso(NOW - timedelta(days=40)),
              "marked_at": iso(NOW - timedelta(days=39))},
        "d": {"status": "SHOWN", "board": "Y", "shown_at": iso(NOW - timedelta(hours=1)), "posted_at": "2026-11-23"},
    }
    assert [round(x) for x in status.latencies(roles)] == [10]
    assert [round(x) for x in status.act_times(roles)] == [10, 5760, 1440]
    assert status.bins([10, 20, 5000], status.ACT_BINS) == [("under 30 min", 2), ("30 min–2 h", 0), ("2–8 h", 0),
                                                              ("8–24 h", 0), ("1–3 days", 0), ("over 3 days", 1)]
    assert status.fit_rates(roles) == [(5, 1, 2), (1, 0, 1)]
    assert status.by_company(roles, NOW) == (3, [("X", 2, 1), ("Y", 1, 0)])
    days = status.marks_by_day(roles, NOW)
    assert len(days) == 30 and days[-1][1:] == (1, 0) and days[-2][1:] == (0, 1)


def test_trends_section(env):
    seed(env)
    html = status.build(NOW)
    trends = html.split("<h2>Trends")[1].split("<h2>")[0]
    for title in ("What you marked each day", "How often you apply, by fit", "Where the alerts come from",
                  "Posting to alert", "Alert to your mark", "When relevant roles appear"):
        assert title in trends
    assert "1 postings that passed the prefilter" in trends and "Busiest hour" in trends  # the one alerted job
    assert "No alerted role has a stated posting time yet." in trends
    assert "<a href='#trends'>Trends<span class='count'></span></a>" in html


def test_hour_grid_counts_only_prefilter_passes():
    seen = {"boards": {"B": {"jobs": {
        "1": {"first_seen": "2026-11-23T05:00:00+00:00", "status": "alerted"},   # Mon 10:30 IST
        "2": {"first_seen": "2026-11-23T05:10:00+00:00", "status": "screened"},
        "3": {"first_seen": "2026-11-23T05:20:00+00:00", "status": "filtered"},
        "4": {"first_seen": "2026-10-01T05:20:00+00:00", "status": "alerted"}}}}}  # older than 4 weeks
    grid = status.hour_grid(seen, NOW)
    assert grid[0][10] == 2 and sum(map(sum, grid)) == 2


def test_skipped_workday_rows_are_counted_apart_from_problems(env, monkeypatch):
    seed(env)
    monkeypatch.setattr(status, "_last_state_commit", lambda: (NOW, "laptop"))
    status.LOG.parent.mkdir(parents=True)
    row = "{}: Workday list row with no link, unknown ({})\n"
    skipped = [("Barclays", "JR-1"), ("Takeda", "R1"), ("Takeda", "R2")]
    status.LOG.write_text("--- new\nRippling       UNKNOWN (fetch failed: HTTP Error 403)\n"
                          + "".join(row.format(*s) for s in skipped), encoding="utf-8")
    html = status.build(NOW)
    assert "(1 problem this pass)" in html and "list row with no link" not in html
    assert "3 Workday rows skipped (no title or link yet): Takeda 2, Barclays 1" in html
    assert "IST by home server" in html
    status.LOG.write_text("--- new\n" + row.format("Citi", "2"), encoding="utf-8")
    html = status.build(NOW)
    assert "(0 problems this pass)" in html and "No problems logged this pass." in html
    assert "1 Workday row skipped (no title or link yet): Citi 1" in html
