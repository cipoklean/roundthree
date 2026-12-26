from __future__ import annotations

import base64
import secrets
from typing import Any

from ..config import Settings
from ..db import Database
from ..gateway import Gateway


class AgentMailBase:
    def __init__(self, settings: Settings, db: Database | None = None):
        self.settings = settings
        self.db = db
        self.outbox: list[dict[str, Any]] = []

    @property
    def agent_address(self) -> str:
        stored = self.db.get_setting("agent_email") if self.db else None
        return (stored or self.settings.agent_email).lower()

    def _set(self, key: str, value: str) -> None:
        if self.db:
            self.db.set_setting(key, value)


class FakeAgentMail(AgentMailBase):
    def __init__(self, settings: Settings, db: Database | None = None):
        super().__init__(settings, db)
        self.messages: dict[str, dict[str, Any]] = {}
        self.webhook_secret = "whsec_" + base64.b64encode(b"roundthree-local-webhook-secret-32").decode()

    async def ensure_inbox(self) -> dict[str, Any]:
        self._set("inbox_id", "local-inbox")
        self._set("agent_email", self.agent_address)
        return {"id": "local-inbox", "address": self.agent_address}

    async def ensure_webhook(self, url: str) -> dict[str, Any]:
        self._set("webhook_url", url)
        self._set("webhook_status", "connected")
        return {"id": "local-webhook", "secret": self.webhook_secret, "url": url}

    async def get_message(self, message_id: str, inbox_id: str | None = None) -> dict[str, Any]:
        return self.messages[message_id]

    async def send(self, to: list[str], subject: str, text: str, html: str = "", cc: list[str] | None = None) -> dict[str, Any]:
        record = {"id": f"local-{len(self.outbox) + 1}", "from": self.agent_address, "to": to, "cc": cc or [], "subject": subject, "text": text, "html": html}
        self.outbox.append(record)
        return record


class AgentMail(AgentMailBase):
    def __init__(self, settings: Settings, db: Database, gateway: Gateway):
        super().__init__(settings, db)
        self.gateway = gateway

    async def ensure_inbox(self) -> dict[str, Any]:
        payload = {
            "username": self.settings.agent_username,
            "display_name": f"RoundThree for {self.settings.agency_name}",
            "client_id": "roundthree-inbox-v1",
        }
        try:
            response = await self.gateway.request("agentmail", "POST", "/v0/inboxes", json=payload)
        except Exception:
            payload["username"] = f"{self.settings.agent_username}-{secrets.token_hex(3)}"
            response = await self.gateway.request("agentmail", "POST", "/v0/inboxes", json=payload)
        inbox = response.json().get("inbox", response.json())
        inbox_id = str(inbox.get("inbox_id") or inbox.get("id"))
        address = inbox.get("address") or inbox.get("email") or f"{payload['username']}@agentmail.to"
        self._set("inbox_id", inbox_id)
        self._set("agent_email", address)
        return inbox

    async def ensure_webhook(self, url: str) -> dict[str, Any]:
        response = await self.gateway.request(
            "agentmail", "POST", "/v0/webhooks",
            json={"url": url, "event_types": ["message.received"], "inbox_ids": [self.db.get_setting("inbox_id")], "client_id": "roundthree-webhook-v1"},
        )
        data = response.json()
        self._set("webhook_url", url)
        self._set("webhook_status", "connected")
        return data

    async def get_message(self, message_id: str, inbox_id: str | None = None) -> dict[str, Any]:
        response = await self.gateway.request("agentmail", "GET", f"/v0/inboxes/{inbox_id or self.db.get_setting('inbox_id')}/messages/{message_id}")
        data = response.json()
        return data.get("message", data)

    async def send(self, to: list[str], subject: str, text: str, html: str = "", cc: list[str] | None = None) -> dict[str, Any]:
        response = await self.gateway.request(
            "agentmail", "POST", f"/v0/inboxes/{self.db.get_setting('inbox_id')}/messages/send",
            json={"to": to, "cc": cc or [], "subject": subject, "text": text, "html": html},
        )
        return response.json()


def make_agentmail(settings: Settings, db: Database | None = None, gateway: Gateway | None = None) -> AgentMailBase:
    if settings.mode == "local":
        return FakeAgentMail(settings, db)
    if gateway is None or db is None:
        raise ValueError("Real AgentMail requires a database and connector gateway")
    return AgentMail(settings, db, gateway)
