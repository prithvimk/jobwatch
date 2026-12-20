"""Workday adapter against recorded response shapes."""
import json

import httpx
import pytest

from detector import workday
from detector.prefilter import Prefilter
from tests.fakenet import FakeSession

PF = Prefilter.load()
EP = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/jobs"


def posting(n, loc="Pune, Maharashtra, India", title="ML Engineer"):
    return {"title": title, "externalPath": f"/job/Pune/{title.replace(' ', '-')}_R{n}", "locationsText": loc,
            "postedOn": "Posted Today", "bulletFields": [f"R{n}"]}


def make_client(total, facets=None, detail=None, mutate=None):
    facets, detail, calls = facets or [], detail or {}, []

    def handler(req: httpx.Request):
        body = json.loads(req.content) if req.method == "POST" else None
        calls.append((str(req.url), body))
        if req.method == "GET":  # detail API or a page GET
            if "/wday/cxs/" in req.url.path:
                d = detail.get(req.url.path.rsplit("_", 1)[-1])
                return httpx.Response(200, json={"jobPostingInfo": d}) if d else httpx.Response(404, json={})
            return httpx.Response(200, html="<html></html>")
        if body["limit"] == 1:
            data = {"total": total, "facets": facets, "jobPostings": []}
        else:
            off = body["offset"]
            page = [posting(i) for i in range(off, min(off + body["limit"], total))]
            data = {"total": total if off == 0 else 0, "facets": facets, "jobPostings": page}
        if mutate:
            mutate(body, data)
        return httpx.Response(200, json=data)

    return FakeSession(handler), calls


@pytest.fixture(autouse=True)
def _no_pace(monkeypatch):
    monkeypatch.setattr(workday, "PACE_S", 0.0)


def test_urls_both_host_styles():
    assert workday.urls(EP) == ("https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers",
                                "https://acme.wd5.myworkdayjobs.com/Careers")
    assert workday.urls("https://wd1.myworkdaysite.com/wday/cxs/wf/WellsFargoJobs/jobs")[1] == \
        "https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs"


def test_job_id_is_requisition_suffix():
    assert workday.job_id("/job/Pune-Maharashtra-India/Upskilling--AVP_261008205-1") == "261008205-1"


def test_full_sweep_pages_everything_with_country_facet():
    c, calls = make_client(total=45)
    b = {"name": "Acme", "endpoint": EP, "india_facet": {"param": "locationCountry", "id": "IN"}}
    jobs = workday.fetch(c, b, skip=set(), location_ok=PF.location_ok, full=True)
    assert len(jobs) == 45 and len(calls) == 3
    assert calls[0][1]["appliedFacets"] == {"locationCountry": ["IN"]}
    j = jobs[0]
    assert j.id == "R0" and j.req_id == "R0" and j.posted_at is None
    assert j.url == "https://acme.wd5.myworkdayjobs.com/Careers/job/Pune/ML-Engineer_R0"
    assert j.check_urls == ["https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/Careers/job/Pune/ML-Engineer_R0"]


def test_incremental_stops_at_first_page_with_nothing_unseen():
    c, calls = make_client(total=100)
    b = {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}}
    seen = {f"R{i}" for i in range(3, 100)}  # R0-R2 are new and on page 1; page 2 is all known
    jobs = workday.fetch(c, b, skip=seen, location_ok=PF.location_ok, full=False)
    assert len(calls) == 2 and len(jobs) == 40


def test_city_level_tenant_uses_allowed_city_facets():
    facets = [{"facetParameter": "locations", "values": [
        {"descriptor": "Bangalore, India", "id": "blr"}, {"descriptor": "Gurgaon, India", "id": "ggn"},
        {"descriptor": "Pune, Gera Commerzone SEZ", "id": "pune"}, {"descriptor": "Indianapolis, Indiana, US", "id": "x"}]},
        {"facetParameter": "jobFamilyGroup", "values": [{"descriptor": "Mumbai Ops", "id": "nope"}]}]
    c, calls = make_client(total=5, facets=facets)
    workday.fetch(c, {"name": "Acme", "endpoint": EP}, skip=set(), location_ok=PF.location_ok, full=True)
    assert calls[1][1]["appliedFacets"] == {"locations": ["blr", "pune"]}


