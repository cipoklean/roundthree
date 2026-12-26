from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.security import make_session


def test_full_setup_burns_token_and_dashboard_requires_session(settings):
    with TestClient(create_app(settings)) as client:
        private = client.get("/new-client", follow_redirects=False)
        token = (settings.data_dir / "setup_url").read_text().strip().rsplit("k=", 1)[1]
        step1 = client.post("/setup", data={"k": token, "step": 1, "agency_name": "Tinsel Studio", "am_name": "Holly Berry", "am_email": "holly@example.test", "timezone": "UTC", "currency": "USD"}, follow_redirects=False)
        step2 = client.post("/setup", data={"k": token, "step": 2}, follow_redirects=False)
        step3 = client.post("/setup", data={"k": token, "step": 3, "passphrase": "correct horse battery"}, follow_redirects=False)
        burned = client.get("/setup", params={"k": token})
        client.cookies.set("rt_session", make_session(settings.app_secret))
        dashboard = client.get("/")
        missing_csrf = client.post("/new-client", data={"name": "Client"})

    assert private.status_code == 303
    assert private.headers["location"] == "/login"
    assert step1.status_code == step2.status_code == step3.status_code == 303
    assert burned.status_code == 401
    assert dashboard.status_code == 200
    assert missing_csrf.status_code == 403


def test_login_rejects_wrong_passphrase(settings):
    settings.prepare()
    from roundthree.db import Database
    from roundthree.security import hash_passphrase
    db = Database(settings.database_path)
    db.set_setting("dashboard_passphrase", hash_passphrase("correct horse battery"))

    with TestClient(create_app(settings)) as client:
        wrong = client.post("/login", data={"passphrase": "wrong"})
        right = client.post("/login", data={"passphrase": "correct horse battery"}, follow_redirects=False)

    assert wrong.status_code == 401
    assert right.status_code == 303
    assert right.cookies["rt_session"]
