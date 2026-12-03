import threading

import httpx

from internagent import web
from internagent.db import DB


def make_db(tmp_path):
    db = DB(tmp_path / "agent.db")
    for job_id, title, elig in (("a", "<script>x</script> Intern", "unknown"), ("b", "Ruled Out Intern", "ineligible")):
        db.x("INSERT INTO jobs (job_id, company, title, location, canonical_url) VALUES (?,?,?,?,?)",
             (job_id, "Acme", title, "Remote", "javascript:alert(1)"))
        db.x("INSERT INTO assessments (job_id, score, priority, eligibility, body_json) VALUES (?,?,?,?,?)",
             (job_id, 50, "Good", elig, "{}"))
    return db


def tabs(db):
    return {j["job_id"]: j["tab"] for j in web.load_jobs(db)}


def test_dashboard_escapes_listing_text_and_sorts_into_tabs(tmp_path):
    db = make_db(tmp_path)
    page = web.render(db)
    assert "<script>x" not in page and "&lt;script&gt;" in page
    assert 'href="javascript:' not in page
    assert tabs(db) == {"a": "inbox", "b": "out"}


def test_marking_needs_the_page_token(tmp_path):
    db = make_db(tmp_path)
    server = web.make_server(db.path, port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        form = {"job_id": "a", "event": "applied", "tab": "inbox"}
        assert httpx.post(base + "/mark", data={**form, "token": "wrong"}).status_code == 403
        assert tabs(db)["a"] == "inbox"
        token = httpx.get(base + "/").text.split('name="token" value="')[1].split('"')[0]
        assert httpx.post(base + "/mark", data={**form, "token": token}).status_code == 303
        assert tabs(db)["a"] == "applied"
        assert httpx.post(base + "/mark", data={**form, "token": token, "event": "nope"}).status_code == 400
        httpx.post(base + "/mark", data={**form, "token": token, "event": "reset"})
        assert tabs(db)["a"] == "inbox"
    finally:
        server.shutdown()
        server.server_close()


def test_unassessed_india_internships_are_listed_without_a_score(tmp_path):
    db = make_db(tmp_path)
    for job_id, title, place in (("c", "Content Intern", "Bengaluru, India"), ("d", "Internal Auditor", "Bengaluru, India"),
                                 ("e", "Finance Intern", "New York")):
        db.x("INSERT INTO jobs (job_id, company, title, location, status) VALUES (?,?,?,?,?)", (job_id, "Acme", title, place, "filtered"))
    assert tabs(db) == {"a": "inbox", "b": "out", "c": "other"}
    assert "Not assessed" in web.render(db)
    assert 'action="/mark"' not in web.render(db)
