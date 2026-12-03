"""Pydantic models: one definition drives LLM JSON schemas, validation and storage."""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field


class RawJob(BaseModel):
    """What an ingest adapter produces. jd_text empty => stub."""
    source: str                         # linkedin_email | internshala_email | paste | greenhouse | lever | ashby | ...
    channel: Literal["email", "paste", "ats"]
    source_job_id: Optional[str] = None
    url: Optional[str] = None
    title: str = ""
    company: str = ""
    location: str = ""
    jd_text: str = ""
    raw_ref: str = ""                   # email message id, file path, or API url
    stipend_text: str = ""
    posted_at: Optional[str] = None


# ---------- LLM P1 extraction schema ----------

class Requirement(BaseModel):
    kind: Literal["skill", "degree", "grad_year", "experience", "location", "other"]
    value: str = Field(description="Short normalized value, e.g. 'python', 'B.Tech', '2028', '1 year'")
    required: bool = Field(description="True if stated as must-have; False if nice-to-have")
    quote: str = Field(description="Exact verbatim span copied from the JD that states this requirement")
    one_of: Optional[str] = Field(default=None, description="Always null. The system sets it when the JD lists this skill as an alternative to others")


class Stipend(BaseModel):
    min_inr_month: Optional[int] = None
    max_inr_month: Optional[int] = None
    unpaid: bool = False
    quote: str = ""


class RedFlag(BaseModel):
    type: Literal["fee", "vague_role", "unpaid", "unrealistic_requirements", "no_company_info", "commission_only", "other"]
    quote: str


class JobPosting(BaseModel):
    title: str
    company: str
    locations: list[str] = Field(default_factory=list)
    work_mode: Literal["onsite", "remote", "hybrid", "unknown"] = "unknown"
    stipend: Stipend = Field(default_factory=Stipend)
    duration_months: Optional[float] = None
    employment_type: Literal["internship", "full_time", "part_time", "unknown"] = "unknown"
    start_date_text: str = ""
    deadline: Optional[str] = Field(default=None, description="ISO date YYYY-MM-DD if stated, else null")
    eligible_grad_years: list[int] = Field(default_factory=list, description="Graduation years/batches explicitly allowed; empty if not stated")
    requirements: list[Requirement] = Field(default_factory=list)
    ppo_mentioned: bool = Field(default=False, description="JD states PPO / full-time conversion")
    mentorship_mentioned: bool = False
    red_flags: list[RedFlag] = Field(default_factory=list)
    summary: str = Field(default="", description="2 sentences: what the intern will actually do")


# ---------- assessment ----------

class Eligibility(str, Enum):
    eligible = "eligible"
    ineligible = "ineligible"
    unknown = "unknown"


class GateResult(BaseModel):
    gate: str
    status: Eligibility
    reason: str


class Subscores(BaseModel):
    role: float = 0
    skills: float = 0
    learning: float = 0
    experience: float = 0
    location: float = 0
    stipend: float = 0
    duration_type: float = 0
    credibility: float = 0


class SkillMatch(BaseModel):
    skill: str
    required: bool
    tier: Optional[str]
    evidence_ids: list[str] = Field(default_factory=list)
    one_of: list[str] = Field(default_factory=list)       # members of an "any of these" group; tier is the best among them
    satisfied_by: Optional[str] = None                    # which member of the group your evidence covers


class Rationale(BaseModel):
    why_apply: str = Field(description="<= 2 sentences, grounded only in provided facts")
    strengths: list[str] = Field(default_factory=list, description="Each item: '<skill> (<evidence_id>)'")
    gaps: list[str] = Field(default_factory=list)
    red_flags: list[str] = Field(default_factory=list)
    next_action: str = ""
    learning_value: int = Field(ge=0, le=4, description="0 none .. 4 exceptional, per rubric anchors")


class Assessment(BaseModel):
    job_id: str
    score: float
    priority: Literal["Excellent", "Good", "Stretch", "Skip"]
    eligibility: Eligibility
    gates: list[GateResult]
    subscores: Subscores
    matches: list[SkillMatch]
    missing: list[str]
    rationale: Optional[Rationale] = None
    resume_id: Optional[str] = None
    profile_version: str = ""
    prompt_version: str = ""
    model: str = ""


# ---------- generation ----------

class Sentence(BaseModel):
    text: str
    kind: Literal["claim", "generic"] = Field(description="'claim' = says something about the candidate; 'generic' = greeting/closing/about the company")
    evidence_ids: list[str] = Field(default_factory=list)


class Draft(BaseModel):
    sentences: list[Sentence]


class VerifyItem(BaseModel):
    index: int
    supported: bool
    reason: str = ""


class VerifyResult(BaseModel):
    items: list[VerifyItem]
