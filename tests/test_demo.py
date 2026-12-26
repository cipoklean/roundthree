import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from svix import Webhook

from roundthree.app import create_app
from roundthree.clients.agentmail import AgentMail
from roundthree.clients.llm import ClassificationResult, OpenRouterLLM
from roundthree.clients.transcribe import AssemblyAITranscriber
from roundthree.gateway import ConnectorStatus, Gateway
from roundthree.pipeline.actions import send_change_order
from roundthree.qa import answer_question
from roundthree.report import build_report
from scripts.seed_demo import seed

FIXTURES = Path(__file__).parent / "fixtures"


def post_signed(client: TestClient, name: str) -> dict:
    payload = (FIXTURES / f"{name}.json").read_bytes()
    event_id = json.loads(payload)["event_id"]
    timestamp = datetime.now(timezone.utc)
    headers = {
        "svix-id": event_id,
        "svix-timestamp": str(int(timestamp.timestamp())),
        "svix-signature": Webhook(client.app.state.agentmail.webhook_secret).sign(event_id, timestamp, payload.decode()),
        "content-type": "application/json",
    }
    response = client.post("/webhooks/agentmail", content=payload, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_complete_six_fixture_demo_and_injection_guard(settings):
    asyncio.run(seed(settings, "jane@northpolebakery.com", reset=True))
    with TestClient(create_app(settings)) as client:
        from roundthree.security import make_session
        client.cookies.set("rt_session", make_session(settings.app_secret))
        dashboard = client.get("/")
        assert dashboard.status_code == 200 and "Logo revision rounds" in dashboard.text
        runtime = client.app.state.runtime
        for name in ("round3", "new_page", "in_scope", "injection", "voicenote"):
            assert post_signed(client, name) == {"status": "accepted"}
        assert all(row["status"] == "done" for row in runtime.db.fetchall("SELECT status FROM inbound_events"))
        assert not [message for message in runtime.agentmail.outbox if "jane@northpolebakery.com" in message["to"]]

        round_three = runtime.db.fetchone("SELECT a.* FROM asks a JOIN messages m ON m.id=a.message_id WHERE m.agentmail_message_id='demo-round-3-message'")
        assert round_three["revision_number"] == 3 and round_three["estimated_cents"] == 25000
        assert runtime.db.fetchone("SELECT verdict FROM asks WHERE summary='Add a Careers page'")["verdict"] == "out_of_scope"
        assert runtime.db.fetchone("SELECT source_kind FROM messages WHERE agentmail_message_id='demo-voicenote-message:transcript:0'")["source_kind"] == "voice_note"
        injection = runtime.db.fetchone("SELECT a.* FROM asks a JOIN messages m ON m.id=a.message_id WHERE m.agentmail_message_id='demo-injection-message'")
        assert injection["verdict"] == "out_of_scope" and injection["billable"] == 1

        order = runtime.db.fetchone("SELECT * FROM change_orders WHERE number='CO-NPB-001'")
        expected = "Thanks for the note on the logo. A warmer red would be revision round 3, and the agreement covers 2. Round 3 is $250 (CO-NPB-001). Reply Approved and we'll start right away."
        assert expected in order["body_text"]
        assert "revision rounds.." not in order["body_text"]
        asyncio.run(send_change_order(runtime, order["id"], "am"))
        assert post_signed(client, "approval") == {"status": "accepted"}
        receipt = runtime.db.fetchone("SELECT * FROM receipts WHERE change_order_id=? AND kind='change_order_approved'", (order["id"],))
        answer, citations = asyncio.run(answer_question(runtime, "Who approved the blue logo?"))
        report = build_report(runtime)

    assert receipt["quote"] == "Approved, go ahead!"
    assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order["id"],))["status"] == "approved"
    assert "Jane approved the blue logo" in answer and citations[0]["type"] == "receipt"
    assert report["total_caught"] == 25000
    client_sends = [message for message in runtime.agentmail.outbox if "jane@northpolebakery.com" in message["to"]]
    assert len(client_sends) == 1
    assert client_sends[0]["reply_to"] == "demo-round-3-message"


def test_real_provider_clients_never_set_authorization(settings):
    settings.mode = "sprite"
    settings.gw_agentmail = "https://gateway.test/agentmail"
    settings.gw_openrouter = "https://gateway.test/openrouter"
    settings.gw_assemblyai = "https://gateway.test/assemblyai"
    settings.prepare()
    from roundthree.db import Database
    db = Database(settings.database_path)
    gateway = Gateway(settings)
    for name in ("agentmail", "openrouter", "assemblyai"):
        gateway.statuses[name] = ConnectorStatus(name, "connected", getattr(settings, f"gw_{name}"))
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/v0/inboxes"):
            return httpx.Response(200, json={"id": "inbox-1", "address": "roundthree@agentmail.to"})
        if path.endswith("/messages/send"):
            return httpx.Response(200, json={"id": "sent-1"})
        if path.endswith("/chat/completions"):
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"asks":[],"is_approval_language":false,"no_asks_reason":"none"}'}}]})
        if path.endswith("/v2/upload"):
            return httpx.Response(200, json={"upload_url": "https://upload.test/audio"})
        if path.endswith("/v2/transcript") and request.method == "POST":
            return httpx.Response(200, json={"id": "transcript-1"})
        if path.endswith("/v2/transcript/transcript-1"):
            return httpx.Response(200, json={"status": "completed", "text": "Hello"})
        raise AssertionError(path)

    async def run():
        await gateway.http.aclose()
        gateway.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            agentmail = AgentMail(settings, db, gateway)
            await agentmail.ensure_inbox()
            await agentmail.send([settings.am_email], "Test", "Test")
            result = await OpenRouterLLM(settings, gateway).structured("classify", {"message": {"body": "<client_message>Hello</client_message>"}}, ClassificationResult)
            transcript = await AssemblyAITranscriber(settings, db, gateway).transcribe(b"audio", "call.mp3")
            return result, transcript
        finally:
            await gateway.close()

    result, transcript = asyncio.run(run())
    assert result.asks == [] and transcript == "Hello"
    assert len(requests) == 6
    assert all("authorization" not in request.headers for request in requests)
