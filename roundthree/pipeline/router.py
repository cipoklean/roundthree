from __future__ import annotations

import json
from dataclasses import dataclass
from email.utils import parseaddr

from ..db import Database

FREE_MAIL = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "aol.com", "proton.me", "protonmail.com", "live.com", "msn.com"}


@dataclass
class RouteResult:
    role: str
    client_id: int | None
    ignore: bool = False
    gmail_forwarding: bool = False
    unknown: bool = False


def normalize_email(value: str) -> str:
    return parseaddr(value or "")[1].strip().lower()


def route_message(db: Database, from_email: str, thread_id: str | None, am_email: str, agent_email: str, original_sender: str | None = None) -> RouteResult:
    sender = normalize_email(from_email)
    if sender == normalize_email(agent_email):
        return RouteResult("agent", None, ignore=True)
    if sender == "forwarding-noreply@google.com":
        return RouteResult("unknown", None, gmail_forwarding=True)
    if sender == normalize_email(am_email) and not original_sender:
        return RouteResult("am", None)
    effective = normalize_email(original_sender or sender)
    clients = db.fetchall("SELECT * FROM clients WHERE status != 'archived' ORDER BY id")
    for client in clients:
        contacts = json.loads(client["contacts"])
        if any(normalize_email(contact.get("email", "")) == effective for contact in contacts):
            return RouteResult("client", client["id"])
    domain = effective.rsplit("@", 1)[-1]
    if domain not in FREE_MAIL:
        for client in clients:
            if domain in [item.lower() for item in json.loads(client["domains"])]:
                return RouteResult("client", client["id"])
    if thread_id:
        message = db.fetchone("SELECT client_id FROM messages WHERE thread_id=? AND client_id IS NOT NULL ORDER BY id DESC LIMIT 1", (thread_id,))
        if message:
            return RouteResult("client", message["client_id"])
    return RouteResult("unknown", None, unknown=True)
