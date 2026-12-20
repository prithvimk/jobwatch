"""Ledger: SHOWN on push, APPLIED/SKIPPED from the dashboard, legacy phone taps or the CLI, reposts of resolved
roles suppressed. Notifications only notify: they open the role's dashboard row and carry view-only buttons."""
import json

import httpx
import pytest

from detector import ledger, state
from detector import run as runmod
from detector.sources import Job


def J(jid, req=None, title="ML Engineer", closes=None):
    return Job("Acme Bank", jid, title, ["Pune, India"], f"u{jid}", f"a{jid}", None, req_id=req, closes_at=closes)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_DIR", tmp_path / "state")
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(runmod, "load_boards", lambda names: [{"name": "Acme Bank", "ats": "fake", "locator": ["x"]}])
    monkeypatch.setattr(runmod, "liveness", lambda c, j: (True, "test"))
    pushed = []
    monkeypatch.setattr(runmod.notify, "push", lambda title, body, **k: pushed.append((title, body, k.get("actions"), k.get("click"))) or True)
    postings = []
    monkeypatch.setitem(runmod.FETCHERS, "fake", lambda c, b, **k: list(postings))
    runmod.run(None, dry_run=False)  # baseline
    return tmp_path, postings, pushed


def seen(tmp):
    return json.loads((tmp / "state" / "seen.json").read_text())["boards"]["Acme Bank"]["jobs"]


def test_push_records_shown_with_req_and_closing_date(env):
    tmp, postings, pushed = env
    postings.append(J("1", req="R-77", closes="2026-12-01"))
    runmod.run(None, dry_run=False)
    e = ledger.load()["roles"]["Acme Bank:1"]
    assert e["status"] == "SHOWN" and e["req"] == "R-77" and e["closes_at"] == "2026-12-01" and e["title"] == "ML Engineer"


def test_dry_run_and_no_private_dir_write_no_ledger(env, tmp_path, monkeypatch):
    _, postings, pushed = env
    postings.append(J("1"))
    runmod.run(None, dry_run=True)
    assert pushed and not ledger.LEDGER_FILE.exists()
    monkeypatch.setattr(ledger, "PRIVATE", tmp_path / "absent")  # Actions: no private/
    runmod.run(None, dry_run=False)
    assert seen(tmp_path)["1"]["status"] == "alerted" and not (tmp_path / "absent").exists()


@pytest.mark.parametrize("status", ["APPLIED", "SKIPPED"])
def test_repost_of_resolved_role_is_suppressed(env, status):
    tmp, postings, pushed = env
    postings.append(J("1", req="R-77"))
    runmod.run(None, dry_run=False)
    d = ledger.load(); ledger.mark(d, "Acme Bank:1", status); ledger.save(d)
    postings[:] = [J("2", req="R-77"), J("3", req="R-78", title="GenAI Engineer")]
    runmod.run(None, dry_run=False)
    assert [t for t, *_ in pushed] == ["Acme Bank: ML Engineer", "Acme Bank: GenAI Engineer"]
    assert seen(tmp)["2"]["status"] == "repost"
    assert ledger.load()["roles"]["Acme Bank:1"]["status"] == status  # never downgraded


def test_repost_of_shown_role_is_alerted_with_note(env):
    tmp, postings, pushed = env
    postings.append(J("1", req="R-77"))
    runmod.run(None, dry_run=False)
    postings[:] = [J("2", req="R-77")]
    runmod.run(None, dry_run=False)
    assert len(pushed) == 2 and "Repost: same requisition first shown" in pushed[1][1]


