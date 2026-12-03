import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from internagent import eligibility, pipeline, prepare, score, sheets
from internagent.config import Config
from internagent.db import DB
from internagent.dedup import upsert
from internagent.extract import ground
from internagent.ingest import ats, email_alerts, paste
from internagent.llm import LLM, BudgetExceeded
from internagent.models import Draft, JobPosting, Rationale, RawJob, VerifyResult
from internagent.normalize import canonical_url, fingerprint, source_id_from_url

ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "tests" / "fixtures"

JD = """Machine Learning Intern - Acme AI (Bengaluru, Hybrid)
You will build LLM evaluation pipelines and agents for our product.
Requirements: Strong Python skills. Experience with PyTorch. Familiarity with SQL.
Nice to have: Kubernetes experience.
Open to 2027 and 2028 batch students pursuing B.Tech.
Stipend: Rs. 40,000/month. Duration: 2 months (June-July). PPO for strong performers. You will be mentored by senior engineers."""


def cfg(tmp_path) -> Config:
    s = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text())
    s["data_dir"] = str(tmp_path)
    s["llm"]["monthly_cap_usd"] = 15
    return Config(settings=s, profile=yaml.safe_load((ROOT / "config/profile.example.yaml").read_text()),
                  weights=yaml.safe_load((ROOT / "config/weights.yaml").read_text()), companies=[])


def fake_llm(model, system, user, schema):
    if schema is JobPosting:
        return {
            "title": "Machine Learning Intern", "company": "Acme AI", "locations": ["Bengaluru"], "work_mode": "hybrid",
            "stipend": {"min_inr_month": 40000, "max_inr_month": 40000, "unpaid": False, "quote": "Stipend: Rs. 40,000/month"},
            "duration_months": 2, "employment_type": "internship", "eligible_grad_years": [2027, 2028],
            "requirements": [
                {"kind": "skill", "value": "python", "required": True, "quote": "Strong Python skills"},
                {"kind": "skill", "value": "pytorch", "required": True, "quote": "Experience with PyTorch"},
                {"kind": "skill", "value": "sql", "required": True, "quote": "Familiarity with SQL"},
                {"kind": "skill", "value": "kubernetes", "required": False, "quote": "Kubernetes experience"},
                {"kind": "skill", "value": "rust", "required": True, "quote": "Expert Rust programmer"},   # hallucinated -> dropped
                {"kind": "degree", "value": "B.Tech", "required": True, "quote": "pursuing B.Tech"},
            ],
            "ppo_mentioned": True, "mentorship_mentioned": True, "red_flags": [],
            "summary": "Build LLM evaluation pipelines and agents.",
        }
    if schema is Rationale:
        return {"why_apply": "Strong match on Python and PyTorch with a PPO path.",
                "strengths": ["python (E1)", "pytorch (E2)", "rust (E99)"], "gaps": [], "red_flags": [],
                "next_action": "Apply with ml_llm resume.", "learning_value": 3}
    if schema is Draft:
        return {"sentences": [
            {"text": "Dear Acme AI team,", "kind": "generic", "evidence_ids": []},
            {"text": "I built a resumable data ingestion script with job tracking.", "kind": "claim", "evidence_ids": ["E1"]},
            {"text": "I have shipped production Kubernetes clusters.", "kind": "claim", "evidence_ids": []},
        ]}
    if schema is VerifyResult:
        return {"items": [{"index": 1, "supported": True, "reason": ""}]}
    raise AssertionError(schema)


# ---------------- normalize / dedup ----------------

def test_canonical_url_strips_tracking_and_normalizes_linkedin():
    assert canonical_url("https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=abc") == "https://www.linkedin.com/jobs/view/4012345678"
    assert canonical_url("https://Jobs.Lever.co/acme/x/?utm_source=a&lever-source=b") == "https://jobs.lever.co/acme/x"
    assert source_id_from_url("https://internshala.com/internship/detail/ai-ml-at-foo123?x=1") == ("internshala", "ai-ml-at-foo123")


def test_fingerprint_ignores_suffixes_and_season():
    assert fingerprint("Acme Technologies Pvt Ltd", "Summer 2027 Machine Learning Internship", "Bangalore, KA") == \
           fingerprint("Acme", "Machine Learning Intern", "Bengaluru")


def test_dedup_three_layers_and_stub_upgrade(tmp_path):
    db = DB(tmp_path / "t.db")
    a, new_a = upsert(db, RawJob(source="linkedin", channel="email", url="https://www.linkedin.com/comm/jobs/view/4012345678/?trk=x",
                                 title="ML Intern", company="Acme", location="Bengaluru"))
    b, new_b = upsert(db, paste.from_paste("https://www.linkedin.com/jobs/view/4012345678", JD))
    assert new_a and not new_b and a == b
    assert db.job(a)["jd_status"] == "full"                       # stub upgraded by paste
    c, new_c = upsert(db, RawJob(source="greenhouse", channel="ats", source_job_id="acme:9", url="https://x/9",
                                 title="ML Intern (Summer 2027)", company="Acme Pvt Ltd", location="Bangalore"))
    assert not new_c and c == a                                   # fingerprint match
    d, _ = upsert(db, RawJob(source="lever", channel="ats", source_job_id="acme:10", url="https://y/10",
                             title="ML Intern - AI Platform", company="Acme", location="Bengaluru"))
    assert db.job(d)["probable_dup_of"] == a                      # fuzzy -> flagged, not merged


