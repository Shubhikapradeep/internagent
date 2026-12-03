"""Deterministic, explainable 0-100 scoring. The LLM never sets the score; it only rates learning value (0-4)."""
from __future__ import annotations

import re
from typing import Any, Optional

from .models import Eligibility as E
from .models import JobPosting, Requirement, SkillMatch, Subscores

TIER_WEIGHT = {"demonstrated": 1.0, "coursework": 0.6, "listed": 0.3}


def canon_skill(value: str, aliases: dict[str, list[str]]) -> Optional[str]:
    v = value.strip().lower()
    for canon, al in aliases.items():
        if v == canon or v in (a.lower() for a in al):
            return canon
    for canon, al in aliases.items():  # loose: alias as whole word inside value ("python 3", "strong sql skills")
        for a in [canon, *al]:
            if len(a) > 1 and re.search(rf"(?<![a-z0-9]){re.escape(a.lower())}(?![a-z0-9])", v):
                return canon
    return None


def evidence_for(skill: str, profile: dict[str, Any]) -> tuple[Optional[str], list[str]]:
    ev = [e for e in profile.get("evidence", []) if e["skill"] == skill]
    if not ev:
        return None, []
    best = max(ev, key=lambda e: TIER_WEIGHT[e["tier"]])
    return best["tier"], [e["id"] for e in ev]


# ---- alternatives: "Java, Go, Ruby, or Scala" / "one of" / "Java/Go" / "languages like ..." / "or similar" ----
_ALT_PREFIX = re.compile(r"(?:one of|any of|either|such as|e\.g\.?|i\.e\.?|like|including|mostly in|we use|written in|built (?:in|with))[:\s]*$", re.I)
_ALT_SUFFIX = re.compile(r"^\s*,?\s*(?:or|and/or)\s+(?:similar|equivalent|another|other|any|etc)\b|^\s*,?\s*etc\b", re.I)
_SEPARATOR = r"(?:\s*,\s*(?:or|and)\s+|\s*,\s*|\s+(?:or|and/or|and)\s+|\s*/\s*)"


def _skill_surfaces(requirement: Requirement, aliases: dict[str, list[str]]) -> set[str]:
    value = requirement.value.strip().lower()
    canon = canon_skill(value, aliases)
    names = {value} | ({canon, *(a.lower() for a in aliases[canon])} if canon else set())
    return {n for n in names if len(n) > 1}


def group_alternatives(p: JobPosting, jd_text: str, aliases: dict[str, list[str]]) -> None:
    """Tag skill requirements that the JD lists as alternatives with a shared `one_of` id (idempotent).

    Only chains of 2+ known skills count, and only when marked as alternatives: joined by 'or' or '/', introduced
    by 'one of / such as / like / mostly in ...', or followed by 'or similar'. A plain 'and' list stays separate.
    A group is required if any member is.
    """
    skills = [(i, r) for i, r in enumerate(p.requirements) if r.kind == "skill"]
    for _, r in skills:
        r.one_of = None
    surface_to_index: dict[str, int] = {}
    for i, r in skills:
        for surface in _skill_surfaces(r, aliases):
            surface_to_index.setdefault(surface, i)
    if len(surface_to_index) < 2:
        return
    item = r"(?<![a-z0-9])(?:" + "|".join(re.escape(x) for x in sorted(surface_to_index, key=len, reverse=True)) + r")(?![a-z0-9])"
    chain = re.compile(rf"{item}(?:{_SEPARATOR}{item})+")
    group_count = 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", jd_text.lower()):
        for m in chain.finditer(sentence):
            members = {surface_to_index[x] for x in re.findall(item, m.group(0))}
            marked = re.search(r"\bor\b|/", m.group(0)) or _ALT_PREFIX.search(sentence[:m.start()]) or _ALT_SUFFIX.search(sentence[m.end():])
            if len(members) < 2 or not marked:
                continue
            group_count += 1
            for i in members:
                p.requirements[i].one_of = p.requirements[i].one_of or f"alt{group_count}"
    groups: dict[str, list[Requirement]] = {}
    for _, r in skills:
        if r.one_of:
            groups.setdefault(r.one_of, []).append(r)
    for members in groups.values():
        required = any(r.required for r in members)
        for r in members:
            r.required = required


def match_skills(p: JobPosting, profile: dict[str, Any]) -> tuple[list[SkillMatch], list[str], list[str]]:
    """Returns (matches, missing_required, unknown_skills).

    An alternatives group is one match scored at the best tier among its members, and is only 'missing' if you have none.
    """
    aliases = profile.get("skill_aliases", {})
    matches, missing, unknown, seen = [], [], [], set()
    groups: dict[str, list[Requirement]] = {}
    for r in p.requirements:
        if r.kind != "skill":
            continue
        if r.one_of:
            groups.setdefault(r.one_of, []).append(r)
            continue
        c = canon_skill(r.value, aliases)
        if not c:
            unknown.append(r.value)
            if r.required:
                missing.append(r.value)
            continue
        if c in seen:
            continue
        seen.add(c)
        tier, ids = evidence_for(c, profile)
        matches.append(SkillMatch(skill=c, required=r.required, tier=tier, evidence_ids=ids))
        if r.required and not tier:
            missing.append(c)
    for members in groups.values():
        labels = list(dict.fromkeys((canon_skill(r.value, aliases) or r.value.strip().lower()) for r in members))
        best_tier, best_ids, best_skill = None, [], None
        for label in labels:
            tier, ids = evidence_for(label, profile) if label in aliases else (None, [])
            if tier and (best_tier is None or TIER_WEIGHT[tier] > TIER_WEIGHT[best_tier]):
                best_tier, best_ids, best_skill = tier, ids, label
        required = any(r.required for r in members)
        matches.append(SkillMatch(skill=" / ".join(labels), required=required, tier=best_tier, evidence_ids=best_ids,
                                  one_of=labels, satisfied_by=best_skill))
        if required and not best_tier:
            missing.append(f"one of: {', '.join(labels)}")
    return matches, missing, unknown


