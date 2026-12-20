"""Dashboard clicks: recorded at once, latest change wins, the phone notification is deleted."""
import threading
from http.server import ThreadingHTTPServer

import httpx
import pytest

from detector import ledger, status, web

K = "Acme Bank:1"


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "PRIVATE", tmp_path)
    monkeypatch.setattr(ledger, "LEDGER_FILE", tmp_path / "ledger.json")
    monkeypatch.setattr(status, "OUT", tmp_path / "status.html")
    monkeypatch.setattr(status, "rewrite", lambda: None)
    removed = []
    monkeypatch.setattr(ledger, "dismiss", lambda k, c=None: removed.append(k))
    ledger.save({"version": 1, "roles": {K: {"status": "SHOWN", "board": "Acme Bank", "id": "1"}}, "reply_since": ""})
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", removed
    server.shutdown()


def post(url, body, **headers):
    return httpx.post(url + "/mark", content=body, headers=headers).status_code


def test_click_is_saved_and_needs_the_header(site):
    url, removed = site
    assert post(url, f"applied {K}") == 403
    assert post(url, "applied Nope:9", **{"X-Jobwatch": "1"}) == 400
    assert ledger.load()["roles"][K]["status"] == "SHOWN"
    assert post(url, f"applied {K}", **{"X-Jobwatch": "1"}) == 200
    assert ledger.load()["roles"][K]["status"] == "APPLIED"


def test_click_survives_a_pass_that_loaded_the_ledger_earlier(site):
    stale = ledger.load()
    ledger.set_status(K, "APPLIED")
    ledger.save(stale)
    assert ledger.load()["roles"][K]["status"] == "APPLIED" and stale["roles"][K]["status"] == "APPLIED"


def test_page_is_rebuilt_when_the_ledger_is_newer(site, monkeypatch):
    import os
    url, _ = site
    rebuilt = []
    monkeypatch.setattr(status, "rewrite", lambda: rebuilt.append(1) or status.OUT.write_text("new", encoding="utf-8"))
    status.OUT.write_text("old", encoding="utf-8")
    t = ledger.LEDGER_FILE.stat().st_mtime
    os.utime(status.OUT, (t + 10, t + 10))  # page written after the last ledger change: served as is
    assert httpx.get(url + "/").text == "old" and not rebuilt
    os.utime(status.OUT, (t - 10, t - 10))  # a pass saved new alerts after the page was written
    assert httpx.get(url + "/").text == "new" and rebuilt == [1]


def test_older_phone_tap_does_not_override_a_later_click(site):
    for click in ("APPLIED", "SHOWN"):  # a mark, then an undo
        ledger.set_status(K, click)
        d = ledger.load()
        ledger.apply_replies(d, [{"id": "m", "time": 1_600_000_000, "message": f"skipped {K}"}])
        ledger.save(d)
        assert ledger.load()["roles"][K]["status"] == click


def test_icons_are_served_and_nothing_else_from_that_folder(site):
    url, _ = site
    r = httpx.get(url + "/icon-192.png")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    assert httpx.get(url + "/icon-999.png").status_code == 404
    assert "icon-192.png" in status.ICONS and "apple-touch-icon" in status.ICONS