def test_city_level_tenant_without_india_is_an_error():
    c, _ = make_client(total=5, facets=[{"facetParameter": "locations", "values": [{"descriptor": "Tokyo", "id": "t"}]}])
    with pytest.raises(workday.WorkdayError):
        workday.fetch(c, {"name": "Acme", "endpoint": EP}, skip=set(), location_ok=PF.location_ok, full=True)


def test_multi_location_filled_by_detail():
    c, _ = make_client(total=1, detail={"R0": {"startDate": "2026-11-20", "location": "Gurugram, India",
                                               "additionalLocations": ["Pune Maharashtra India"], "canApply": True,
                                               "externalUrl": "https://acme.wd5.myworkdayjobs.com/Careers/job/Pune/ML-Engineer_R0"}})
    [j] = workday.fetch(c, {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}},
                        skip=set(), location_ok=PF.location_ok, full=True)
    j.locations = []  # as when the list says "2 Locations"
    assert PF.check(j)[0]  # kept until the detail says where
    workday.enrich(c, j)
    assert j.posted_at == "2026-11-20" and j.locations == ["Gurugram, India", "Pune Maharashtra India"]
    assert PF.check(j)[0] and workday.live(c, j)[0]
    assert j.apply_url.endswith("ML-Engineer_R0/apply")


def test_closed_posting_detail_404_raises():
    c, _ = make_client(total=1)
    [j] = workday.fetch(c, {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}},
                        skip=set(), location_ok=PF.location_ok, full=True)
    with pytest.raises(workday.WorkdayError):
        workday.enrich(c, j)


CHALLENGE = ('<!DOCTYPE html><html><head><title>Just a moment...</title></head><body><noscript>'
             'Enable JavaScript and cookies to continue</noscript><script src="/cdn-cgi/challenge-platform/'
             'h/g/orchestrate/chl_page/v1"></script></body></html>')  # shape of the 2026-12-20 429 page


def test_cloudflare_challenge_is_named_not_a_bare_429():
    c = FakeSession(lambda r: httpx.Response(429, html=CHALLENGE))
    with pytest.raises(workday.WorkdayError, match="HTTP 429 Cloudflare bot challenge from https://acme"):
        workday.fetch(c, {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}},
                      skip=set(), location_ok=PF.location_ok, full=True)
    ok, why = workday.live(c, workday.Job(board="Acme", id="R0", title="t", locations=[], url="https://acme.test/u",
                                          apply_url="https://acme.test/a", posted_at=None))
    assert not ok and why == "JD HTTP 429 Cloudflare bot challenge"


def test_plain_error_status_stays_plain():
    c = FakeSession(lambda r: httpx.Response(429, text='{"error":"too many"}'))
    with pytest.raises(workday.WorkdayError, match=r"^HTTP 429 from https://acme"):
        workday.fetch(c, {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}},
                      skip=set(), location_ok=PF.location_ok, full=True)


def test_row_without_link_is_skipped_and_logged(capsys):
    def stub_row(body, d):
        if body["offset"] == 0:
            d["jobPostings"][5] = {"bulletFields": ["R0124147"]}  # as LSEG returned, 2026-11-23
    c, _ = make_client(total=25, mutate=stub_row)
    jobs = workday.fetch(c, {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}},
                         skip=set(), location_ok=PF.location_ok, full=True)
    assert len(jobs) == 24 and "R5" not in {j.id for j in jobs} and "R24" in {j.id for j in jobs}
    assert "no link, unknown (R0124147)" in capsys.readouterr().out


def test_list_multi_location_text_left_empty():
    def two_locs(body, d):
        for p in d.get("jobPostings") or []:
            p["locationsText"] = "2 Locations"
    c, _ = make_client(total=1, mutate=two_locs)
    [j] = workday.fetch(c, {"name": "Acme", "endpoint": EP, "india_facet": {"param": "c", "id": "IN"}},
                        skip=set(), location_ok=PF.location_ok, full=True)
    assert j.locations == []
