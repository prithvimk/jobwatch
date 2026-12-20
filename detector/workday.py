"""Workday CXS adapter: one generic fetcher, per-company config from boards.yaml (endpoint, india_facet).

Facts this relies on (checked live 2026-11-21):
- Every Workday call is serialized and paced (throttling is per source IP across all tenants).
  Uses the shared plain `curl_cffi` Session (no impersonation).
- (2026-12-20) That 429 is not a rate limit: *.myworkdayjobs.com sits behind Cloudflare, and the 429
  is a Cloudflare managed-challenge page (`cf-mitigated: challenge`, "Enable JavaScript and cookies
  to continue", no Retry-After). From one home IP, Windows curl (Schannel TLS) got 200 while Python
  (OpenSSL) on the same PC and Linux curl/httpx (OpenSSL) on the home server and on GitHub Actions
  were challenged on most tenants, including after hours with no traffic. Waiting or backing off
  does not clear it, so a challenge is reported as such rather than as "HTTP 429".
- `POST .../jobs` returns postings newest first (`postedOn`: "Posted Today", "Posted Yesterday", ...),
  20 per page, and `total` only on the offset-0 page. So a normal pass reads pages only until one
  has nothing unseen or pending; each board also gets a full sweep about once an hour as a safety net (run.FULL_SWEEP_EVERY).
- Tenants filter India either by a country facet (`india_facet` in boards.yaml) or only by city
  location facets. For the latter, the allowed-city location values are read from each pass's first
  response, and North India cities are left out at the source.
- `GET .../wday/cxs/{tenant}/{site}{externalPath}` gives `startDate` (the stated posting date),
  `location` + `additionalLocations`, `canApply` and `externalUrl`; it 404s once a posting closes.
  The public JD page is a JS shell that returns 200 even for closed postings, so the detail API is
  the liveness authority.
"""

from __future__ import annotations

import re
import time
from urllib.parse import urlsplit

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from detector.sources import Job

PAGE = 20
PACE_S = 1.0               # seconds between Workday requests (all tenants share one IP budget)
HEADERS = {"Accept": "application/json", "Accept-Language": "en-US"}
_last_call = 0.0


class WorkdayError(RuntimeError):
    pass


def _request(c: requests.Session, url: str, body: dict | None = None) -> requests.Response:
    """Paced GET or JSON POST via the shared curl_cffi Session."""
    global _last_call
    wait = PACE_S - (time.monotonic() - _last_call)
    if wait > 0:
        time.sleep(wait)
    try:
        if body is not None:
            return c.post(url, json=body, headers=HEADERS, timeout=30, allow_redirects=True, impersonate="chrome")
        return c.get(url, headers=HEADERS, timeout=30, allow_redirects=True, impersonate="chrome")
    finally:
        _last_call = time.monotonic()


def challenged(code: int, text: str) -> bool:
    """A Cloudflare bot-challenge page (served as 403 or 429), not a real answer or a rate limit."""
    return code in (403, 429) and ("/cdn-cgi/challenge-platform/" in text
                                   or "Enable JavaScript and cookies to continue" in text)


def _status(code: int, text: str) -> str:
    return f"HTTP {code} Cloudflare bot challenge" if challenged(code, text) else f"HTTP {code}"


def _json(c: requests.Session, url: str, body: dict | None = None) -> dict:
    r = _request(c, url, body)
    if r.status_code != 200:
        raise WorkdayError(f"{_status(r.status_code, r.text)} from {url.split('/wday/')[0]}")
    return r.json()


def urls(endpoint: str) -> tuple[str, str]:
    """(cxs base, public base) from the boards.yaml endpoint .../wday/cxs/{tenant}/{site}/jobs."""
    parts = urlsplit(endpoint)
    _, _, tenant, site, _ = parts.path.strip("/").split("/")
    cxs = f"{parts.scheme}://{parts.netloc}/wday/cxs/{tenant}/{site}"
    if parts.netloc.endswith("myworkdaysite.com"):
        return cxs, f"{parts.scheme}://{parts.netloc}/recruiting/{tenant}/{site}"
    return cxs, f"{parts.scheme}://{parts.netloc}/{site}"