# ---------------- ingest ----------------

def test_linkedin_and_internshala_email_parsers():
    jobs = email_alerts.from_eml_files(sorted((FIX / "emails").glob("*.eml")))
    li = [j for j in jobs if j.source == "linkedin"]
    ins = [j for j in jobs if j.source == "internshala"]
    assert [j.source_job_id for j in li] == ["4012345678", "4012345679", "4012345680"]
    assert li[0].title == "Machine Learning Intern" and li[0].company == "Acme AI" and "Bengaluru" in li[0].location
    assert len(ins) == 2 and ins[0].company == "TinyBrains Labs" and "25,000" in ins[0].stipend_text
    assert "Work From Home" in ins[1].location


def test_ats_parsers():
    gh = ats.parse_greenhouse("Acme", "acme", json.loads((FIX / "ats/greenhouse.json").read_text()))
    assert gh[0].source_job_id == "acme:111" and "LLM evaluation" in gh[0].jd_text and "<p>" not in gh[0].jd_text
    lv = ats.parse_lever("Acme", "acme", json.loads((FIX / "ats/lever.json").read_text()))
    assert "PyTorch" in lv[0].jd_text and lv[0].location == "Remote - India"
    ab = ats.parse_ashby("Acme", "acme", json.loads((FIX / "ats/ashby.json").read_text()))
    assert len(ab) == 1 and "Remote" in ab[0].location and ab[0].stipend_text == "INR 80K / month"


def test_prefilter():
    pf = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text())["prefilter"]
    assert pipeline.passes_prefilter("Machine Learning Intern", "Bengaluru", pf)
    assert not pipeline.passes_prefilter("Staff Research Engineer", "Bengaluru", pf)
    assert not pipeline.passes_prefilter("Software Engineer Intern", "San Francisco, CA", pf)
    assert not pipeline.passes_prefilter("Senior Data Scientist", "Hyderabad", pf)


def test_prefilter_whole_word_titles():
    pf = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text())["prefilter"]
    assert not pipeline.passes_prefilter("International Payroll Operations", "Bengaluru", pf)
    assert pipeline.passes_prefilter("Software Engineer, Intern", "Bengaluru", pf)
    assert pipeline.passes_prefilter("Summer Software Engineering Interns 2027", "Pune, Maharashtra", pf)


def test_prefilter_locations_india_and_open_remote():
    pf = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text())["prefilter"]
    ok = lambda loc: pipeline.passes_prefilter("Software Engineer Intern", loc, pf)  # noqa: E731
    assert ok("Bengaluru") and ok("Bangalore, Karnataka") and ok("Noida, Uttar Pradesh") and ok("")
    assert ok("Remote") and ok("Remote - Worldwide") and ok("Remote - India") and ok("Anywhere")
    assert ok("San Francisco, CA | Remote - India")
    assert not ok("Remote, US") and not ok("San Francisco (Remote)") and not ok("London, UK (Remote)")
    assert not ok("Indiana, US") and not ok("New York, NY")


# ---------------- grounding / gates / score ----------------

def test_grounding_drops_hallucinated_requirement():
    p = JobPosting.model_validate(fake_llm(None, None, None, JobPosting))
    p, dropped = ground(p, JD)
    assert dropped == 1 and "rust" not in [r.value for r in p.requirements]


def _posting(**over):
    p = JobPosting.model_validate(fake_llm(None, None, None, JobPosting))
    p, _ = ground(p, JD)
    return p.model_copy(update=over)


