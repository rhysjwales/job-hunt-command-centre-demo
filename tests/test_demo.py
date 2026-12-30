from dataclasses import replace

from fastapi.testclient import TestClient

from app.config import get_settings, load_profile
from app.db import db_session
from app.engine.contact import classify_contact_signal
from app.engine.outcomes import normalise_outcome
from app.engine.submit import submit_application
from scripts.seed_demo import seed


def test_fictional_data_loads_once():
    s = get_settings()
    seed()
    with db_session(s.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 12
        assert conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE scored_at IS NULL").fetchone()[0] == 0
    assert load_profile(s)["candidate"]["name"] == "Alex Morgan"


def test_main_pages_render():
    from app.main import app

    client = TestClient(app)
    for path in ["/", "/jobs", "/jobs/1", "/applications", "/applications/1",
                 "/analytics", "/email", "/followups", "/queue", "/settings"]:
        response = client.get(path)
        assert response.status_code == 200, path


def test_demo_never_submits_applications():
    s = replace(get_settings(), auto_apply_enabled=True, auto_apply_reviewed=True,
                greenhouse_job_board_api_key="demo-placeholder")
    assert not s.submission_allowed()
    result = submit_application({}, {}, settings=s)
    assert result["status"] == "switched_off"


def test_contact_is_distinguished_from_receipts():
    assert classify_contact_signal("Interview invitation", "Please join us for an interview") == "contact"
    assert classify_contact_signal("Application received", "We received your application") != "contact"


def test_rejected_application_stays_rejected():
    assert normalise_outcome("Rejected after interview") == "rejected"
