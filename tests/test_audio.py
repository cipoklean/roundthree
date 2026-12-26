import asyncio
import base64
import json

import httpx
from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.clients.transcribe import AssemblyAITranscriber
from roundthree.db import Database, utcnow
from roundthree.gateway import ConnectorStatus, Gateway
from roundthree.pipeline.processor import process_payload


def seed_client(runtime):
    db = runtime.db
    client_id = db.execute(
        "INSERT INTO clients(name,slug,domains,contacts,status,created_at) VALUES('Client','client','[]',?,'active',?)",
        (json.dumps([{"name": "Jane", "email": "jane@client.test", "can_approve": True}]), utcnow()),
    )
    db.execute("INSERT INTO scope_items(client_id,key,title,kind,included_qty,unit,overage_rate_cents,confirmed) VALUES(?,'logo-revisions','Logo revisions','revisions',2,'rounds',25000,1)", (client_id,))
    return client_id


def voice_event(event_id="voice-event", message_id="voice-message"):
    transcript = "Speaker 1: Could we try the logo in a warmer red? Just one small tweak."
    return {
        "event_id": event_id,
        "event_type": "message.received",
        "message": {
            "id": message_id,
            "thread_id": "voice-thread",
            "from": {"name": "Jane", "email": "jane@client.test"},
            "text": "Voice note",
            "attachments": [{"id": "audio-1", "filename": "voice-note.m4a", "content_type": "audio/mp4", "content": base64.b64encode(transcript.encode()).decode()}],
        },
    }


def test_voice_attachment_becomes_transcript_and_ask_once(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        client_id = seed_client(runtime)
        payload = voice_event()
        asyncio.run(process_payload(runtime.db, "voice-event", payload, runtime.settings, runtime.agentmail, runtime.llm, runtime))
        asyncio.run(process_payload(runtime.db, "voice-event", payload, runtime.settings, runtime.agentmail, runtime.llm, runtime))
        transcript = runtime.db.fetchone("SELECT * FROM messages WHERE source_kind='voice_note'")
        ask = runtime.db.fetchone("SELECT * FROM asks WHERE message_id=?", (transcript["id"],))

    assert transcript["client_id"] == client_id
    assert transcript["body_text"].startswith("Speaker 1:")
    assert ask["verdict"] == "revision"
    assert ask["quote"] in transcript["body_text"]
    assert runtime.db.fetchone("SELECT COUNT(*) AS count FROM messages")["count"] == 2
    assert runtime.db.fetchone("SELECT COUNT(*) AS count FROM asks")["count"] == 1


def test_unavailable_transcription_notifies_am_without_client_send(settings):
    class BrokenTranscriber:
        async def transcribe(self, content, filename, event_id=None):
            raise RuntimeError("Not connected")

    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        seed_client(runtime)
        runtime.transcriber = BrokenTranscriber()
        asyncio.run(process_payload(runtime.db, "voice-event", voice_event(), runtime.settings, runtime.agentmail, runtime.llm, runtime))

    assert runtime.agentmail.outbox[-1]["to"] == [settings.am_email]
    assert "transcription unavailable" in runtime.agentmail.outbox[-1]["subject"]
    assert all("jane@client.test" not in message["to"] for message in runtime.agentmail.outbox)


def test_real_transcriber_uploads_polls_and_marks_recovery(settings):
    settings.mode = "sprite"
    settings.gw_assemblyai = "https://gateway.test/assembly"
    db = Database(settings.database_path)
    db.execute("INSERT INTO inbound_events(event_id,received_at,payload) VALUES('audio-event',?,'{}')", (utcnow(),))
    gateway = Gateway(settings)
    gateway.statuses["assemblyai"] = ConnectorStatus("assemblyai", "connected", settings.gw_assemblyai)
    paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append((request.method, request.url.path))
        assert "authorization" not in request.headers
        if request.url.path.endswith("/v2/upload"):
            return httpx.Response(200, json={"upload_url": "https://upload.test/audio"})
        if request.url.path.endswith("/v2/transcript") and request.method == "POST":
            return httpx.Response(200, json={"id": "transcript-1"})
        return httpx.Response(200, json={"status": "completed", "utterances": [{"speaker": "A", "text": "Add a page"}]})

    async def run():
        await gateway.http.aclose()
        gateway.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        transcriber = AssemblyAITranscriber(settings, db, gateway)
        try:
            return await transcriber.transcribe(b"audio", "call.mp3", "audio-event")
        finally:
            await gateway.close()

    text = asyncio.run(run())
    job = db.fetchone("SELECT * FROM transcript_jobs")
    event = db.fetchone("SELECT * FROM inbound_events WHERE event_id='audio-event'")
    assert text == "Speaker A: Add a page"
    assert job["status"] == "done"
    assert event["status"] == "received"
    assert [(method, path.rsplit('/', 1)[-1]) for method, path in paths] == [("POST", "upload"), ("POST", "transcript"), ("GET", "transcript-1")]
