from internagent import web
from internagent.db import DB


def test_dashboard_escapes_listing_text_and_hides_ruled_out_jobs(tmp_path):
    db = DB(tmp_path / "agent.db")
    for job_id, title, elig in (("a", "<script>x</script> Intern", "unknown"), ("b", "Ruled Out Intern", "ineligible")):
        db.x("INSERT INTO jobs (job_id, company, title, location, canonical_url) VALUES (?,?,?,?,?)",
             (job_id, "Acme", title, "Remote", "javascript:alert(1)"))
        db.x("INSERT INTO assessments (job_id, score, priority, eligibility, body_json) VALUES (?,?,?,?,?)",
             (job_id, 50, "Good", elig, "{}"))
    page = web.render(db)
    assert "<script>x" not in page and "&lt;script&gt;" in page
    assert 'href="javascript:' not in page
    assert "Ruled Out Intern" not in page
    assert "Ruled Out Intern" in web.render(db, show_all=True)
