"""Public careers-page APIs (Greenhouse, Lever, Ashby). Unauthenticated, read-only, built for syndication."""
from __future__ import annotations

import html
import time
from typing import Any, Callable

import httpx
from bs4 import BeautifulSoup

from ..models import RawJob

UA = {"User-Agent": "internagent/0.1 (personal job tracker)"}


def _html_to_text(s: str) -> str:
    if not s:
        return ""
    return BeautifulSoup(html.unescape(s), "html.parser").get_text("\n").strip()


def parse_greenhouse(company: str, slug: str, data: dict[str, Any]) -> list[RawJob]:
    out = []
    for j in data.get("jobs", []):
        out.append(RawJob(
            source="greenhouse", channel="ats", source_job_id=f"{slug}:{j.get('id')}",
            url=j.get("absolute_url"), title=j.get("title", ""), company=company,
            location=(j.get("location") or {}).get("name", ""), jd_text=_html_to_text(j.get("content", "")),
            raw_ref=f"greenhouse:{slug}", posted_at=j.get("updated_at"),
        ))
    return out


def parse_lever(company: str, slug: str, data: list[dict[str, Any]]) -> list[RawJob]:
    out = []
    for j in data:
        cats = j.get("categories") or {}
        lists = "\n".join(f"{l.get('text','')}\n{_html_to_text(l.get('content',''))}" for l in j.get("lists", []))
        jd = "\n\n".join(x for x in [j.get("descriptionPlain", ""), lists, j.get("additionalPlain", "")] if x)
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        out.append(RawJob(
            source="lever", channel="ats", source_job_id=f"{slug}:{j.get('id')}", url=j.get("hostedUrl"),
            title=j.get("text", ""), company=company, location=loc or "", jd_text=jd.strip(),
            raw_ref=f"lever:{slug}", posted_at=str(j.get("createdAt") or ""),
        ))
    return out


def parse_ashby(company: str, slug: str, data: dict[str, Any]) -> list[RawJob]:
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [a.get("location", "") for a in j.get("secondaryLocations") or []]
        loc = ", ".join(x for x in locs if x) + (" (Remote)" if j.get("isRemote") else "")
        jd = j.get("descriptionPlain") or _html_to_text(j.get("descriptionHtml", ""))
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        out.append(RawJob(
            source="ashby", channel="ats", source_job_id=f"{slug}:{j.get('id')}", url=j.get("jobUrl"),
            title=j.get("title", ""), company=company, location=loc, jd_text=jd, stipend_text=comp,
            raw_ref=f"ashby:{slug}", posted_at=j.get("publishedAt"),
        ))
    return out


ENDPOINTS: dict[str, tuple[Callable[[str], str], Callable[..., list[RawJob]]]] = {
    "greenhouse": (lambda s: f"https://boards-api.greenhouse.io/v1/boards/{s}/jobs?content=true", parse_greenhouse),
    "lever": (lambda s: f"https://api.lever.co/v0/postings/{s}?mode=json", parse_lever),
    "ashby": (lambda s: f"https://api.ashbyhq.com/posting-api/job-board/{s}?includeCompensation=true", parse_ashby),
}


def fetch_company(company: dict[str, str], client: httpx.Client | None = None) -> list[RawJob]:
    ats, slug, name = company["ats"], company["slug"], company["name"]
    url_fn, parser = ENDPOINTS[ats]
    own = client is None
    client = client or httpx.Client(timeout=30, headers=UA, follow_redirects=True)
    try:
        for attempt in range(3):
            try:
                r = client.get(url_fn(slug))
                if r.status_code == 404 and ats == "lever":
                    r = client.get(f"https://api.eu.lever.co/v0/postings/{slug}?mode=json")
                r.raise_for_status()
                return parser(name, slug, r.json())
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                if attempt == 2 or (isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500 and e.response.status_code != 429):
                    raise
                time.sleep(2 ** attempt * 2)
    finally:
        if own:
            client.close()
    return []
