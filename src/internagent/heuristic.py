"""No-LLM extraction: rules over the JD text, used when llm.provider is `none` or Ollama is unreachable.

Produces the same `JobPosting` the LLM extractor does, so gates and scoring are unchanged. Everything it
reports is a verbatim span of the JD (quote-grounded by construction). What it cannot do is understand
context: it finds skills you have aliases for, not skills you have never listed, and it skips deadlines
and the written rationale.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .eligibility import batch_years_in_text
from .models import JobPosting, RedFlag, Requirement, Stipend
from .normalize import normalize_ws

PROMPT_VERSION = "heuristic-v1"

OPTIONAL_MARKER = re.compile(r"nice[- ]to[- ]have|good[- ]to[- ]have|preferred|bonus|\bplus\b|desirable|optional|an advantage|a plus", re.I)
REQUIRED_HEADING_START = re.compile(r"\s*(requirements?|qualifications?|what you(?:'|’)ll need|must[- ]have|who you are|skills? required|eligibility)\b", re.I)
OPTIONAL_HEADING_START = re.compile(r"\s*(nice[- ]to[- ]have|good[- ]to[- ]have|preferred|bonus|plus points?)\b", re.I)
SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

_AMOUNT = r"(\d{1,3}(?:,\d{2,3})+|\d+(?:\.\d+)?)\s*(k|K|thousand)?"
_CURRENCY = r"(?:₹|rs\.?|inr)\s*"
_PERIOD = r"\s*(?:/|per\s+|a\s+|p\.?\s?)\s*(?:month|mo|mth|m)\b|\s*pm\b"
STIPEND_RE = re.compile(rf"{_CURRENCY}{_AMOUNT}(?:\s*(?:-|–|to)\s*(?:{_CURRENCY})?{_AMOUNT})?(?:{_PERIOD})", re.I)
UNPAID_RE = re.compile(r"\bunpaid\b|no stipend|without (?:a )?stipend|stipend:?\s*(?:nil|none|n/a)", re.I)
DURATION_RE = re.compile(r"(\d+(?:\.\d+)?)(?:\s*(?:-|–|to)\s*(\d+(?:\.\d+)?))?\s*(months?|weeks?)\b", re.I)
PPO_RE = re.compile(r"\bPPO\b|pre[- ]?placement offer|full[- ]time (?:offer|conversion|employment)|convert(?:ed)? to (?:a )?full[- ]time", re.I)
MENTOR_RE = re.compile(r"\bmentor\w*", re.I)
DEGREE_RE = re.compile(r"b\.?\s?tech|b\.?e\b|bachelor\w*|m\.?\s?tech|master\w*|ph\.?d|\bmba\b|undergrad\w*|postgrad\w*", re.I)
EXPERIENCE_RE = re.compile(r"\d+(?:\.\d+)?\s*\+?\s*(?:years?|yrs?)\b[^.\n]{0,40}(?:experience|exp\b)|(?:experience)[^.\n]{0,30}\d+\s*\+?\s*(?:years?|yrs?)", re.I)
FEE_RE = re.compile(r"registration fee|security deposit|(?:pay|payment of)[^.\n]{0,20}\bfee\b|training fee|processing fee", re.I)
COMMISSION_RE = re.compile(r"commission[- ]only|only commission|incentive[- ]based only", re.I)


def _sentences(hay: str) -> list[str]:
    return [s.strip() for s in SENTENCE_SPLIT.split(hay) if s.strip()]


def _clip(span: str, limit: int = 200) -> str:
    return span if len(span) <= limit else span[:limit].rsplit(" ", 1)[0]


def _skill_regex(alias: str) -> Optional[re.Pattern[str]]:
    a = alias.strip().lower()
    if len(a) < 2:                      # single letters ("c") match far too much English
        return None
    return re.compile(rf"(?<![a-z0-9]){re.escape(a)}(?![a-z0-9])")


def _stipend(jd: str) -> Stipend:
    hay = re.sub(r"\s+", " ", jd)
    m = STIPEND_RE.search(hay)
    if m:
        def to_int(num: str, k: Optional[str]) -> int:
            value = float(num.replace(",", ""))
            return int(value * 1000) if k else int(value)
        lo = to_int(m.group(1), m.group(2))
        hi = to_int(m.group(3), m.group(4)) if m.group(3) else lo
        return Stipend(min_inr_month=min(lo, hi), max_inr_month=max(lo, hi), unpaid=False, quote=normalize_ws(m.group(0)))
    u = UNPAID_RE.search(hay)
    if u:
        return Stipend(unpaid=True, quote=normalize_ws(u.group(0)))
    return Stipend()


def _duration_months(jd: str) -> Optional[float]:
    m = DURATION_RE.search(jd)
    if not m:
        return None
    n = float(m.group(2) or m.group(1))        # upper end of a range
    return n if m.group(3).lower().startswith("month") else round(n / 4.345, 1)


def _work_mode(location: str, jd: str) -> str:
    text = f"{location}\n{jd[:1500]}".lower()
    if "hybrid" in text:
        return "hybrid"
    if "remote" in text or "work from home" in text:
        return "remote"
    if re.search(r"on[- ]?site|in[- ]office|work from office", text):
        return "onsite"
    return "unknown"


def _skill_requirements(sentences: list[str], aliases: dict[str, list[str]]) -> list[Requirement]:
    """One requirement per canonical skill, quoting the sentence of its first mention.

    A sentence counts as optional if it carries a nice-to-have marker, or sits under a heading that does.
    """
    optional_section = False
    first_hit: dict[str, tuple[str, bool]] = {}
    patterns = {canon: [p for a in {canon, *al} if (p := _skill_regex(a))] for canon, al in aliases.items()}
    for sentence in sentences:
        if REQUIRED_HEADING_START.match(sentence):
            optional_section = False
        elif OPTIONAL_HEADING_START.match(sentence) and (len(sentence) < 40 or sentence.rstrip().endswith(":")):
            optional_section = True            # a heading such as "Nice to have:" covers the lines below it
        is_optional = optional_section or bool(OPTIONAL_MARKER.search(sentence))
        lowered = sentence.lower()
        for canon, pats in patterns.items():
            if canon not in first_hit and any(p.search(lowered) for p in pats):
                first_hit[canon] = (_clip(sentence), is_optional)
    return [Requirement(kind="skill", value=canon, required=not optional, quote=quote)
            for canon, (quote, optional) in first_hit.items()]


def extract(title: str, company: str, location: str, jd_text: str, profile: dict[str, Any]) -> JobPosting:
    sentences = _sentences(jd_text)
    title_key = normalize_ws(title)
    # The title line often repeats in the JD ("Machine Learning Intern - Acme"); it is a role name, not a requirement.
    body = [x for x in sentences if not (title_key and normalize_ws(x).startswith(title_key))]
    requirements = _skill_requirements(body, profile.get("skill_aliases", {}))

    degree_sentence = next((x for x in sentences if DEGREE_RE.search(x)), None)
    if degree_sentence:
        requirements.append(Requirement(kind="degree", value=DEGREE_RE.search(degree_sentence).group(0),  # type: ignore[union-attr]
                                        required=not OPTIONAL_MARKER.search(degree_sentence), quote=_clip(degree_sentence)))
    experience_sentence = next((x for x in sentences if EXPERIENCE_RE.search(x)), None)
    if experience_sentence:
        found = EXPERIENCE_RE.search(experience_sentence).group(0)  # type: ignore[union-attr]
        requirements.append(Requirement(kind="experience", value=found[:40],
                                        required=not OPTIONAL_MARKER.search(experience_sentence), quote=_clip(experience_sentence)))

    flat = re.sub(r"\s+", " ", jd_text)
    red_flags = [RedFlag(type="fee", quote=m.group(0)) for m in FEE_RE.finditer(flat)][:1]
    red_flags += [RedFlag(type="commission_only", quote=m.group(0)) for m in COMMISSION_RE.finditer(flat)][:1]

    return JobPosting(
        title=title, company=company,
        locations=[location] if location else [],
        work_mode=_work_mode(location, jd_text),   # type: ignore[arg-type]
        stipend=_stipend(jd_text),
        duration_months=_duration_months(jd_text),
        employment_type="internship" if re.search(r"\bintern", title, re.I) else "unknown",
        eligible_grad_years=sorted(batch_years_in_text(jd_text)),
        requirements=requirements,
        ppo_mentioned=bool(PPO_RE.search(flat)),
        mentorship_mentioned=bool(MENTOR_RE.search(flat)),
        red_flags=red_flags,
        summary=" ".join(sentences[:2])[:300],
    )
