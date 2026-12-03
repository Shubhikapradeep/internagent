"""Hard gates in plain Python. Missing evidence -> `unknown`, never `eligible` by default for critical gates."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from .models import Eligibility as E
from .models import GateResult, JobPosting

BATCH_RE = re.compile(r"\b(20[2-3]\d)\b(?=[^.\n]{0,40}\b(batch|graduat\w*|pass(?:ing)?[ -]?out|grads?)\b)|\b(batch|graduat\w*|pass(?:ing)?[ -]?out)\b[^.\n]{0,30}?\b(20[2-3]\d)\b", re.I)
PG_ONLY = re.compile(r"\b(master'?s|m\.?\s?tech|m\.?s\.?|ph\.?d|mba|postgrad)", re.I)
INDIA_RE = re.compile(r"\b(india|bengaluru|bangalore|hyderabad|pune|chennai|mumbai|delhi|gurgaon|gurugram|noida|kolkata|ahmedabad)\b", re.I)
# JD says remote work is limited to certain countries / needs local work authorisation.
REMOTE_RESTRICTED_RE = re.compile(
    r"(authori[sz]ed|eligible|legally entitled|permitted)\s+to\s+work\s+in\s+(the\s+)?(u\.?s\.?a?\.?|united states|uk|united kingdom|canada|eu|european union|ireland|germany)"
    r"|(must|need to|required to)\s+(be\s+)?(located|based|reside|live|resident)\w*\s+(in|within)\s+(the\s+)?(u\.?s\.?a?\.?|united states|uk|united kingdom|canada|europe|eu)"
    r"|\b(u\.?s\.?|uk|canada|europe)[- ]only\b|\bresidents? of the (u\.?s\.?|united states)\b", re.I)
# JD says people outside the hiring country can apply.
REMOTE_OPEN_RE = re.compile(
    r"(open to|accept(?:ing)?|welcome|consider(?:ing)?)\s+(applicants?|candidates?|applications?)\s+(from\s+)?(anywhere|worldwide|around the world|globally|all countries|any country|international|outside)"
    r"|work\s+from\s+anywhere|(anywhere|any (?:location|country)) in the world|international (applicants?|candidates?|applications?)"
    r"|remote[^.\n]{0,25}\b(worldwide|global(?:ly)?|anywhere|india|apac|asia)\b|\b(worldwide|global(?:ly)?)\b[^.\n]{0,20}remote", re.I)
# Backup scan for postgraduate-only roles, independent of what the LLM extracted.
PG_TERMS = re.compile(r"\b(mba|pgdm|post[- ]?graduate|master['\u2019\u2018`]?s|masters|m\.?\s?tech|m\.s\.?|m\.?sc|ph\.?\s?d|doctoral|doctorate)\b|\bms (?:in|degree)\b", re.I)
UG_TERMS = re.compile(r"\bb\.?\s?tech\b|\bb\.e\b|\bbe (?:in|degree)\b|bachelor|undergrad\w*|\bb\.?\s?sc\b|\bbs (?:in|degree)\b|\bb\.s\.?\b", re.I)
PG_REQUIREMENT_CUES = re.compile(r"\b(must|required?|requires?|only|eligib\w*|pursuing|enrolled|currently|candidates?|applicants?|graduating|graduates?|program(?:me)?|seeking|open to|students?|interns?)\b", re.I)
PG_NOT_A_REQUIREMENT = re.compile(r"\b(preferred|preferably|a plus|bonus|nice[- ]to[- ]have|advantage|desirable|optional|also welcome|welcome|encouraged)\b|or equivalent (?:practical )?(?:experience|degree|qualification)|our (?:ceo|founders?|team|leadership|engineers)|\b(?:alumni|professors?|faculty|founded by|led by)\b", re.I)


def postgraduate_only_quote(jd: str) -> str | None:
    """A JD sentence that restricts the role to MBA / master's / PhD candidates, or None.

    A sentence counts only if it names a postgraduate credential, reads as a requirement, does not also accept a
    bachelor's / B.Tech, and is not framed as preferred or about the company's own people.
    """
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", jd or ""):
        text = sentence.strip()
        if (PG_TERMS.search(text) and PG_REQUIREMENT_CUES.search(text)
                and not UG_TERMS.search(text) and not PG_NOT_A_REQUIREMENT.search(text)):
            return text if len(text) <= 180 else text[:180].rsplit(" ", 1)[0]
    return None


UG = re.compile(r"\b(b\.?\s?tech|b\.?e\.?|bachelor|undergrad|any (engineering|degree|graduate)|students?)\b", re.I)


BATCH_WORDS = re.compile(r"batch|graduat\w*|pass(?:ing)?[ -]?out|grads?|class of", re.I)
YEAR_RANGE_RE = re.compile(r"\b(20[2-3]\d)\s*[/\-\u2013]\s*(20[2-3]\d|[2-3]\d)\b")


def batch_years_in_text(jd: str) -> set[int]:
    """Years the text names as batch / graduation years, including ranges like '2027/28' or '2027-2028'."""
    years = set()
    for m in BATCH_RE.finditer(jd or ""):
        y = m.group(1) or m.group(4)
        if y:
            years.add(int(y))
    for m in YEAR_RANGE_RE.finditer(jd or ""):
        window = (jd or "")[max(0, m.start() - 60): m.end() + 60]
        if BATCH_WORDS.search(window):
            first = int(m.group(1))
            last = int(m.group(2)) if len(m.group(2)) == 4 else first // 100 * 100 + int(m.group(2))
            if first <= last <= first + 5:
                years.update(range(first, last + 1))
    return years


def gates(p: JobPosting, jd_text: str, profile: dict[str, Any], today: date | None = None) -> list[GateResult]:
    today = today or date.today()
    gy = int(profile["grad_year"])
    out: list[GateResult] = []

    # 1. Graduation year (critical)
    years = set(p.eligible_grad_years) | {int(r.value) for r in p.requirements if r.kind == "grad_year" and r.value.isdigit()}
    text_years = batch_years_in_text(jd_text)
    if years:
        st = E.eligible if gy in years else E.ineligible
        out.append(GateResult(gate="grad_year", status=st, reason=f"stated batches {sorted(years)}"))
    elif text_years:
        st = E.eligible if gy in text_years else E.ineligible
        out.append(GateResult(gate="grad_year", status=st, reason=f"batch years in text {sorted(text_years)}"))
    else:
        out.append(GateResult(gate="grad_year", status=E.unknown, reason="no batch/graduation year stated - verify before applying"))

    # 2. Degree
    deg = [r for r in p.requirements if r.kind == "degree" and r.required]
    pg_quote = postgraduate_only_quote(jd_text)
    if pg_quote:
        out.append(GateResult(gate="degree", status=E.ineligible, reason=f'postgraduate-only per the JD text: "{pg_quote}"'))
    elif not deg:
        out.append(GateResult(gate="degree", status=E.eligible, reason="no degree restriction stated"))
    else:
        txt = " ".join(f"{r.value} {r.quote}" for r in deg)
        if UG.search(txt):
            out.append(GateResult(gate="degree", status=E.eligible, reason=f"accepts: {deg[0].value}"))
        elif PG_ONLY.search(txt):
            out.append(GateResult(gate="degree", status=E.ineligible, reason=f"postgraduate only: {deg[0].value}"))
        else:
            out.append(GateResult(gate="degree", status=E.unknown, reason=f"unclear degree requirement: {deg[0].value}"))

    # 3. Location (critical)
    ok = [x.lower() for x in profile.get("locations_ok", [])] + [x.lower() for x in profile.get("locations_relocate", [])]
    locs = " | ".join(p.locations).lower()
    if p.work_mode == "remote" or "remote" in locs:
        region_limited = re.search(r"\b(us|usa|united states|uk|europe|canada|emea|americas)\b[- ]?(only|based)?", locs) is not None
        restriction = REMOTE_RESTRICTED_RE.search(jd_text or "")
        open_phrase = REMOTE_OPEN_RE.search(f"{locs}\n{jd_text or ''}")
        if INDIA_RE.search(locs):
            out.append(GateResult(gate="location", status=E.eligible, reason=f"remote/India: {locs}"))
        elif region_limited or restriction:
            why = restriction.group(0) if restriction else locs
            out.append(GateResult(gate="location", status=E.ineligible, reason=f"remote but limited to another region: {why}"))
        elif open_phrase:
            out.append(GateResult(gate="location", status=E.eligible, reason=f"remote, accepts international applicants: \"{open_phrase.group(0)}\""))
        else:
            out.append(GateResult(gate="location", status=E.unknown,
                                  reason="remote outside India: no statement that international applications are accepted - verify before applying"))
    elif not locs.strip():
        out.append(GateResult(gate="location", status=E.unknown, reason="location not stated"))
    elif any(c in locs for c in ok) or "india" in locs:
        out.append(GateResult(gate="location", status=E.eligible, reason=locs))
    else:
        out.append(GateResult(gate="location", status=E.ineligible, reason=f"outside your locations: {locs}"))

    # 4. Deadline
    if p.deadline:
        try:
            d = date.fromisoformat(p.deadline[:10])
            out.append(GateResult(gate="deadline", status=E.eligible if d >= today else E.ineligible,
                                  reason=f"deadline {d.isoformat()}"))
        except ValueError:
            out.append(GateResult(gate="deadline", status=E.unknown, reason=f"unparseable deadline {p.deadline}"))
    else:
        out.append(GateResult(gate="deadline", status=E.eligible, reason="no deadline stated"))

    # 5. Type: you can't join a full-time role before graduating in 2028
    if p.employment_type == "full_time" and "intern" not in p.title.lower():
        out.append(GateResult(gate="type", status=E.ineligible, reason="full-time role (you graduate 2028)"))
    else:
        out.append(GateResult(gate="type", status=E.eligible, reason=p.employment_type))
    return out


CRITICAL = {"grad_year", "location"}


def overall(results: list[GateResult]) -> E:
    if any(g.status == E.ineligible for g in results):
        return E.ineligible
    if any(g.status == E.unknown for g in results):
        return E.unknown
    return E.eligible
