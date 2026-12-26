from __future__ import annotations

from typing import Any

from ..config import Settings


class FakeAgentMail:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.outbox: list[dict[str, Any]] = []

    async def send(self, to: list[str], subject: str, text: str, html: str = "", cc: list[str] | None = None) -> dict[str, Any]:
        record = {
            "id": f"local-{len(self.outbox) + 1}",
            "from": self.settings.agent_email,
            "to": to,
            "cc": cc or [],
            "subject": subject,
            "text": text,
            "html": html,
        }
        self.outbox.append(record)
        return record


def make_agentmail(settings: Settings) -> FakeAgentMail | None:
    return FakeAgentMail(settings) if settings.mode == "local" else None
