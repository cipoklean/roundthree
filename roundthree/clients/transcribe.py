from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from ..config import Settings
from ..db import Database, utcnow
from ..gateway import Gateway


class FakeTranscriber:
    def __init__(self, settings: Settings, db: Database | None = None):
        self.settings = settings
        self.db = db

    async def transcribe(self, content: bytes, filename: str, event_id: str | None = None) -> str:
        try:
            decoded = content.decode().strip()
        except UnicodeDecodeError:
            decoded = ""
        return decoded or "Speaker 1: Could we try the logo in a warmer red? Just one small tweak."


class AssemblyAITranscriber:
    def __init__(self, settings: Settings, db: Database, gateway: Gateway):
        self.settings = settings
        self.db = db
        self.gateway = gateway

    async def transcribe(self, content: bytes, filename: str, event_id: str | None = None) -> str:
        upload = await self.gateway.request("assemblyai", "POST", "/v2/upload", content=content)
        upload_url = upload.json()["upload_url"]
        created = await self.gateway.request("assemblyai", "POST", "/v2/transcript", json={"audio_url": upload_url, "speaker_labels": True})
        transcript_id = created.json()["id"]
        if event_id:
            self.db.execute("INSERT INTO transcript_jobs(event_id,transcript_id,attachment_name,created_at) VALUES(?,?,?,?)", (event_id, transcript_id, filename, utcnow()))
        return await self._poll(transcript_id)

    def _text(self, data: dict) -> str:
        utterances = data.get("utterances") or []
        return "\n".join(f"Speaker {item['speaker']}: {item['text']}" for item in utterances) or data.get("text", "")

    def _completed(self, transcript_id: str, text: str) -> None:
        self.db.execute("UPDATE transcript_jobs SET status='done',text=? WHERE transcript_id=?", (text, transcript_id))
        job = self.db.fetchone("SELECT event_id FROM transcript_jobs WHERE transcript_id=?", (transcript_id,))
        if job:
            old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
            self.db.execute("UPDATE inbound_events SET status='received',received_at=? WHERE event_id=?", (old, job["event_id"]))

    async def _poll(self, transcript_id: str) -> str:
        for _ in range(200):
            response = await self.gateway.request("assemblyai", "GET", f"/v2/transcript/{transcript_id}")
            data = response.json()
            if data.get("status") == "completed":
                text = self._text(data)
                self._completed(transcript_id, text)
                return text
            if data.get("status") == "error":
                self.db.execute("UPDATE transcript_jobs SET status='error',text=? WHERE transcript_id=?", (data.get("error", "Transcription failed"), transcript_id))
                raise RuntimeError(data.get("error", "Transcription failed"))
            await asyncio.sleep(3)
        raise TimeoutError("Transcription did not finish within 10 minutes")

    async def resume_jobs(self) -> None:
        for job in self.db.fetchall("SELECT * FROM transcript_jobs WHERE status='pending'"):
            try:
                response = await self.gateway.request("assemblyai", "GET", f"/v2/transcript/{job['transcript_id']}")
                data = response.json()
                if data.get("status") == "completed":
                    self._completed(job["transcript_id"], self._text(data))
                elif data.get("status") == "error":
                    self.db.execute("UPDATE transcript_jobs SET status='error',text=? WHERE transcript_id=?", (data.get("error", "Transcription failed"), job["transcript_id"]))
            except Exception:
                continue


def make_transcriber(settings: Settings, db: Database | None = None, gateway: Gateway | None = None):
    if settings.mode == "local":
        return FakeTranscriber(settings, db)
    if db is None or gateway is None:
        raise ValueError("Real transcription requires a database and connector gateway")
    return AssemblyAITranscriber(settings, db, gateway)