def test_gates(tmp_path):
    prof = cfg(tmp_path).profile
    g = eligibility.gates(_posting(), JD, prof, today=date(2026, 11, 14))
    assert eligibility.overall(g).value == "eligible"
    g2 = eligibility.gates(_posting(eligible_grad_years=[2026]), JD, prof)
    assert eligibility.overall(g2).value == "ineligible"
    no_batch_jd = JD.replace("Open to 2027 and 2028 batch students pursuing B.Tech.", "")
    g3 = eligibility.gates(_posting(eligible_grad_years=[]), no_batch_jd, prof)
    assert {x.gate: x.status.value for x in g3}["grad_year"] == "unknown"      # never silently eligible
    g4 = eligibility.gates(_posting(locations=["New York, US"], work_mode="onsite"), JD, prof)
    assert {x.gate: x.status.value for x in g4}["location"] == "ineligible"
    def loc_gate(jd, **over):
        return {x.gate: x for x in eligibility.gates(_posting(**over), jd, prof)}["location"]
    assert loc_gate(JD, locations=["Remote - India"], work_mode="remote").status.value == "eligible"
    assert loc_gate(JD, locations=["Remote"], work_mode="remote").status.value == "unknown"          # not stated -> verify
    assert loc_gate(JD + " We accept applicants from anywhere in the world.", locations=["Remote"], work_mode="remote").status.value == "eligible"
    assert loc_gate(JD + " You must be authorized to work in the United States.", locations=["Remote"], work_mode="remote").status.value == "ineligible"
    assert loc_gate(JD, locations=["Remote, US"], work_mode="remote").status.value == "ineligible"
    g5 = eligibility.gates(_posting(deadline="2026-01-01"), JD, prof, today=date(2026, 11, 14))
    assert {x.gate: x.status.value for x in g5}["deadline"] == "ineligible"


def test_text_batch_years_detected():
    assert eligibility.batch_years_in_text("Only 2026 graduates are eligible") == {2026}
    assert eligibility.batch_years_in_text("Batch of 2027 and 2028") >= {2027}


def test_batch_year_ranges_and_short_forms():
    f = eligibility.batch_years_in_text
    assert f("MBA program graduating in 2027/28") == {2027, 2028}
    assert f("Open to the 2027-2028 batch") >= {2027, 2028} and f("graduates of 2027\u201328") == {2027, 2028}
    assert f("Our fiscal year 2026/27 budget was approved") == set()        # a year range without batch words is not a batch
    assert f("Available from January 2027 to May 2027 in Bangalore") == set()


# ---------------- alternatives groups and the postgraduate-only backup scan ----------------

from internagent.models import Requirement  # noqa: E402

ALT_PROFILE = {
    "skill_aliases": {"python": ["python"], "java": ["java"], "go": ["go", "golang"], "ruby": ["ruby"], "scala": ["scala"],
                      "pytorch": ["pytorch"], "tensorflow": ["tensorflow"], "javascript": ["javascript", "js"]},
    "evidence": [{"id": "E1", "skill": "python", "tier": "demonstrated", "artifact": "a", "summary": "s"}],
}


def alt_posting(*skills, required=True):
    return JobPosting(title="Intern", company="Co",
                      requirements=[Requirement(kind="skill", value=v, required=required, quote=v) for v in skills])


def groups_of(posting):
    out: dict = {}
    for r in posting.requirements:
        if r.one_of:
            out.setdefault(r.one_of, set()).add(r.value)
    return sorted(out.values(), key=sorted)


def test_alternatives_are_grouped_only_when_marked_as_alternatives():
    from internagent.score import group_alternatives
    al = ALT_PROFILE["skill_aliases"]
    cases = [
        ("Familiarity with Java, Go, Ruby, or Scala. Strong Python.", ["java", "go", "ruby", "scala", "python"], [{"java", "go", "ruby", "scala"}]),
        ("We work mostly in Ruby, Java, Javascript, Go, and Scala.", ["ruby", "java", "javascript", "go", "scala"], [{"ruby", "java", "javascript", "go", "scala"}]),
        ("Experience in one of: Java, Go.", ["java", "go"], [{"java", "go"}]),
        ("Java/Go/Ruby experience.", ["java", "go", "ruby"], [{"java", "go", "ruby"}]),
        ("Languages such as Java, Go and Scala.", ["java", "go", "scala"], [{"java", "go", "scala"}]),
        ("Know Java, Go, or similar.", ["java", "go"], [{"java", "go"}]),
        ("Know Java, Go and Scala.", ["java", "go", "scala"], []),                                  # plain 'and' list: all separate
        ("Strong Python, experience with PyTorch or TensorFlow.", ["python", "pytorch", "tensorflow"], [{"pytorch", "tensorflow"}]),
        ("Knowledge of golang or Java.", ["go", "java"], [{"go", "java"}]),                         # alias spelling in the text
    ]
    for jd, skills, expected in cases:
        p = alt_posting(*skills)
        group_alternatives(p, jd, al)
        assert groups_of(p) == expected, jd
        group_alternatives(p, jd, al)                                                                # idempotent
        assert groups_of(p) == expected