def test_alert_opens_the_dashboard_row_and_buttons_only_view(env, monkeypatch):
    _, postings, pushed = env
    monkeypatch.setenv("NTFY_TOPIC", "secret")
    monkeypatch.setenv("JOBWATCH_DASHBOARD_URL", "https://homebox.example.ts.net:10000")
    postings.append(J("1"))
    runmod.run(None, dry_run=False)
    _, _, acts, click = pushed[0]
    assert click == "https://homebox.example.ts.net:10000#" + ledger.anchor("Acme Bank:1")
    assert acts == [{"action": "view", "label": "Apply", "url": "a1"}, {"action": "view", "label": "JD", "url": "u1"}]
    assert "secret" not in json.dumps(acts)  # no http actions to the reply topic any more


def test_without_dashboard_url_the_alert_opens_the_jd(env, monkeypatch):
    _, postings, pushed = env
    monkeypatch.setenv("NTFY_TOPIC", "secret")  # Actions: a topic but no dashboard
    postings.append(J("1"))
    runmod.run(None, dry_run=False)
    assert pushed[0][3] == "u1" and [a["label"] for a in pushed[0][2]] == ["Apply", "JD"]


def test_click_url_and_buttons():
    assert ledger.click_url("Acme Bank:1", "https://jd") == "https://jd"
    assert ledger.buttons("https://apply", None) == [{"action": "view", "label": "Apply", "url": "https://apply"}]


def test_anchor_is_url_safe_stable_and_unique():
    import re
    a = ledger.anchor("Bank of America:R-1")
    assert a == ledger.anchor("Bank of America:R-1") and a.startswith("r-bank-of-america-r-1-")
    assert re.fullmatch(r"r-[a-z0-9-]+", a)
    assert ledger.anchor("Bank of America-R:1") != a  # same slug, different key
    long = ledger.anchor("Walmart Global Tech:" + "x" * 200)
    assert len(long) <= 2 + 48 + 7 and re.fullmatch(r"r-[a-z0-9-]+", long)


def test_pull_applies_legacy_phone_taps_and_remembers_position(tmp_path, monkeypatch):
    (tmp_path / "private").mkdir()
    monkeypatch.setenv("NTFY_TOPIC", "secret")
    asked, removed = [], []
    lines = [{"event": "open", "id": "o"},
             {"event": "message", "id": "m1", "time": 1795000000, "message": "applied Bank of America:R-1"},
             {"event": "message", "id": "m2", "time": 1795000100, "message": "hello"},
             {"event": "message", "id": "m3", "time": 1795000200, "message": "skipped Acme Bank:9"}]

    def handler(req):
        if req.method == "DELETE":
            removed.append(str(req.url))
            return httpx.Response(200)
        asked.append(str(req.url))
        return httpx.Response(200, text="\n".join(json.dumps(x) for x in lines))
    c = httpx.Client(transport=httpx.MockTransport(handler))
    assert ledger.pull(c) == [("Bank of America:R-1", "APPLIED"), ("Acme Bank:9", "SKIPPED")]
    d = ledger.load()
    assert d["roles"]["Bank of America:R-1"] == {"board": "Bank of America", "id": "R-1", "status": "APPLIED",
                                                 "marked_at": "2026-11-18T11:06:40+00:00",
                                                 "updated_at": "2026-11-18T11:06:40+00:00"}
    assert len(removed) == 2 and all("/secret/jw-" in u for u in removed)  # notifications deleted
    assert d["reply_since"] == "m3" and "secret-reply/json" in asked[0] and "since=12h" in asked[0]
    assert d["reply_read_at"]  # the status page keeps later clicks shown as sent
    lines[:] = []
    d["reply_read_at"] = "2026-01-01T00:00:00+00:00"
    ledger.save(d)
    assert ledger.pull(c) == []
    assert "since=m3" in asked[1] and ledger.load()["reply_read_at"] > "2026-01-01"  # updated with no new taps too


def test_pull_failure_is_printed_not_raised(tmp_path, monkeypatch, capsys):
    (tmp_path / "private").mkdir()
    monkeypatch.setenv("NTFY_TOPIC", "secret")
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert ledger.pull(c) == [] and "reading phone replies failed" in capsys.readouterr().out
    assert "reply_read_at" not in ledger.load()  # not read: clicks stay shown as sent