def city_facets(facets: list, location_ok) -> dict[str, list[str]]:
    """Location-facet values for allowed Indian cities: {facetParameter: [ids]}."""
    out: dict[str, list[str]] = {}

    def walk(values, param):
        for v in values or []:
            p = v.get("facetParameter") or param
            if "id" in v and location_ok(v.get("descriptor") or ""):
                out.setdefault(p, []).append(v["id"])
            walk(v.get("values"), p)

    for f in facets:
        if "location" in (f.get("facetParameter") or "").lower():
            walk(f.get("values"), f.get("facetParameter"))
    return out


def job_id(path: str) -> str:
    """Stable id: the requisition suffix of externalPath (survives title edits), else the path."""
    tail = path.rstrip("/").rsplit("/", 1)[-1]
    return tail.rsplit("_", 1)[-1] if "_" in tail else path


def fetch(c: requests.Session, board: dict, skip: set[str], location_ok, full: bool) -> list[Job]:
    """skip = IDs needing no further look (seen and not pending). full = enumerate every page."""
    name = board["name"]
    cxs, public = urls(board["endpoint"])
    if board.get("india_facet"):
        facets = {board["india_facet"]["param"]: [board["india_facet"]["id"]]}
    else:
        first = _json(c, f"{cxs}/jobs", {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        facets = city_facets(first.get("facets") or [], location_ok)
        if not facets:
            raise WorkdayError("no India location facet found")
    out, offset, total = [], 0, None
    while True:
        d = _json(c, f"{cxs}/jobs", {"appliedFacets": facets, "limit": PAGE, "offset": offset, "searchText": ""})
        if total is None:
            total = d.get("total") or 0
        page = d.get("jobPostings") or []
        fresh = 0
        for p in page:
            path = p.get("externalPath")
            if not path or not p.get("title"):
                # Seen live (LSEG, Citi): a row holding only bulletFields, no title or link, likely a
                # posting mid-edit. It can't be linked or alerted, so it is logged as unknown, not guessed.
                print(f"{name}: Workday list row with no link, unknown "
                      f"({', '.join(map(str, p.get('bulletFields') or [])) or 'no req id'})")
                continue

            jid = job_id(path)
            loc = p.get("locationsText") or ""
            out.append(Job(
                board=name, id=jid, title=p["title"].strip(),
                locations=[] if re.fullmatch(r"\d+ Locations", loc) else [loc],  # detail fills multi-location
                url=f"{public}{path}", apply_url=f"{public}{path}/apply", posted_at=None,
                req_id=(p.get("bulletFields") or [None])[0], check_urls=[f"{cxs}{path}"],
            ))
            fresh += jid not in skip
        offset += len(page)
        if not page or offset >= total or (not full and fresh == 0):
            return out


def enrich(c: requests.Session, job: Job) -> None:
    """Detail API: stated posting date, every location, canonical URLs. Raises if the posting is gone."""
    info = _json(c, job.check_urls[0])["jobPostingInfo"]
    job.posted_at = info.get("startDate") or job.posted_at
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    job.locations = [l for l in locs if l] or job.locations
    if info.get("externalUrl"):
        job.url, job.apply_url = info["externalUrl"], info["externalUrl"] + "/apply"
    job.open = bool(info.get("canApply", True))
    from detector.jd import html_to_text
    job.jd = html_to_text(info.get("jobDescription")) or job.jd


def live(c: requests.Session, job: Job) -> tuple[bool, str]:
    if not getattr(job, "open", True):
        return False, "detail API says canApply=false"
    for label, url in (("JD", job.url), ("apply", job.apply_url)):
        try:
            r = _request(c, url)
        except RequestException as e:
            return False, f"{label} {type(e).__name__}"
        if r.status_code != 200:
            return False, f"{label} {_status(r.status_code, r.text)}"
    return True, "detail API open; JD and apply pages load"