def role_cluster(title: str, profile: dict[str, Any]) -> tuple[Optional[str], float]:
    t = f" {title.lower()} "
    for c in profile.get("role_clusters", []):
        if any(k in t for k in c["keywords"]):
            return c["name"], float(c["weight"])
    return None, 0.1


def _years_required(p: JobPosting) -> Optional[float]:
    best = None
    for r in p.requirements:
        if r.kind == "experience" and r.required:
            m = re.search(r"(\d+(?:\.\d+)?)\s*\+?\s*(year|yr)", f"{r.value} {r.quote}", re.I)
            if m:
                best = max(best or 0, float(m.group(1)))
    return best


def subscores(p: JobPosting, matches: list[SkillMatch], profile: dict[str, Any], gates_loc_reason: str,
              learning_0_4: Optional[int] = None) -> Subscores:
    s = Subscores()
    _, s.role = role_cluster(p.title, profile)

    req = [m for m in matches if m.required]
    pref = [m for m in matches if not m.required]
    skill_reqs = [r for r in p.requirements if r.kind == "skill"]
    n_req_total = (sum(1 for r in skill_reqs if r.required and not r.one_of)
                   + len({r.one_of for r in skill_reqs if r.required and r.one_of}))   # an alternatives group counts once
    if n_req_total == 0:
        s.skills = 0.5
    else:
        got = sum(TIER_WEIGHT.get(m.tier or "", 0) for m in req)
        s.skills = got / n_req_total
        if pref:
            s.skills += 0.1 * sum(1 for m in pref if m.tier) / len(pref)
    s.skills = min(1.0, s.skills)

    yrs = _years_required(p)
    s.experience = 1.0 if yrs is None or yrs == 0 else (0.5 if yrs < 1 else 0.0)

    locs = " ".join(p.locations).lower()
    ok = [x.lower() for x in profile.get("locations_ok", [])]
    rel = [x.lower() for x in profile.get("locations_relocate", [])]
    if p.work_mode == "remote" or "remote" in locs:
        s.location = 1.0
    elif any(c in locs for c in ok):
        s.location = 0.9 if p.work_mode == "hybrid" else 1.0
    elif any(c in locs for c in rel):
        s.location = 0.5
    else:
        s.location = 0.0 if locs else 0.4

    st = p.stipend
    lo, hi = float(profile.get("min_stipend_inr", 15000)), float(profile.get("target_stipend_inr", 50000))
    amt = st.max_inr_month or st.min_inr_month
    if st.unpaid:
        s.stipend = 0.0
    elif amt is None:
        s.stipend = 0.4
    else:
        s.stipend = 0.0 if amt < lo else min(1.0, 0.3 + 0.7 * (amt - lo) / max(1.0, hi - lo))

    if p.employment_type == "full_time":
        s.duration_type = 0.0
    elif p.duration_months is None:
        s.duration_type = 0.6
    elif p.duration_months <= 3:
        s.duration_type = 1.0
    elif p.duration_months <= 6:
        s.duration_type = 0.5
    else:
        s.duration_type = 0.2

    s.credibility = max(0.0, 1.0 - 0.34 * len(p.red_flags))

    if learning_0_4 is not None:
        s.learning = learning_0_4 / 4
    else:  # heuristic until P3 rates it
        s.learning = 0.25 + 0.25 * p.mentorship_mentioned + 0.25 * p.ppo_mentioned + 0.25 * (s.role >= 1.0)
    return s


def total(s: Subscores, p: JobPosting, eligibility: E, weights: dict[str, Any]) -> tuple[float, str]:
    score = sum(getattr(s, k) * weights[k] for k in ("role", "skills", "learning", "experience", "location", "stipend", "duration_type", "credibility"))
    if p.ppo_mentioned:
        score += weights.get("ppo_bonus", 0)
    if p.stipend.unpaid:
        score = min(score, weights.get("unpaid_cap", 45))
    score = round(max(0.0, min(100.0, score)), 1)

    b = weights["priority_bands"]
    pr = "Excellent" if score >= b["excellent"] else "Good" if score >= b["good"] else "Stretch" if score >= b["stretch"] else "Skip"
    if eligibility == E.ineligible:
        pr = "Skip"
    elif eligibility == E.unknown and pr == "Excellent":
        pr = "Good"   # verify the unknown gate before treating it as top priority
    return score, pr


def pick_resume(cluster: Optional[str], matches: list[SkillMatch], profile: dict[str, Any]) -> Optional[str]:
    resumes = profile.get("resumes", [])
    if not resumes:
        return None
    ids = {i for m in matches for i in m.evidence_ids}
    def key(r):
        return (cluster in r.get("clusters", []), len(ids & set(r.get("featured", []))))
    return max(resumes, key=key)["id"]