def test_find_by_key_id_req_and_state():
    d = {"roles": {"Acme Bank:1": {"board": "Acme Bank", "id": "1", "req": "R-77", "status": "SHOWN"},
                   "Zeta:1": {"board": "Zeta", "id": "1", "status": "SHOWN"}}}
    seen = {"boards": {"Visa": {"jobs": {"744000": {"req": "REF-5"}}}}}
    assert ledger.find(d, "Acme Bank:1", seen) == ["Acme Bank:1"]
    assert ledger.find(d, "r-77", seen) == ["Acme Bank:1"]
    assert sorted(ledger.find(d, "1", seen)) == ["Acme Bank:1", "Zeta:1"]  # ambiguous
    assert ledger.find(d, "REF-5", seen) == ["Visa:744000"]  # alerted from Actions, not in the ledger yet
    assert ledger.find(d, "nope", seen) == []


def test_cli_marks_and_lists(tmp_path, monkeypatch, capsys):
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(state, "STATE_DIR", tmp_path / "state")
    monkeypatch.setattr(runmod, "ROOT", tmp_path)  # load_env reads no real ntfy.env
    d = ledger.load()
    ledger.record_shown(d, J("1", req="R-77"), {"verdict": "IN", "fit": 4})
    ledger.record_shown(d, J("2", title="GenAI Engineer"))
    ledger.save(d)
    assert ledger.main(["skipped", "R-77"]) == 0
    assert ledger.main(["applied", "missing"]) == 1
    capsys.readouterr()
    ledger.main(["list"])
    out = capsys.readouterr().out
    assert "GenAI Engineer" in out and "R-77" not in out and "1 role(s)" in out
    ledger.main(["shown", "Acme Bank:1"])
    assert ledger.load()["roles"]["Acme Bank:1"]["status"] == "SHOWN"


def test_merge_keeps_repost_status():
    from detector.merge import _job
    assert _job({"first_seen": "a", "status": "pending"}, {"first_seen": "b", "status": "repost"})["status"] == "repost"


def _cap_ledger(applied, shown=(), skipped=()):
    roles = {}
    for i, t in enumerate(applied):
        roles[f"X:{i}"] = {"board": "X", "status": ledger.APPLIED, "marked_at": t}
    for i, t in enumerate(shown):
        roles[f"X:s{i}"] = {"board": "X", "status": ledger.SHOWN, "shown_at": t}
    for i, t in enumerate(skipped):
        roles[f"X:k{i}"] = {"board": "X", "status": ledger.SKIPPED, "marked_at": t, "shown_at": t}
    return {"roles": roles}


def test_cap_room_counts_window_and_names_next_slot():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    cap = {"max": 5, "days": 45}
    d = _cap_ledger(["2026-11-26T09:00:00+00:00", "2026-11-26T13:00:00+00:00", "2026-11-27T19:00:00+00:00",
                     "2026-12-08T05:00:00+00:00", "2026-12-14T15:00:00+00:00", "2026-12-14T15:10:00+00:00"],
                    skipped=["2026-12-08T05:00:00+00:00"])
    room, frees = ledger.cap_room(d, "X", cap, now)
    assert room == -1 and frees == "2027-01-10"  # 2 must age out to get below 5; the 2nd oldest leaves 2027-01-10
    # applications older than the window do not count
    d = _cap_ledger(["2026-10-01T00:00:00+00:00"] * 5)
    assert ledger.cap_room(d, "X", cap, now) == (5, None)


def test_cap_room_holds_a_slot_for_an_unanswered_alert():
    from datetime import datetime, timezone
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    d = _cap_ledger(["2026-12-10T00:00:00+00:00"] * 3, shown=["2026-12-14T00:00:00+00:00"])
    assert ledger.cap_room(d, "X", {"max": 5, "days": 45}, now) == (1, None)
