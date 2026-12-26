import json
import time
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from svix import Webhook

from roundthree.app import create_app
from roundthree.db import Database


def signed_request(client: TestClient, event: dict, secret: str):
    body = json.dumps(event, separators=(",", ":"))
    event_id = event["event_id"]
    timestamp = datetime.now(timezone.utc)
    signature = Webhook(secret).sign(event_id, timestamp, body)
    headers = {
        "svix-id": event_id,
        "svix-timestamp": str(int(timestamp.timestamp())),
        "svix-signature": signature,
        "content-type": "application/json",
    }
    return client.post("/webhooks/agentmail", content=body, headers=headers)


def test_bad_signature_is_rejected(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/webhooks/agentmail",
            json={"event_id": "bad-event", "event_type": "message.received"},
            headers={"svix-id": "bad-event", "svix-timestamp": str(int(time.time())), "svix-signature": "v1,invalid"},
        )

    assert response.status_code == 401
    assert not client.app.state.db.fetchone("SELECT * FROM inbound_events WHERE event_id='bad-event'")


def test_duplicate_event_is_processed_once(settings):
    event = {"event_id": "event-duplicate", "event_type": "message.received", "message": {"id": "message-1", "from": "someone@example.test", "text": "Hello"}}
    with TestClient(create_app(settings)) as client:
        secret = client.app.state.agentmail.webhook_secret
        first = signed_request(client, event, secret)
        second = signed_request(client, event, secret)
        stored = client.app.state.db.fetchone("SELECT * FROM inbound_events WHERE event_id=?", (event["event_id"],))

    assert first.status_code == 200
    assert first.json() == {"status": "accepted"}
    assert second.json() == {"status": "duplicate"}
    assert stored["status"] == "done"
    assert stored["attempts"] == 1


def test_client_webhook_is_routed_and_classified(settings):
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        from roundthree.db import utcnow
        client_id = db.execute("INSERT INTO clients(name,slug,domains,contacts,status,created_at) VALUES('Client','client','[]',?,'active',?)", (json.dumps([{"name": "Jane", "email": "jane@client.test", "can_approve": True}]), utcnow()))
        db.execute("INSERT INTO scope_items(client_id,key,title,kind,included_qty,unit,overage_rate_cents,confirmed) VALUES(?,'logo-revisions','Logo revisions','revisions',2,'rounds',25000,1)", (client_id,))
        event = {"event_id": "client-event", "event_type": "message.received", "message": {"id": "client-message", "thread_id": "client-thread", "from": {"name": "Jane", "email": "jane@client.test"}, "text": "Could we try the logo in a warmer red?", "subject": "Logo"}}
        response = signed_request(client, event, client.app.state.agentmail.webhook_secret)
        ask = db.fetchone("SELECT * FROM asks")

    assert response.status_code == 200
    assert ask["client_id"] == client_id
    assert ask["verdict"] == "revision"
    assert ask["revision_number"] == 1


def test_startup_recovers_stuck_processing_event(settings):
    settings.prepare()
    database = Database(settings.database_path)
    old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
    database.execute(
        "INSERT INTO inbound_events(event_id,received_at,payload,status,attempts) VALUES('stuck-event',?,?,'processing',1)",
        (old, json.dumps({"event_id": "stuck-event", "event_type": "message.received", "message": {"id": "stuck-message", "from": "unknown@example.test", "text": "Hello"}})),
    )

    with TestClient(create_app(settings)):
        pass

    stored = database.fetchone("SELECT * FROM inbound_events WHERE event_id='stuck-event'")
    assert stored["status"] == "done"
    assert stored["attempts"] == 2
