"""P3: rationale written from computed facts only. Strengths must cite evidence ids that were actually matched."""
from __future__ import annotations

import json
import re
from typing import Any

from .llm import LLM
from .models import GateResult, JobPosting, Rationale, SkillMatch, Subscores

PROMPT_VERSION = "p3-v1"

SYSTEM = """You write a short, honest assessment of an internship for ONE candidate.
Use ONLY the FACTS JSON. Never claim the candidate has a skill unless it appears in `matched_skills` with evidence ids.
Each strength must be formatted '<skill> (<evidence_id>)' using ids from matched_skills.
Gaps = missing_required plus anything the facts show as weak. Red flags = only those in facts.
learning_value rubric (0-4): 0 no real engineering work; 1 routine tasks; 2 real feature work with mentorship;
3 owns a meaningful ML/LLM/agentic component or product surface; 4 frontier AI work with strong mentors and PPO path.
next_action: one concrete step (e.g. 'Apply with ml_llm resume; verify batch eligibility with recruiter first')."""


def rationale(llm: LLM, p: JobPosting, matches: list[SkillMatch], missing: list[str], gates: list[GateResult],
              sub: Subscores, resume_id: str | None, profile: dict[str, Any]) -> Rationale:
    ev_by_id = {e["id"]: e for e in profile.get("evidence", [])}
    facts = {
        "job": {"title": p.title, "company": p.company, "summary": p.summary, "locations": p.locations,
                "work_mode": p.work_mode, "stipend": p.stipend.model_dump(), "duration_months": p.duration_months,
                "ppo_mentioned": p.ppo_mentioned, "mentorship_mentioned": p.mentorship_mentioned},
        "matched_skills": [{"skill": m.skill, "required": m.required, "tier": m.tier,
                            "evidence": [{"id": i, "summary": ev_by_id[i]["summary"]} for i in m.evidence_ids if i in ev_by_id]}
                           for m in matches if m.tier],
        "missing_required": missing,
        "eligibility_gates": [g.model_dump(mode="json") for g in gates],
        "red_flags": [f.model_dump() for f in p.red_flags],
        "subscores_0_1": sub.model_dump(),
        "recommended_resume": resume_id,
    }
    r = llm.structured("explain", llm.mid, SYSTEM, "FACTS:\n" + json.dumps(facts, indent=1), Rationale)
    allowed = {i for m in matches for i in m.evidence_ids if m.tier}
    r.strengths = [s for s in r.strengths if (ids := set(re.findall(r"\bE\d+\b", s))) and ids <= allowed]
    return r