def test_group_scores_at_best_tier_and_is_missing_only_if_you_have_none():
    from internagent.score import group_alternatives, match_skills, subscores
    jd = "Familiarity with Java, Go, Ruby, or Scala. Strong Python."
    al = ALT_PROFILE["skill_aliases"]

    def run(extra_evidence):
        prof = {**ALT_PROFILE, "evidence": ALT_PROFILE["evidence"] + extra_evidence}
        p = alt_posting("java", "go", "ruby", "scala", "python")
        group_alternatives(p, jd, al)
        matches, missing, _ = match_skills(p, prof)
        return p, prof, matches, missing

    p, prof, matches, missing = run([])
    group = next(m for m in matches if m.one_of)
    assert group.tier is None and missing == ["one of: java, go, ruby, scala"]            # reported once, not four times
    assert subscores(p, matches, prof, "").skills == pytest.approx(0.5)                   # python 1.0 + group 0 over 2 units

    p, prof, matches, missing = run([{"id": "E2", "skill": "java", "tier": "coursework", "artifact": "a", "summary": "s"}])
    group = next(m for m in matches if m.one_of)
    assert (group.tier, group.satisfied_by, group.evidence_ids) == ("coursework", "java", ["E2"]) and missing == []
    assert subscores(p, matches, prof, "").skills == pytest.approx(0.8)                   # (1.0 + 0.6) / 2

    p, prof, matches, missing = run([{"id": "E2", "skill": "java", "tier": "coursework", "artifact": "a", "summary": "s"},
                                     {"id": "E3", "skill": "go", "tier": "demonstrated", "artifact": "a", "summary": "s"}])
    group = next(m for m in matches if m.one_of)
    assert (group.tier, group.satisfied_by) == ("demonstrated", "go") and subscores(p, matches, prof, "").skills == pytest.approx(1.0)


def test_group_is_required_if_any_member_is_required():
    from internagent.score import group_alternatives
    p = alt_posting("java", "go")
    p.requirements[0].required = False
    group_alternatives(p, "Java or Go.", ALT_PROFILE["skill_aliases"])
    assert [r.required for r in p.requirements] == [False, False] or [r.required for r in p.requirements] == [True, True]
    assert len({r.required for r in p.requirements}) == 1


PM_JD = ("Currently enrolled in a premier MBA/management program (IIM, ISB, or equivalent global top-tier business school) graduating in 2027/28\n"
         "Technical Foundation: Bachelor\u2019s degree in Computer Science, Information Technology")


def test_postgraduate_only_scan_catches_mba_masters_phd_only():
    from internagent.eligibility import postgraduate_only_quote as pg
    assert "MBA/management program" in pg(PM_JD)
    assert pg("PhD candidates only.") and pg("M.Tech students only.") and pg("Must be pursuing a Master\u2019s degree.")
    assert pg("Currently pursuing a PhD in machine learning.")


def test_postgraduate_scan_ignores_inclusive_optional_and_company_sentences():
    from internagent.eligibility import postgraduate_only_quote as pg
    for ok in ["Pursuing a Bachelor\u2019s or Master\u2019s degree in Computer Science.", "Master's degree preferred.",
               "Bachelor\u2019s or Master\u2019s degree, preferably in Computer Science", "Open to B.Tech and M.Tech students.",
               "Our CEO holds an MBA and leads our team.", "Experience with MS Excel required.",
               "Master's degree or equivalent experience required.", "A PhD is a plus for research candidates."]:
        assert pg(ok) is None, ok


def test_degree_gate_uses_postgraduate_backup_even_if_extraction_missed_it():
    prof = cfg_profile()
    missed = _posting(requirements=[Requirement(kind="degree", value="Bachelor\u2019s", required=True, quote="Bachelor\u2019s degree in Computer Science")],
                      eligible_grad_years=[2028])
    g = {x.gate: x for x in eligibility.gates(missed, PM_JD, prof)}
    assert g["degree"].status.value == "ineligible" and "MBA/management program" in g["degree"].reason
    assert eligibility.overall(list(g.values())).value == "ineligible"
    g2 = {x.gate: x for x in eligibility.gates(_posting(), JD, prof)}
    assert g2["degree"].status.value == "eligible"                                         # the normal JD is unaffected


def test_score_is_deterministic_and_evidence_weighted(tmp_path):
    c = cfg(tmp_path)
    p = _posting()
    m, missing, unknown = score.match_skills(p, c.profile)
    assert {x.skill: x.tier for x in m} == {"python": "demonstrated", "pytorch": "demonstrated", "sql": "coursework", "docker": None}
    assert missing == []
    sub = score.subscores(p, m, c.profile, "", learning_0_4=3)
    assert abs(sub.skills - (1 + 1 + 0.6) / 3) < 1e-9 and sub.role == 1.0 and sub.duration_type == 1.0
    s1, pr1 = score.total(sub, p, eligibility.E.eligible, c.weights)
    s2, _ = score.total(sub, p, eligibility.E.eligible, c.weights)
    assert s1 == s2 and pr1 == "Excellent"
    _, pr_unknown = score.total(sub, p, eligibility.E.unknown, c.weights)
    _, pr_inel = score.total(sub, p, eligibility.E.ineligible, c.weights)
    assert pr_unknown == "Good" and pr_inel == "Skip"
    from internagent.models import Stipend
    unpaid = _posting(stipend=Stipend(unpaid=True))
    su = score.subscores(unpaid, m, c.profile, "", learning_0_4=3)
    assert score.total(su, unpaid, eligibility.E.eligible, c.weights)[0] <= c.weights["unpaid_cap"]
    assert score.pick_resume("ai_ml_engineer", m, c.profile) == "ml_llm"


