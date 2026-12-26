from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from typing import Any

from ..db import Database, utcnow
from ..security import create_action_token
from .actions import create_alert_for_message, dashboard_link, dispatch_due_alerts, email_am
from .approvals import detect_approval
from .classify import classify_message
from .commands import handle_am_message
from .extract import clean_message, parse_forwarded, strip_signature
from .router import normalize_email, route_message

log = logging.getLogger(__name__)


def _event_message(payload: dict) -> dict:
    return payload.get("message") or payload.get("data", {}).get("message") or payload.get("data") or payload


def _addresses(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [normalize_email(value)]
    if isinstance(value, dict):
        return [normalize_email(value.get("email") or value.get("address") or value.get("value") or "")]
    return [address for item in value for address in _addresses(item) if address]


def _sent_at(message: dict) -> str:
    value = message.get("date") or message.get("sent_at") or message.get("created_at")
    if not value:
        return utcnow()
    try:
        parsed = parsedate_to_datetime(value) if isinstance(value, str) else None
        if parsed:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        pass
    return str(value)


async def process_event(db: Database, event_id: str, settings=None, agentmail=None, llm=None, runtime=None) -> None:
    if runtime:
        settings, agentmail, llm = runtime.settings, runtime.agentmail, runtime.llm
    with db.transaction() as connection:
        event = connection.execute("SELECT * FROM inbound_events WHERE event_id=?", (event_id,)).fetchone()
        if not event or event["status"] in {"done", "ignored"} or event["attempts"] >= 3:
            return
        connection.execute("UPDATE inbound_events SET status='processing',attempts=attempts+1,error=NULL WHERE event_id=?", (event_id,))
    try:
        event = db.fetchone("SELECT payload FROM inbound_events WHERE event_id=?", (event_id,))
        ignored = await process_payload(db, event_id, json.loads(event["payload"]), settings, agentmail, llm, runtime)
        db.execute("UPDATE inbound_events SET status=? WHERE event_id=?", ("ignored" if ignored else "done", event_id))
    except Exception as exc:
        log.exception("Event %s failed", event_id)
        current = db.fetchone("SELECT attempts FROM inbound_events WHERE event_id=?", (event_id,))
        status = "error" if current and current["attempts"] >= 3 else "received"
        db.execute("UPDATE inbound_events SET status=?,error=? WHERE event_id=?", (status, str(exc)[:200], event_id))


async def process_payload(db: Database, event_id: str, payload: dict, settings, agentmail, llm, runtime=None) -> bool:
    if (payload.get("event_type") or payload.get("type") or "message.received") != "message.received":
        return True
    message = _event_message(payload)
    message_id = str(message.get("message_id") or message.get("id") or event_id)
    if not (message.get("extracted_text") or message.get("text") or message.get("html")):
        message = await agentmail.get_message(message_id, payload.get("inbox_id"))
    elif settings.mode == "local" and hasattr(agentmail, "messages"):
        agentmail.messages[message_id] = message
    from_value = message.get("from") or message.get("from_email") or ""
    if isinstance(from_value, dict):
        from_email = normalize_email(from_value.get("email") or from_value.get("address") or "")
        from_name = from_value.get("name") or ""
    else:
        from_name, address = parseaddr(str(from_value))
        from_email = normalize_email(address)
    agent_address = agentmail.agent_address
    if from_email == agent_address:
        return True
    cleaned, raw = clean_message(message)
    am_address = (db.get_setting("am_email") or settings.am_email).lower()
    forwarded = parse_forwarded(raw) if from_email == am_address else None
    thread_id = str(message.get("thread_id") or message.get("threadId") or "") or None
    route = route_message(db, from_email, thread_id, am_address, agent_address, forwarded.from_email if forwarded else None)
    if route.ignore:
        return True
    if forwarded:
        body = strip_signature(forwarded.body)
        source_kind = "forwarded_email"
        speaker_email = forwarded.from_email
        speaker_name = forwarded.from_name
        subject = forwarded.subject or message.get("subject")
    else:
        body = cleaned
        source_kind = "email"
        speaker_email = from_email
        speaker_name = from_name
        subject = message.get("subject")
    if not body:
        return True
    if db.fetchone("SELECT id FROM messages WHERE agentmail_message_id=?", (message_id,)):
        return False
    message_pk = db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,from_name,to_emails,cc_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (message_id, thread_id, route.client_id, "inbound", speaker_email, speaker_name, json.dumps(_addresses(message.get("to"))), json.dumps(_addresses(message.get("cc"))), subject, _sent_at(message), body, raw, source_kind, route.role),
    )
    if runtime and route.gmail_forwarding:
        await email_am(runtime, "Finish Gmail forwarding", "gmail_forwarding_relay", body=raw)
    elif runtime and route.unknown:
        links = []
        for client in db.fetchall("SELECT * FROM clients WHERE status='active'"):
            token = create_action_token(db, f"assign_client:{client['id']}", message_pk)
            links.append({"name": client["name"], "url": dashboard_link(runtime, f"/a/{token}")})
        ignore_token = create_action_token(db, "ignore_unknown", message_pk)
        await email_am(runtime, "Unknown sender, which client is this?", "unknown_sender_am", sender=speaker_email, email_subject=subject or "", links=links, ignore_url=dashboard_link(runtime, f"/a/{ignore_token}"))
    elif runtime and route.role == "am" and not forwarded:
        await handle_am_message(runtime, message_pk, message)
    elif route.client_id and route.role == "client":
        decision = await detect_approval(runtime, message_pk) if runtime else None
        if decision not in {"approve", "decline", "work_approved"}:
            await classify_message(db, llm, message_pk)
            if runtime:
                await create_alert_for_message(runtime, message_pk)
    if runtime:
        await dispatch_due_alerts(runtime)
    return False


async def recover_stuck(db: Database, settings=None, agentmail=None, llm=None, runtime=None) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    events = db.fetchall("SELECT event_id FROM inbound_events WHERE status IN ('received','processing') AND received_at<? ORDER BY id", (cutoff,))
    for event in events:
        await process_event(db, event["event_id"], settings, agentmail, llm, runtime)
