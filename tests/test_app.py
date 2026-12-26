from fastapi.testclient import TestClient

from roundthree.app import create_app


def test_healthz_uses_local_mode_and_ready_database(settings):
    with TestClient(create_app(settings)) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "service": "roundthree",
        "mode": "local",
        "database": "ready",
        "schema_version": 5,
    }
    assert settings.database_path.exists()