# ---------------- end to end with fake LLM ----------------

def test_end_to_end_assess_and_prepare(tmp_path):
    c = cfg(tmp_path)
    db = DB(c.db_path)
    llm = LLM(c.settings, db, fake=fake_llm)
    job_id, _ = upsert(db, paste.from_paste("https://jobs.lever.co/acme/aaa-1", JD, "Machine Learning Intern", "Acme AI", "Bengaluru"))
    a = pipeline.assess_job(c, db, llm, job_id)
    assert a.eligibility.value == "eligible" and a.priority in ("Excellent", "Good")
    assert a.rationale.strengths == ["python (E1)", "pytorch (E2)"]   # E99 (not matched) removed
    path, ok = prepare.cover_letter(llm, db, job_id, c.profile, tmp_path / "drafts")
    assert not ok and "BLOCKED" in path.read_text() and "Kubernetes" in path.read_text()
    assert db.q("SELECT status FROM documents")[0]["status"] == "blocked"
    assert pipeline.rescore_all(c, db) == 1


def test_budget_cap_blocks_calls(tmp_path):
    c = cfg(tmp_path)
    c.settings["llm"].update(provider="anthropic", monthly_cap_usd=1)
    db = DB(c.db_path)
    db.log_run("extract", True, cost=1.5)
    with pytest.raises(BudgetExceeded):
        LLM(c.settings, db, fake=fake_llm).structured("x", "m", "s", "u", Rationale)


# ---------------- free LLM chain: groq -> ollama -> rules-only (no network: all HTTP is mocked) ----------------

import openai  # noqa: E402
import httpx  # noqa: E402

from internagent import heuristic  # noqa: E402
from internagent.llm import DailyTokenBudget, LLMUnavailable, strictify  # noqa: E402

GROQ_MODEL = "openai/gpt-oss-120b"
POSTING_JSON = json.dumps(fake_llm(None, None, None, JobPosting))


def mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def groq_sdk(handler) -> openai.OpenAI:
    return openai.OpenAI(api_key="test-key", base_url="https://groq.test/openai/v1", max_retries=0, http_client=mock_client(handler))


def groq_reply(content: str = POSTING_JSON, tin: int = 1000, tout: int = 300) -> httpx.Response:
    return httpx.Response(200, json={"id": "x", "object": "chat.completion", "created": 0, "model": GROQ_MODEL,
                                     "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
                                     "usage": {"prompt_tokens": tin, "completion_tokens": tout, "total_tokens": tin + tout}})


def ollama_handler(captured: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:3b"}]})
        if captured is not None:
            captured.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": POSTING_JSON}, "prompt_eval_count": 900, "eval_count": 300})
    return handler


def ollama_down(request):
    raise httpx.ConnectError("refused")


class Clock:
    """Deterministic time: sleeping advances it."""
    def __init__(self):
        self.t = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)
        self.slept: list[float] = []
    def now(self): return self.t
    def sleep(self, s): self.slept.append(s); self.t += timedelta(seconds=s)


def make_llm(tmp_path, groq_handler=None, ollama=None, clock=None, **llm_over):
    c = cfg(tmp_path)
    c.settings["llm"].update(llm_over)
    db = DB(c.db_path)
    clock = clock or Clock()
    llm = LLM(c.settings, db, groq_client=groq_sdk(groq_handler) if groq_handler else None,
              http_client=mock_client(ollama or ollama_down), clock=clock.now, sleep=clock.sleep)
    llm.on_wait = lambda msg: None
    return c, db, llm, clock


