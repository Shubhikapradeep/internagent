"""Job-alert emails -> stub RawJobs. Reads YOUR inbox (Gmail API, read-only) or exported .eml files.

Parsers are heuristic: alert email layouts change. Every parser is fixture-tested; when one returns
nothing for an email that clearly had jobs, the raw email id is logged so you can add a fixture and fix it.
PROOF OF CONCEPT: run `agent email-test path/to/alert.eml` on 10 real alerts per sender before trusting it.
"""
from __future__ import annotations

import base64
import email
import re
from email import policy
from pathlib import Path
from typing import Iterable

from bs4 import BeautifulSoup

from ..models import RawJob
from ..normalize import LINKEDIN_JOB, INTERNSHALA_JOB

GENERIC_LINK = re.compile(r"https?://[^\s\"'<>]+", re.I)


def _lines_near(a_tag, max_lines: int = 4) -> list[str]:
    """Collect short text lines in the nearest container around a link (title/company/location usually sit there)."""
    node = a_tag
    for _ in range(4):
        if node.parent is None:
            break
        node = node.parent
        text = node.get_text("\n", strip=True)
        lines = [l for l in text.split("\n") if 1 < len(l) < 120]
        if len(lines) >= 2:
            return lines[:max_lines]
    return [a_tag.get_text(" ", strip=True)]


def parse_linkedin(html_body: str, ref: str) -> list[RawJob]:
    soup = BeautifulSoup(html_body, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        m = LINKEDIN_JOB.search(a["href"])
        if not m or m.group(1) in seen:
            continue
        lines = _lines_near(a)
        title = a.get_text(" ", strip=True) or (lines[0] if lines else "")
        if not title or title.lower() in {"view job", "apply", "see all jobs", "view all jobs"}:
            # anchor wraps an image/button; take first line of container instead
            title = lines[0] if lines else ""
        rest = [l for l in lines if l != title]
        company = rest[0] if rest else ""
        location = rest[1] if len(rest) > 1 else ""
        if "·" in company and not location:
            company, _, location = (x.strip() for x in company.partition("·"))
        seen.add(m.group(1))
        out.append(RawJob(source="linkedin", channel="email", source_job_id=m.group(1),
                          url=f"https://www.linkedin.com/jobs/view/{m.group(1)}",
                          title=title, company=company, location=location, raw_ref=ref))
    return out


def parse_internshala(html_body: str, ref: str) -> list[RawJob]:
    soup = BeautifulSoup(html_body, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        m = INTERNSHALA_JOB.search(a["href"])
        if not m or m.group(1).lower() in seen:
            continue
        lines = _lines_near(a, 6)
        title = a.get_text(" ", strip=True) or (lines[0] if lines else "")
        rest = [l for l in lines if l != title]
        company = rest[0] if rest else ""
        location = next((l for l in rest if re.search(r"bangalore|bengaluru|remote|work from home|delhi|mumbai|hyderabad|pune|chennai", l, re.I)), "")
        stipend = next((l for l in rest if re.search(r"₹|inr|stipend|/month", l, re.I)), "")
        seen.add(m.group(1).lower())
        out.append(RawJob(source="internshala", channel="email", source_job_id=m.group(1).lower(),
                          url=f"https://internshala.com/internship/detail/{m.group(1)}",
                          title=title, company=company, location=location, stipend_text=stipend, raw_ref=ref))
    return out


def parse_generic(html_body: str, sender: str, ref: str) -> list[RawJob]:
    """Naukri / Unstop / Wellfound / AnitaB: keep links that look like job pages; title = anchor text."""
    soup = BeautifulSoup(html_body, "html.parser")
    patterns = {
        "naukri": re.compile(r"naukri\.com/(job-listings|campus)", re.I),
        "unstop": re.compile(r"unstop\.com/(internships|jobs|hackathons|competitions)/", re.I),
        "wellfound": re.compile(r"wellfound\.com/(jobs|company/[^/]+/jobs)/", re.I),
        "anitab": re.compile(r"jobs\.anitab\.org/companies/[^/]+/jobs/", re.I),
    }
    src = next((k for k in patterns if k in sender.lower()), None)
    if not src:
        return []
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        if patterns[src].search(a["href"]) and a["href"] not in seen:
            title = a.get_text(" ", strip=True)
            if len(title) < 4:
                continue
            seen.add(a["href"])
            lines = [l for l in _lines_near(a) if l != title]
            out.append(RawJob(source=src, channel="email", url=a["href"], title=title,
                              company=lines[0] if lines else "", location=lines[1] if len(lines) > 1 else "", raw_ref=ref))
    return out


def parse_message(sender: str, html_body: str, ref: str) -> list[RawJob]:
    s = sender.lower()
    if "linkedin" in s:
        return parse_linkedin(html_body, ref)
    if "internshala" in s:
        return parse_internshala(html_body, ref)
    return parse_generic(html_body, s, ref)


def _html_from_email(msg: email.message.EmailMessage) -> str:
    part = msg.get_body(preferencelist=("html", "plain"))
    if part is None:
        return ""
    body = part.get_content()
    if part.get_content_type() == "text/plain":
        body = "".join(f'<a href="{u}">{u}</a><br>' for u in GENERIC_LINK.findall(body))
    return body


def from_eml_files(paths: Iterable[Path]) -> list[RawJob]:
    out = []
    for p in paths:
        msg = email.message_from_bytes(Path(p).read_bytes(), policy=policy.default)
        out += parse_message(str(msg.get("From", "")), _html_from_email(msg), f"eml:{Path(p).name}")
    return out


# ---------------- Gmail API ----------------
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def gmail_service(credentials_file: Path, token_file: Path, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES) if token_file.exists() else None
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except Exception:
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise RuntimeError("Gmail token missing or expired. Run `agent gmail-auth` once.")
        flow = InstalledAppFlow.from_client_secrets_file(str(credentials_file), SCOPES)
        creds = flow.run_local_server(port=0)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json())
    token_file.chmod(0o600)
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def from_gmail(service, query: str, seen_ids: set[str], max_messages: int = 100) -> tuple[list[RawJob], list[str]]:
    """Returns (jobs, processed_message_ids). Only messages not in seen_ids are fetched."""
    resp = service.users().messages().list(userId="me", q=query, maxResults=max_messages).execute()
    jobs, done = [], []
    for m in resp.get("messages", []):
        if m["id"] in seen_ids:
            continue
        raw = service.users().messages().get(userId="me", id=m["id"], format="raw").execute()
        msg = email.message_from_bytes(base64.urlsafe_b64decode(raw["raw"]), policy=policy.default)
        jobs += parse_message(str(msg.get("From", "")), _html_from_email(msg), f"gmail:{m['id']}")
        done.append(m["id"])
    return jobs, done
