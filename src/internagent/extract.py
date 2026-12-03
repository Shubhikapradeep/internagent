"""P1: JD text -> JobPosting. Every requirement must quote the JD verbatim, or it is dropped."""
from __future__ import annotations

from datetime import date

import re

from .eligibility import batch_years_in_text
from .llm import LLM
from .models import JobPosting
from .normalize import normalize_ws

PROMPT_VERSION = "p1-v1"

SYSTEM = f"""You extract structured facts from an internship/job description for a candidate-matching system.
Rules:
- Use ONLY the job description text. Never infer facts that are not written.
- Every requirement and red flag MUST include `quote`: an exact, verbatim span copied from the text (5-200 chars).
- eligible_grad_years: only years/batches explicitly stated as eligible (e.g. "2027 and 2028 batch" -> [2027, 2028]). Empty if not stated.
- Stipend: convert to INR per month when the text states an amount (e.g. "INR 6 LPA" for interns is not a stipend; "₹40,000/month" -> 40000). If text says unpaid/no stipend set unpaid=true.
- deadline: ISO YYYY-MM-DD only if a date is explicitly stated. Today is {date.today().isoformat()}.
- requirement.required = false for "nice to have", "preferred", "bonus", "plus".
- Skills: one requirement per distinct skill, value lowercase short name (e.g. "python", "pytorch", "react", "sql").
- summary: 2 plain sentences on what the intern will do."""


# A red flag's quote must actually say what its label claims, not merely exist somewhere in the JD.
RED_FLAG_EVIDENCE = {
    "unpaid": re.compile(r"unpaid|no stipend|without (?:a )?stipend|volunteer|stipend:?\s*(?:nil|none|n/a)", re.I),
    "fee": re.compile(r"\bfee\b|deposit|pay(?:ment)? (?:of|to|for)|charges?", re.I),
    "commission_only": re.compile(r"commission", re.I),
}


def ground(posting: JobPosting, jd_text: str) -> tuple[JobPosting, int]:
    """Drop anything the JD text does not support. Returns (posting, dropped_count).

    - requirements / red flags whose quote is not in the JD
    - red flags whose quote does not match their label (e.g. type 'unpaid' with an unrelated sentence)
    - eligible_grad_years that no batch/graduation phrase in the JD states (they have no quote to check, and an
      invented year would turn the 'unknown' graduation gate into 'eligible')
    """
    hay = normalize_ws(jd_text)
    keep, dropped = [], 0
    for r in posting.requirements:
        if r.quote and normalize_ws(r.quote) in hay:
            keep.append(r)
        else:
            dropped += 1
    posting.requirements = keep
    flags = [f for f in posting.red_flags
             if f.quote and normalize_ws(f.quote) in hay and (f.type not in RED_FLAG_EVIDENCE or RED_FLAG_EVIDENCE[f.type].search(f.quote))]
    dropped += len(posting.red_flags) - len(flags)
    posting.red_flags = flags
    stated_years = batch_years_in_text(jd_text)
    supported_years = [y for y in posting.eligible_grad_years if y in stated_years]
    dropped += len(posting.eligible_grad_years) - len(supported_years)
    posting.eligible_grad_years = supported_years
    if posting.stipend.quote and normalize_ws(posting.stipend.quote) not in hay:
        posting.stipend.min_inr_month = posting.stipend.max_inr_month = None
        posting.stipend.quote = ""
        dropped += 1
    return posting, dropped


def extract(llm: LLM, title: str, company: str, location: str, jd_text: str) -> tuple[JobPosting, int]:
    user = f"Title (from listing): {title}\nCompany: {company}\nLocation (from listing): {location}\n\n--- JOB DESCRIPTION ---\n{jd_text[:llm.max_jd_chars]}"
    posting = llm.structured("extract", llm.small, SYSTEM, user, JobPosting)
    posting.title = posting.title or title
    posting.company = posting.company or company
    if not posting.locations and location:
        posting.locations = [location]
    return ground(posting, jd_text)