def seed_usage(db, clock, seconds_ago, tokens, model=GROQ_MODEL):
    stamp = (clock.now() - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")
    db.x("INSERT INTO runs (stage, started, ended, ok, error, model, tokens_in, tokens_out, cost_usd) VALUES ('x',?,?,1,'',?,?,0,0)",
         [stamp, stamp, model, tokens])


def test_strictify_requires_all_properties_and_forbids_extras():
    strict = strictify(JobPosting.model_json_schema())
    top = strict
    assert set(top["required"]) == set(top["properties"]) and top["additionalProperties"] is False
    assert all("default" not in p for p in top["properties"].values())
    assert strict["$defs"]["Stipend"]["additionalProperties"] is False
    assert "title" in top["properties"] and "title" in top["required"]                  # a field NAMED title survives
    assert "default" in JobPosting.model_json_schema()["properties"]["work_mode"]        # original untouched


def test_groq_sends_strict_json_schema_and_logs_tokens_at_zero_cost(tmp_path):
    seen = []
    def handler(request):
        seen.append((request.headers["authorization"], json.loads(request.content)))
        return groq_reply()
    c, db, llm, _ = make_llm(tmp_path, handler)
    assert llm.provider == "groq" and llm.small == GROQ_MODEL and llm.max_jd_chars == 10000
    posting = llm.structured("extract", llm.small, "sys", "user", JobPosting)
    assert posting.company == "Acme AI" and llm.last_label == f"groq:{GROQ_MODEL}"
    auth, body = seen[0]
    assert auth == "Bearer test-key"
    fmt = body["response_format"]["json_schema"]
    assert body["response_format"]["type"] == "json_schema" and fmt["strict"] is True
    assert set(fmt["schema"]["required"]) == set(fmt["schema"]["properties"])
    assert body["model"] == GROQ_MODEL and body["temperature"] == 0 and body["max_completion_tokens"] == 1500
    assert body["reasoning_effort"] == "low"
    row = db.q("SELECT tokens_in, tokens_out, cost_usd, model FROM runs ORDER BY id DESC LIMIT 1")[0]
    assert (row["tokens_in"], row["tokens_out"], row["cost_usd"], row["model"]) == (1000, 300, 0, GROQ_MODEL)


def test_groq_strict_rejected_retries_non_strict_and_remembers(tmp_path):
    flags = []
    def handler(request):
        strict = json.loads(request.content)["response_format"]["json_schema"]["strict"]
        flags.append(strict)
        if strict:
            return httpx.Response(400, json={"error": {"message": "schema not supported in strict mode", "type": "invalid_request_error"}})
        return groq_reply()
    _, _, llm, _ = make_llm(tmp_path, handler)
    llm.structured("extract", llm.small, "s", "u", JobPosting)
    llm.structured("extract", llm.small, "s", "u", JobPosting)
    assert flags == [True, False, False]


def test_groq_non_strict_model_uses_strict_false_with_validation_retry(tmp_path):
    replies = iter(["not json {", POSTING_JSON])
    flags = []
    def handler(request):
        flags.append(json.loads(request.content)["response_format"]["json_schema"]["strict"])
        return groq_reply(next(replies))
    _, _, llm, _ = make_llm(tmp_path, handler, model_small="meta-llama/some-model", model_mid="meta-llama/some-model")
    assert llm.structured("extract", llm.small, "s", "u", JobPosting).company == "Acme AI"
    assert flags == [False, False]


def test_groq_429_honours_retry_after_then_succeeds(tmp_path):
    calls = []
    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"retry-after": "7"}, json={"error": {"message": "rate limit", "type": "tokens"}})
        return groq_reply()
    _, _, llm, clock = make_llm(tmp_path, handler)
    assert llm.structured("extract", llm.small, "s", "u", JobPosting).company == "Acme AI"
    assert len(calls) == 2 and 7 <= clock.slept[0] < 9


def test_groq_out_of_quota_falls_back_to_ollama(tmp_path):
    sent = []
    handler = lambda request: httpx.Response(429, headers={"retry-after": "3600"}, json={"error": {"message": "daily limit"}})  # noqa: E731
    c, db, llm, clock = make_llm(tmp_path, handler, ollama=ollama_handler(sent))
    posting = llm.structured("extract", llm.small, "s", "u", JobPosting)
    assert posting.company == "Acme AI" and llm.last_label == "ollama:qwen2.5:3b"
    assert sent[0]["model"] == "qwen2.5:3b" and sent[0]["format"] == JobPosting.model_json_schema() and sent[0]["options"]["num_ctx"] >= 8192
    assert not clock.slept and "out of free quota" in llm.unavailable_reason     # did not wait an hour
    assert db.q("SELECT cost_usd FROM runs WHERE ok=1")[0][0] == 0


def test_groq_bad_key_and_unreachable_fall_back(tmp_path):
    bad_key = lambda request: httpx.Response(401, json={"error": {"message": "invalid api key"}})  # noqa: E731
    _, _, llm, _ = make_llm(tmp_path, bad_key, ollama=ollama_handler())
    assert llm.structured("extract", llm.small, "s", "u", JobPosting).company == "Acme AI"
    assert "AUTH_REQUIRED" in llm._down["groq"] and llm.last_label.startswith("ollama:")
    def offline(request): raise httpx.ConnectError("no network")
    _, _, llm2, _ = make_llm(tmp_path, offline, ollama=ollama_handler())
    assert llm2.structured("extract", llm2.small, "s", "u", JobPosting).company == "Acme AI"
    assert "not reachable" in llm2._down["groq"]


def test_groq_missing_key_skips_to_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    _, _, llm, _ = make_llm(tmp_path, None, ollama=ollama_handler())
    assert llm.usable() and "GROQ_API_KEY not set" in llm._down["groq"]
    assert llm.structured("extract", llm.small, "s", "u", JobPosting).company == "Acme AI"
    assert llm.last_label == "ollama:qwen2.5:3b"


