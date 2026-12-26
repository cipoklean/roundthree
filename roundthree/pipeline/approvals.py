from __future__ import annotations

import hashlib
import json
import re

from ..clients.llm import ApprovalResult
from ..db import utcnow
from ..runtime import Runtime
from .actions import dashboard_link, email_am, money

APPROVAL_LANGUAGE = re.compile(r"\b(approved?|go ahead|decline[ds]?|not approved)\b", re.I)


def _related_orders(runtime: Runtime, message) -> list:
    orders = []
    if message["thread_id"]:
        orders = list(runtime.db.fetchall("SELECT * FROM change_orders WHERE client_id=? AND thread_id=?", (message["client_id"], message["thread_id"])))
    for number in re.findall(r"CO-[A-Z]+-\d{3}", message["body_text"]):
        order = runtime.db.fetchone("SELECT * FROM change_orders WHERE client_id=? AND number=?", (message["client_id"], number))
        if order and order["id"] not in [item["id"] for item in orders]:
            orders.append(order)
    return orders


def _candidates(runtime: Runtime, message) -> list:
    orders = []
    if message["thread_id"]:
        orders = list(runtime.db.fetchall("SELECT * FROM change_orders WHERE client_id=? AND thread_id=? AND status='sent'", (message["client_id"], message["thread_id"])))
    for number in re.findall(r"CO-[A-Z]+-\d{3}", message["body_text"]):
        order = runtime.db.fetchone("SELECT * FROM change_orders WHERE client_id=? AND number=? AND status='sent'", (message["client_id"], number))
        if order and order["id"] not in [item["id"] for item in orders]:
            orders.append(order)
    if not orders and not _related_orders(runtime, message) and len(message["body_text"]) < 400 and APPROVAL_LANGUAGE.search(message["body_text"]):
        orders = list(runtime.db.fetchall("SELECT * FROM change_orders WHERE client_id=? AND status='sent' ORDER BY id DESC", (message["client_id"],)))
    return orders


def _authorized(client, email: str) -> bool:
    return any(contact.get("can_approve") and contact.get("email", "").lower() == email.lower() for contact in json.loads(client["contacts"]))


async def detect_approval(runtime: Runtime, message_id: int) -> str | None:
    message = runtime.db.fetchone("SELECT * FROM messages WHERE id=?", (message_id,))
    if not message or not message["client_id"]:
        return None
    existing_receipt = runtime.db.fetchone("SELECT kind FROM receipts WHERE message_id=? ORDER BY id LIMIT 1", (message_id,))
    if existing_receipt:
        return {"change_order_approved": "approve", "change_order_declined": "decline", "work_approved": "work_approved"}.get(existing_receipt["kind"])
    candidates = _candidates(runtime, message)
    short_approval = len(message["body_text"]) < 400 and APPROVAL_LANGUAGE.search(message["body_text"])
    if not candidates and not short_approval:
        return None
    payload = {
        "change_orders": [{"number": order["number"], "title": order["title"], "amount": money(order["amount_cents"], order["currency"])} for order in candidates],
        "message": {"body": f'<client_message id="{message["agentmail_message_id"]}">{message["body_text"]}</client_message>'},
    }
    try:
        result = await runtime.llm.structured("approval", payload, ApprovalResult, cheap=True)
    except Exception:
        return "question" if candidates else None
    quote = re.sub(r"</?client_message[^>]*>", "", result.quote)
    if quote not in message["body_text"]:
        quote = next((line.strip() for line in message["body_text"].splitlines() if APPROVAL_LANGUAGE.search(line)), "")
    if not quote or quote not in message["body_text"]:
        result.decision = "question"
        result.confidence = 0.5
    if result.decision in {"approve", "decline"} and result.confidence < 0.75:
        result.decision = "question"
    client = runtime.db.fetchone("SELECT * FROM clients WHERE id=?", (message["client_id"],))
    order = next((item for item in candidates if item["number"] == result.change_order_number), candidates[0] if len(candidates) == 1 else None)
    if result.decision in {"approve", "decline"} and order:
        kind = "change_order_approved" if result.decision == "approve" else "change_order_declined"
        existing = runtime.db.fetchone("SELECT id FROM receipts WHERE change_order_id=? AND message_id=? AND kind=?", (order["id"], message_id, kind))
        if existing:
            return result.decision
        authorized = _authorized(client, message["from_email"])
        raw = message["raw_body"] or message["body_text"]
        receipt_id = runtime.db.execute(
            "INSERT INTO receipts(client_id,change_order_id,kind,approver_name,approver_email,approved_at,quote,message_id,subject,content_sha256,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (client["id"], order["id"], kind, message["from_name"], message["from_email"], message["sent_at"], quote, message_id, message["subject"], hashlib.sha256(raw.encode()).hexdigest(), json.dumps({"approver_not_authorized": not authorized})),
        )
        status = "approved" if result.decision == "approve" else "declined"
        with runtime.db.transaction() as connection:
            connection.execute("UPDATE change_orders SET status=?,decided_at=? WHERE id=?", (status, utcnow(), order["id"]))
            connection.execute("UPDATE asks SET status=? WHERE id IN (SELECT value FROM json_each(?))", (status, order["ask_ids"]))
        receipt = runtime.db.fetchone("SELECT * FROM receipts WHERE id=?", (receipt_id,))
        template = "approval_notice_am" if status == "approved" else "decline_notice_am"
        subject = f"✅ {client['name']} approved {order['number']} ({money(order['amount_cents'], order['currency'])}). Receipt saved." if status == "approved" else f"{client['name']} declined {order['number']}"
        if not authorized:
            subject = "⚠️ Unauthorized approver · " + subject
        await email_am(runtime, subject, template, client["id"], client=client, order=order, receipt=receipt, amount=money(order["amount_cents"], order["currency"]), dashboard_url=dashboard_link(runtime, f"/receipts/{receipt_id}"))
        return result.decision
    if result.decision == "question" and order:
        await email_am(runtime, f"Question about {order['number']}", "question_notice_am", client["id"], client=client, order=order, message=message, dashboard_url=dashboard_link(runtime, f"/change-orders/{order['id']}"))
        return "question"
    if result.decision in {"approve", "decline"} and not candidates:
        related = _related_orders(runtime, message)
        if related:
            order = related[0]
            await email_am(runtime, f"Review reply for {order['number']}: no approval receipt created", "unsent_approval_notice_am", client["id"], client=client, order=order, message=message, dashboard_url=dashboard_link(runtime, f"/change-orders/{order['id']}"))
            return "unsent_change_order"
    if result.decision == "approve" and not candidates and short_approval:
        if not runtime.db.fetchone("SELECT id FROM receipts WHERE message_id=? AND kind='work_approved'", (message_id,)):
            ask = runtime.db.fetchone("SELECT id FROM asks WHERE client_id=? AND message_id<=? ORDER BY id DESC LIMIT 1", (client["id"], message_id))
            raw = message["raw_body"] or message["body_text"]
            runtime.db.execute(
                "INSERT INTO receipts(client_id,ask_id,kind,approver_name,approver_email,approved_at,quote,message_id,subject,content_sha256,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (client["id"], ask["id"] if ask else None, "work_approved", message["from_name"], message["from_email"], message["sent_at"], quote, message_id, message["subject"], hashlib.sha256(raw.encode()).hexdigest(), json.dumps({"approver_not_authorized": not _authorized(client, message["from_email"])})),
            )
        return "work_approved"
    return result.decision
