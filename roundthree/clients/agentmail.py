from __future__ import annotations

import base64
import secrets
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from typing import Any

from ..config import Settings
from ..db import Database, utcnow
from ..gateway import Gateway


class OutboundGuardError(PermissionError):
    pass


class OutboundRateLimitError(RuntimeError):
    pass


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

    def _authorize(self, recipients: list[str], change_order_id: int | None) -> None:
        if not self.db:
            return
        am = (self.db.get_setting("am_email") or self.settings.am_email).lower()
        non_am = [address for address in recipients if parseaddr(address)[1].lower() != am]
        if non_am:
            order = self.db.fetchone("SELECT status FROM change_orders WHERE id=?", (change_order_id,)) if change_order_id else None
            if not order or order["status"] != "sending":
                raise OutboundGuardError("Client email requires an AM-approved status transition")

    def _record(self, recipients: list[str], subject: str, change_order_id: int | None) -> None:
        if not self.db:
            return
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        if self.db.fetchone("SELECT COUNT(*) AS count FROM outbound_log WHERE at>=?", (since,))["count"] >= 20:
            raise OutboundRateLimitError("Outbound email limit of 20 per hour reached")
        self.db.execute("INSERT INTO outbound_log(at,recipients,subject,change_order_id) VALUES(?,?,?,?)", (utcnow(), ",".join(recipients), subject[:200], change_order_id))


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

    def _record_outbox(self, **record) -> dict[str, Any]:
        record.setdefault("id", f"local-{len(self.outbox) + 1}")
        record.setdefault("thread_id", f"thread-{len(self.outbox) + 1}")
        record.setdefault("from", self.agent_address)
        self.outbox.append(record)
        return record

    async def send(self, to: list[str], subject: str, text: str, html: str = "", cc: list[str] | None = None, change_order_id: int | None = None) -> dict[str, Any]:
        cc = cc or []
        self._authorize(to + cc, change_order_id)
        self._record(to + cc, subject, change_order_id)
        return self._record_outbox(to=to, cc=cc, subject=subject, text=text, html=html)

    async def reply(self, message_id: str, text: str, html: str, to: list[str], cc: list[str] | None = None, change_order_id: int | None = None) -> dict[str, Any]:
        cc = cc or []
        self._authorize(to + cc, change_order_id)
        self._record(to + cc, f"Reply to {message_id}", change_order_id)
        original = self.messages.get(message_id, {})
        return self._record_outbox(to=to, cc=cc, subject=f"Re: {original.get('subject', '')}", text=text, html=html, reply_to=message_id, thread_id=original.get("thread_id") or f"thread-{len(self.outbox) + 1}")

    async def download_attachment(self, message_id: str, attachment_id: str) -> bytes:
        message = await self.get_message(message_id)
        for index, attachment in enumerate(message.get("attachments", [])):
            if str(attachment.get("id") or attachment.get("attachment_id") or index) == str(attachment_id):
                content = attachment.get("content", b"")
                return base64.b64decode(content) if isinstance(content, str) else content
        raise KeyError(f"Unknown attachment {attachment_id}")


class AgentMail(AgentMailBase):
    def __init__(self, settings: Settings, db: Database, gateway: Gateway):
        super().__init__(settings, db)
        self.gateway = gateway

    async def ensure_inbox(self) -> dict[str, Any]:
        payload = {"username": self.settings.agent_username, "display_name": f"RoundThree for {self.settings.agency_name}", "client_id": "roundthree-inbox-v1"}
        try:
            response = await self.gateway.request("agentmail", "POST", "/v0/inboxes", json=payload)
        except Exception:
            payload["username"] = f"{self.settings.agent_username}-{secrets.token_hex(3)}"
            response = await self.gateway.request("agentmail", "POST", "/v0/inboxes", json=payload)
        data = response.json()
        inbox = data.get("inbox", data)
        inbox_id = str(inbox.get("inbox_id") or inbox.get("id"))
        address = inbox.get("address") or inbox.get("email") or f"{payload['username']}@agentmail.to"
        self._set("inbox_id", inbox_id)
        self._set("agent_email", address)
        return inbox

    async def ensure_webhook(self, url: str) -> dict[str, Any]:
        response = await self.gateway.request("agentmail", "POST", "/v0/webhooks", json={"url": url, "event_types": ["message.received"], "inbox_ids": [self.db.get_setting("inbox_id")], "client_id": "roundthree-webhook-v1"})
        data = response.json()
        self._set("webhook_url", url)
        self._set("webhook_status", "connected")
        return data

    async def get_message(self, message_id: str, inbox_id: str | None = None) -> dict[str, Any]:
        response = await self.gateway.request("agentmail", "GET", f"/v0/inboxes/{inbox_id or self.db.get_setting('inbox_id')}/messages/{message_id}")
        data = response.json()
        return data.get("message", data)

    async def send(self, to: list[str], subject: str, text: str, html: str = "", cc: list[str] | None = None, change_order_id: int | None = None) -> dict[str, Any]:
        cc = cc or []
        self._authorize(to + cc, change_order_id)
        self._record(to + cc, subject, change_order_id)
        response = await self.gateway.request("agentmail", "POST", f"/v0/inboxes/{self.db.get_setting('inbox_id')}/messages/send", json={"to": to, "cc": cc, "subject": subject, "text": text, "html": html})
        return response.json()

    async def reply(self, message_id: str, text: str, html: str, to: list[str], cc: list[str] | None = None, change_order_id: int | None = None) -> dict[str, Any]:
        cc = cc or []
        self._authorize(to + cc, change_order_id)
        self._record(to + cc, f"Reply to {message_id}", change_order_id)
        response = await self.gateway.request("agentmail", "POST", f"/v0/inboxes/{self.db.get_setting('inbox_id')}/messages/{message_id}/reply", json={"text": text, "html": html, "cc": cc})
        return response.json()

    async def download_attachment(self, message_id: str, attachment_id: str) -> bytes:
        response = await self.gateway.request("agentmail", "GET", f"/v0/inboxes/{self.db.get_setting('inbox_id')}/messages/{message_id}/attachments/{attachment_id}")
        return response.content


def make_agentmail(settings: Settings, db: Database | None = None, gateway: Gateway | None = None) -> AgentMailBase:
    if settings.mode == "local":
        return FakeAgentMail(settings, db)
    if gateway is None or db is None:
        raise ValueError("Real AgentMail requires a database and connector gateway")
    return AgentMail(settings, db, gateway)
