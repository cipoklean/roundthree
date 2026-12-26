import stat

from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.security import create_action_token


def test_setup_creates_inbox_webhook_and_private_secret(settings):
    with TestClient(create_app(settings)) as client:
        token = (settings.data_dir / "setup_url").read_text().strip().rsplit("k=", 1)[1]
        page = client.get("/setup", params={"k": token})
        response = client.post("/setup", data={"k": token, "step": 2})
        db = client.app.state.db

    assert page.status_code == 200
    assert response.status_code == 200
    assert "roundthree@agentmail.to" in response.text
    assert db.get_setting("inbox_id") == "local-inbox"
    assert db.get_setting("webhook_url") == "http://testserver/webhooks/agentmail"
    secret_path = settings.data_dir / "webhook_secret"
    assert secret_path.read_text().startswith("whsec_")
    assert stat.S_IMODE(secret_path.stat().st_mode) == 0o600


def test_setup_rejects_unknown_token(settings):
    with TestClient(create_app(settings)) as client:
        response = client.get("/setup", params={"k": "not-valid"})
    assert response.status_code == 401
