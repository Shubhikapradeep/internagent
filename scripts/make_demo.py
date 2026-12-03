"""Build docs/index.html: a read-only demo of the dashboard using made-up companies and listings."""
import json
import pathlib
import tempfile

from internagent import web
from internagent.db import DB

ROOT = pathlib.Path(__file__).resolve().parent.parent
db = DB(pathlib.Path(tempfile.mkdtemp()) / "agent.db")


def gates(year, location="eligible"):
    year_reason = {"eligible": "stated batches include yours", "unknown": "no batch or graduation year stated",
                   "ineligible": "listing is for an earlier batch"}[year]
    where = "matches your locations" if location == "eligible" else "outside your locations"
    return [{"gate": "grad_year", "status": year, "reason": year_reason},
            {"gate": "degree", "status": "eligible", "reason": "no degree restriction stated"},
            {"gate": "location", "status": location, "reason": where},
            {"gate": "deadline", "status": "eligible", "reason": "no deadline stated"},
            {"gate": "type", "status": "eligible", "reason": "internship"}]


ASSESSED = [
    ("Example Labs", "Software Engineer Intern", "Bengaluru", 86, "eligible", None),
    ("Sample Systems", "Machine Learning Intern", "Remote", 81, "eligible", None),
    ("Placeholder Inc", "Backend Engineering Intern", "Hyderabad", 78, "unknown", None),
    ("Demo Works", "AI Agent Engineer Intern", "Remote", 76, "unknown", None),
    ("Fictional Cloud", "Platform Engineering Intern", "Pune", 72, "unknown", None),
    ("Testbed AI", "Applied Research Intern", "Bengaluru", 70, "eligible", None),
    ("Mockingbird Data", "Data Engineering Intern", "Bengaluru", 66, "unknown", None),
    ("Specimen Health", "Full Stack Intern", "Remote", 63, "unknown", None),
    ("Example Labs", "Developer Tools Intern", "Bengaluru", 75, "eligible", "shortlisted"),
    ("Sample Systems", "LLM Evaluation Intern", "Remote", 80, "eligible", "shortlisted"),
    ("Demo Works", "Python Developer Intern", "Mumbai", 69, "unknown", "applied"),
    ("Testbed AI", "Frontend Intern", "Remote", 58, "unknown", "applied"),
    ("Fictional Cloud", "Security Engineering Intern", "Bengaluru", 44, "ineligible", None),
    ("Mockingbird Data", "Analytics Intern", "Gurugram", 38, "ineligible", None),
]
OTHERS = [("Specimen Health", "Marketing Intern", "Bengaluru, India"), ("Placeholder Inc", "Talent Acquisition Intern", "Noida, India"),
          ("Example Labs", "Content Intern", "Bengaluru, India"), ("Demo Works", "Design Intern", "Pune, India")]

for n, (company, title, place, score, eligibility, event) in enumerate(ASSESSED):
    job = f"s{n}"
    db.x("INSERT INTO jobs (job_id, company, title, location, status) VALUES (?,?,?,?,?)", (job, company, title, place, "assessed"))
    parts = {"role": 1.0, "skills": score / 100, "learning": 0.5, "experience": 1.0, "location": 1.0, "stipend": 0.4}
    body = {"gates": gates(eligibility), "subscores": parts, "rationale": {"next_action": "Read the listing and confirm anything marked unclear."}}
    db.x("INSERT INTO assessments (job_id, score, priority, eligibility, body_json) VALUES (?,?,?,?,?)",
         (job, score, "Good", eligibility, json.dumps(body)))
    if event:
        db.add_event(job, event)
for n, (company, title, place) in enumerate(OTHERS):
    db.x("INSERT INTO jobs (job_id, company, title, location, status) VALUES (?,?,?,?,?)", (f"o{n}", company, title, place, "filtered"))

page = web.render(db, note="Demo · every company and listing here is made up")
(ROOT / "docs" / "index.html").write_text(page)