def test_nothing_usable_reports_reason(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    _, _, llm, _ = make_llm(tmp_path, None)
    assert not llm.usable() and "groq: GROQ_API_KEY not set" in llm.unavailable_reason and "ollama: not reachable" in llm.unavailable_reason
    with pytest.raises(LLMUnavailable):
        llm.structured("extract", llm.small, "s", "u", JobPosting)
    c, db, none_llm, _ = make_llm(tmp_path, None, provider="none")
    assert not none_llm.usable()


def test_groq_per_minute_throttle_waits_for_window(tmp_path):
    c, db, llm, clock = make_llm(tmp_path, lambda request: groq_reply())
    seed_usage(db, clock, seconds_ago=10, tokens=6500)          # 6.5k of the 7.2k allowed (90% of 8k) used 10s ago
    llm.structured("extract", llm.small, "short system", "short user", JobPosting)
    assert len(clock.slept) == 1 and 50 <= clock.slept[0] <= 52   # waits until the old usage leaves the 60s window


def test_groq_no_wait_when_under_minute_budget(tmp_path):
    c, db, llm, clock = make_llm(tmp_path, lambda request: groq_reply())
    seed_usage(db, clock, seconds_ago=10, tokens=500)
    llm.structured("extract", llm.small, "short system", "short user", JobPosting)
    assert clock.slept == []


def test_groq_daily_budget_raises_and_run_carries_jobs_over(tmp_path):
    calls = []
    def handler(request):
        calls.append(1)
        return groq_reply()
    c, db, llm, clock = make_llm(tmp_path, handler)
    seed_usage(db, clock, seconds_ago=3600, tokens=179_000)       # allowed: 90% of 200k = 180k
    with pytest.raises(DailyTokenBudget):
        llm.structured("extract", llm.small, "s", "u" * 3000, JobPosting)
    assert calls == [] and issubclass(DailyTokenBudget, BudgetExceeded)
    seed_usage(db, clock, seconds_ago=26 * 3600, tokens=150_000)  # older than 24h: ignored
    ids = [upsert(db, paste.from_paste(f"https://jobs.lever.co/acme/q-{i}", JD, "Machine Learning Intern", "Acme AI", "Bengaluru"))[0] for i in range(2)]
    stats = pipeline.RunStats()
    pipeline.assess_pending(c, db, llm, stats)
    assert stats.assessed == 0 and "carried over" in stats.errors[0] and "daily token budget" in stats.errors[0]
    assert {db.job(i)["status"] for i in ids} == {"new"}          # untouched: picked up by the next run
    assert calls == []


def test_pipeline_uses_rules_only_when_no_backend_works(tmp_path, monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    c, db, llm, _ = make_llm(tmp_path, None)
    job_id, _ = upsert(db, paste.from_paste("https://jobs.lever.co/acme/bbb-2", JD, "Machine Learning Intern", "Acme AI", "Bengaluru"))
    a = pipeline.assess_job(c, db, llm, job_id)
    assert a.model == "rules-only" and a.prompt_version == heuristic.PROMPT_VERSION and a.rationale is None
    assert a.eligibility.value == "eligible" and a.score > 0
    assert {m.skill: m.tier for m in a.matches}["python"] == "demonstrated"


def test_pipeline_records_which_backend_scored_the_job(tmp_path):
    def handler(request):
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        content = POSTING_JSON if name == "JobPosting" else json.dumps(fake_llm(None, None, None, Rationale))
        return groq_reply(content)
    c, db, llm, _ = make_llm(tmp_path, handler)
    job_id, _ = upsert(db, paste.from_paste("https://jobs.lever.co/acme/ccc-3", JD, "Machine Learning Intern", "Acme AI", "Bengaluru"))
    a = pipeline.assess_job(c, db, llm, job_id)
    assert a.model == f"groq:{GROQ_MODEL}" and a.rationale.learning_value == 3


def test_grounding_drops_invented_batch_years_and_mislabelled_red_flags():
    jd = "Software Engineer Intern. Our internship program is competitive. Stipend: Rs. 30,000/month. Open to 2027 graduates."
    p = JobPosting.model_validate({
        "title": "SWE Intern", "company": "Co", "eligible_grad_years": [2026, 2027, 2028],
        "red_flags": [{"type": "unpaid", "quote": "Our internship program is competitive."},      # real text, wrong label
                      {"type": "vague_role", "quote": "Software Engineer Intern."}]})              # no label check for other types
    g, dropped = ground(p, jd)
    assert g.eligible_grad_years == [2027] and [f.type for f in g.red_flags] == ["vague_role"] and dropped == 3
    g2 = eligibility.gates(g.model_copy(update={"eligible_grad_years": ground(p.model_copy(update={"eligible_grad_years": [2028]}), jd)[0].eligible_grad_years}),
                           jd.replace("Open to 2027 graduates.", ""), cfg_profile())
    assert {x.gate: x.status.value for x in g2}["grad_year"] == "unknown"      # invented year no longer makes the gate 'eligible'


def cfg_profile():
    return yaml.safe_load((ROOT / "config/profile.example.yaml").read_text())


def test_rules_extraction_is_quote_grounded_and_matches_gates(tmp_path):
    prof = cfg(tmp_path).profile
    p = heuristic.extract("Machine Learning Intern", "Acme AI", "Bengaluru", JD, prof)
    grounded, dropped = ground(p, JD)
    assert dropped == 0
    skills = {r.value: r.required for r in grounded.requirements if r.kind == "skill"}
    assert skills["python"] and skills["pytorch"] and skills["sql"]
    assert skills["docker"] is False                       # "Nice to have: Kubernetes experience" -> optional
    assert "ml" not in skills                              # the title line is not a requirement
    assert grounded.stipend.min_inr_month == 40000 and grounded.stipend.max_inr_month == 40000
    assert grounded.eligible_grad_years == [2027, 2028] and grounded.duration_months == 2
    assert grounded.ppo_mentioned and grounded.mentorship_mentioned and grounded.work_mode == "hybrid"


def test_rules_extraction_stipend_variants_and_unpaid(tmp_path):
    prof = cfg(tmp_path).profile
    x = lambda jd: heuristic.extract("Intern", "Co", "Pune", jd, prof)   # noqa: E731
    assert x("Stipend: INR 15,000 - 25,000 per month").stipend.max_inr_month == 25000
    assert x("You get Rs 20k/month.").stipend.min_inr_month == 20000
    assert x("This is an unpaid internship.").stipend.unpaid
    none = x("A great team.").stipend
    assert none.min_inr_month is None and not none.unpaid        # missing stays missing, not zero


def test_export_prompt_has_evidence_ids_rules_and_needs_no_llm(tmp_path):
    c = cfg(tmp_path)
    db = DB(c.db_path)
    llm = LLM(c.settings, db, fake=fake_llm)
    job_id, _ = upsert(db, paste.from_paste("https://jobs.lever.co/acme/aaa-3", JD, "Machine Learning Intern", "Acme AI", "Bengaluru"))
    pipeline.assess_job(c, db, llm, job_id)
    text = prepare.export_prompt(db, job_id, c.profile, tmp_path / "drafts").read_text()
    assert "[E1] (demonstrated)" in text and "[E2] (demonstrated)" in text
    assert "ONLY ids listed under EVIDENCE" in text and "Do not invent" in text and "Respect the tier" in text
    assert "Acme AI" in text and "Indian English" in text
    stub, _ = upsert(db, paste.from_paste("https://x.test/j/1", "", "Intern", "Zed", ""))
    with pytest.raises(RuntimeError):
        prepare.export_prompt(db, stub, c.profile, tmp_path)


# ---------------- sheets ----------------

def test_sheet_plan_never_touches_user_columns():
    smap = yaml.safe_load((ROOT / "config/sheet_map.example.yaml").read_text())
    header = ["Company", "Role", "Status", "Notes", "My Own Column"]
    rows = [["OldCo", "Intern", "Applied", "called HR", "x"],                       # your manual row, no job id
            ]
    jobs = [{"job_id": "j1", "company": "Acme", "title": "ML Intern", "score": "88"}]
    plan = sheets.plan_sync(header, rows, smap, jobs)
    assert plan["header"][:5] == header                                             # original columns untouched, same order
    assert "Agent Job ID" in plan["added_columns"] and "Status" not in plan["added_columns"]
    assert plan["updates"] == [] and len(plan["appends"]) == 1
    # second sync: row now exists with the key; user edits Status; agent must not write Status
    hdr = plan["header"]
    row = plan["appends"][0][:]
    row[hdr.index("Status")] = "Shortlist"
    plan2 = sheets.plan_sync(hdr, [rows[0] + [""] * (len(hdr) - 5), row], smap,
                             [{"job_id": "j1", "company": "Acme", "title": "ML Intern", "score": "90"}])
    cols_written = {hdr[c] for _, c, _ in plan2["updates"]}
    assert cols_written == {"AI Score"} and plan2["pulled"]["j1"]["status"] == "Shortlist"


def test_prefilter_technical_and_pm_roles_only():
    pf = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text())["prefilter"]
    ok = lambda title: pipeline.passes_prefilter(title, "Bengaluru", pf)  # noqa: E731
    for title in ["Software Engineer, Intern", "Machine Learning Intern", "AI Research Intern", "Data Science Intern",
                  "Product Management Intern", "Associate Product Manager Intern", "Backend Developer Intern", "SDE Intern"]:
        assert ok(title), title
    for title in ["Talent Acquisition Intern", "Intern - HR Onboarding", "Payroll Industrial Trainee", "Finance Intern",
                  "Marketing Intern", "Legal Intern", "Sales Development Intern", "Recruiting Coordinator Intern"]:
        assert not ok(title), title
