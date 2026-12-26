from __future__ import annotations

import asyncio
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..clients.llm import ChangeOrderDraft
from ..db import utcnow
from ..runtime import Runtime
from ..security import create_action_token

emails = Environment(loader=FileSystemLoader(str(Path(__file__).parent.parent / "templates")), autoescape=select_autoescape(["html"]))


def money(cents: int | None, currency: str = "USD") -> str:
    cents = cents or 0
    symbol = "$" if currency == "USD" else f"{currency} "
    return f"{symbol}{cents / 100:,.0f}" if cents % 100 == 0 else f"{symbol}{cents / 100:,.2f}"


def am_email(runtime: Runtime) -> str:
    return (runtime.db.get_setting("am_email") or runtime.settings.am_email).lower()


def dashboard_link(runtime: Runtime, path: str = "/") -> str:
    return f"{runtime.settings.public_base_url}{path}"


def render_email(name: str, **context) -> tuple[str, str]:
    text = emails.get_template(f"{name}.txt").render(**context, money=money)
    html = emails.get_template(f"{name}.html").render(**context, money=money)
    return text, html


def _message_fields(result: dict) -> tuple[str, str | None]:
    data = result.get("message", result)
    return str(data.get("message_id") or data.get("id") or f"sent-{utcnow()}"), data.get("thread_id")


def record_outbound(runtime: Runtime, result: dict, client_id: int | None, to: list[str], cc: list[str], subject: str, text: str, thread_id: str | None = None) -> int:
    message_id, result_thread = _message_fields(result)
    existing = runtime.db.fetchone("SELECT id FROM messages WHERE agentmail_message_id=?", (message_id,))
    if existing:
        return existing["id"]
    return runtime.db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,to_emails,cc_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (message_id, thread_id or result_thread, client_id, "outbound", runtime.agentmail.agent_address, json.dumps(to), json.dumps(cc), subject, utcnow(), text, text, "email", "agent"),
    )


async def email_am(runtime: Runtime, subject: str, template: str, client_id: int | None = None, **context) -> dict:
    context.setdefault("dashboard_url", dashboard_link(runtime))
    text, html = render_email(template, **context)
    recipient = am_email(runtime)
    result = await runtime.agentmail.send([recipient], subject, text, html)
    record_outbound(runtime, result, client_id, [recipient], [], subject, text)
    return result


def _next_number(runtime: Runtime, client) -> str:
    code = "NPB" if client["slug"] == "northpole-bakery" else re.sub(r"[^A-Z0-9]", "", client["name"].upper())[:3].ljust(3, "X")
    count = runtime.db.fetchone("SELECT COUNT(*) AS count FROM change_orders WHERE client_id=?", (client["id"],))["count"]
    return f"CO-{code}-{count + 1:03d}"


async def create_alert_for_message(runtime: Runtime, message_id: int) -> int | None:
    message = runtime.db.fetchone("SELECT * FROM messages WHERE id=?", (message_id,))
    if not message:
        return None
    asks = runtime.db.fetchall("SELECT * FROM asks WHERE message_id=? AND (billable=1 OR verdict='unclear')", (message_id,))
    if not asks:
        return None
    for order in runtime.db.fetchall("SELECT ask_ids FROM change_orders WHERE client_id=? AND status IN ('draft','sending','sent','approved')", (message["client_id"],)):
        if any(ask["id"] in json.loads(order["ask_ids"]) for ask in asks):
            return None
    client = runtime.db.fetchone("SELECT * FROM clients WHERE id=?", (message["client_id"],))
    number = _next_number(runtime, client)
    amount = sum(ask["estimated_cents"] or 0 for ask in asks)
    contacts = json.loads(client["contacts"])
    approver = next((contact for contact in contacts if contact.get("can_approve")), None)
    to_email = (approver or {}).get("email") or message["from_email"]
    contact_name = (approver or {}).get("name") or parseaddr(to_email)[0] or "there"
    first = asks[0]
    item = runtime.db.fetchone("SELECT * FROM scope_items WHERE id=?", (first["scope_item_id"],)) if first["scope_item_id"] else None
    low = any(ask["confidence"] < 0.6 or ask["verdict"] == "unclear" for ask in asks)
    allowance = (item["sow_quote"] if item else "the currently confirmed scope") or "the currently confirmed scope"
    payload = {
        "client": client["name"], "contact_name": contact_name,
        "asks": [{"quote": ask["quote"], "summary": ask["summary"]} for ask in asks],
        "sow_allowance": allowance, "amount_display": money(amount, client["currency"]),
        "am_name": runtime.db.get_setting("am_name") or runtime.settings.am_name or "Account Manager",
        "agency_name": runtime.db.get_setting("agency_name") or runtime.settings.agency_name,
        "number": number, "short_title": first["summary"],
    }
    try:
        draft = await runtime.llm.structured("change_order", payload, ChangeOrderDraft)
        if payload["amount_display"] not in draft.body_text or number not in draft.body_text:
            raise ValueError("Draft omitted required details")
        title, body = draft.title, draft.body_text
    except Exception:
        title = first["summary"]
        body = f"Hi {contact_name},\n\nYou asked us to {title[0].lower() + title[1:]}. The SOW includes {allowance}. This additional work is {payload['amount_display']} under {number}.\n\nReply 'Approved' to go ahead and we'll get started.\n\nBest,\n{payload['am_name']}"
    order_id = runtime.db.execute(
        "INSERT INTO change_orders(client_id,ask_ids,number,title,body_text,amount_cents,currency,to_email,thread_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (client["id"], json.dumps([ask["id"] for ask in asks]), number, title, body, amount, client["currency"], to_email, message["thread_id"], utcnow()),
    )
    due = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
    runtime.db.execute("INSERT INTO pending_alerts(change_order_id,client_id,due_at,low_confidence) VALUES(?,?,?,?)", (order_id, client["id"], due, int(low)))
    runtime.db.execute("INSERT INTO audit_log(at,actor,action,detail) VALUES(?,?,?,?)", (utcnow(), "agent", "change_order_drafted", json.dumps({"change_order_id": order_id})))
    return order_id


def _action_urls(runtime: Runtime, order_id: int, low: bool) -> dict[str, str]:
    actions = {} if low else {"send": "send_co"}
    actions.update({"edit": "edit_co", "waive": "waive", "dismiss": "dismiss"})
    return {name: dashboard_link(runtime, "/a/" + create_action_token(runtime.db, action, order_id)) for name, action in actions.items()}


async def _send_alert(runtime: Runtime, order, digest_orders: list | None = None) -> None:
    asks = [runtime.db.fetchone("SELECT * FROM asks WHERE id=?", (ask_id,)) for ask_id in json.loads(order["ask_ids"])]
    asks = [ask for ask in asks if ask]
    message = runtime.db.fetchone("SELECT * FROM messages WHERE id=?", (asks[0]["message_id"],))
    client = runtime.db.fetchone("SELECT * FROM clients WHERE id=?", (order["client_id"],))
    item = runtime.db.fetchone("SELECT * FROM scope_items WHERE id=?", (asks[0]["scope_item_id"],)) if asks[0]["scope_item_id"] else None
    pending = runtime.db.fetchone("SELECT * FROM pending_alerts WHERE change_order_id=?", (order["id"],))
    low = bool(pending["low_confidence"])
    first = asks[0]
    subject = f"⚠️ {client['name']}: {order['title']} ({first['revision_number']} of {int(first['revision_allowed'] or 0)} rounds)" if first["verdict"] == "revision" else f"⚠️ {client['name']}: out of scope, {order['title']}"
    template = "lowconf_alert" if low else "alert"
    if digest_orders:
        subject = f"⚠️ {client['name']}: {len(digest_orders)} scope alerts"
        template = "alert_digest"
    context = {"order": order, "orders": digest_orders or [order], "client": client, "asks": asks, "message": message, "item": item, "urls": _action_urls(runtime, order["id"], low), "amount": money(order["amount_cents"], order["currency"]), "dashboard_url": dashboard_link(runtime, f"/change-orders/{order['id']}"), "low_confidence": low}
    result = await email_am(runtime, subject, template, client["id"], **context)
    _, thread_id = _message_fields(result)
    if thread_id:
        runtime.db.set_setting(f"alert_thread:{thread_id}", str(order["id"]))
    runtime.db.execute("UPDATE pending_alerts SET sent_at=? WHERE change_order_id=?", (utcnow(), order["id"]))
    for ask in asks:
        runtime.db.execute("UPDATE asks SET status='alerted' WHERE id=?", (ask["id"],))


async def dispatch_due_alerts(runtime: Runtime, force: bool = False) -> None:
    pending = runtime.db.fetchall("SELECT * FROM pending_alerts WHERE sent_at IS NULL" + ("" if force else " AND due_at<=?") + " ORDER BY due_at", () if force else (utcnow(),))
    for client_id in {row["client_id"] for row in pending}:
        orders = [runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (row["change_order_id"],)) for row in pending if row["client_id"] == client_id]
        orders = [order for order in orders if order and order["status"] == "draft"]
        if len(orders) >= 3:
            await _send_alert(runtime, orders[0], orders)
            for order in orders[1:]:
                runtime.db.execute("UPDATE pending_alerts SET sent_at=? WHERE change_order_id=?", (utcnow(), order["id"]))
                runtime.db.execute("UPDATE asks SET status='alerted' WHERE id IN (SELECT value FROM json_each(?))", (order["ask_ids"],))
        else:
            for order in orders:
                await _send_alert(runtime, order)


def _checkpoint(number: str) -> None:
    try:
        subprocess.run(["sprite-env", "checkpoint", "create", "--comment", f"before {number}"], capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return


async def send_change_order(runtime: Runtime, order_id: int, actor: str) -> dict:
    if actor != "am":
        raise PermissionError("Only an AM action can send a change order")
    order = runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,))
    if not order or order["status"] != "draft":
        raise ValueError("Only a draft change order can be sent")
    with runtime.db.transaction() as connection:
        current = connection.execute("SELECT status FROM change_orders WHERE id=?", (order_id,)).fetchone()
        if current["status"] != "draft":
            raise ValueError("Change order was already handled")
        connection.execute("UPDATE change_orders SET status='sending' WHERE id=?", (order_id,))
    try:
        await asyncio.to_thread(_checkpoint, order["number"])
        client = runtime.db.fetchone("SELECT * FROM clients WHERE id=?", (order["client_id"],))
        ask_ids = json.loads(order["ask_ids"])
        ask = runtime.db.fetchone("SELECT * FROM asks WHERE id=?", (ask_ids[0],))
        source = runtime.db.fetchone("SELECT * FROM messages WHERE id=?", (ask["message_id"],))
        text, html = render_email("change_order_client", order=order, client=client, amount=money(order["amount_cents"], order["currency"]), agency_name=runtime.db.get_setting("agency_name") or runtime.settings.agency_name)
        cc = [am_email(runtime)]
        if source and source["source_kind"] == "email":
            result = await runtime.agentmail.reply(source["agentmail_message_id"], text, html, [order["to_email"]], cc=cc, change_order_id=order_id)
        else:
            result = await runtime.agentmail.send([order["to_email"]], f"{order['number']}: {order['title']}", text, html, cc=cc, change_order_id=order_id)
        message_id, result_thread = _message_fields(result)
        with runtime.db.transaction() as connection:
            connection.execute("UPDATE change_orders SET status='sent',agentmail_message_id=?,thread_id=?,sent_at=? WHERE id=?", (message_id, source["thread_id"] if source else result_thread, utcnow(), order_id))
            connection.execute("UPDATE asks SET status='change_order_sent' WHERE id IN (SELECT value FROM json_each(?))", (order["ask_ids"],))
        record_outbound(runtime, result, order["client_id"], [order["to_email"]], cc, f"{order['number']}: {order['title']}", text, source["thread_id"] if source else result_thread)
        runtime.db.execute("INSERT INTO audit_log(at,actor,action,detail) VALUES(?,?,?,?)", (utcnow(), "am", "change_order_sent", json.dumps({"change_order_id": order_id, "to": order["to_email"]})))
        return result
    except Exception:
        runtime.db.execute("UPDATE change_orders SET status='draft' WHERE id=? AND status='sending'", (order_id,))
        raise


async def waive_order(runtime: Runtime, order_id: int, actor: str = "am") -> None:
    if actor != "am":
        raise PermissionError("AM action required")
    order = runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,))
    if order:
        runtime.db.execute("UPDATE change_orders SET status='waived',decided_at=? WHERE id=?", (utcnow(), order_id))
        runtime.db.execute("UPDATE asks SET status='waived' WHERE id IN (SELECT value FROM json_each(?))", (order["ask_ids"],))
        runtime.db.execute("UPDATE pending_alerts SET sent_at=coalesce(sent_at,?) WHERE change_order_id=?", (utcnow(), order_id))


async def dismiss_order(runtime: Runtime, order_id: int, actor: str = "am") -> None:
    if actor != "am":
        raise PermissionError("AM action required")
    order = runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,))
    if order:
        runtime.db.execute("UPDATE change_orders SET status='declined',decided_at=? WHERE id=? AND status='draft'", (utcnow(), order_id))
        runtime.db.execute("UPDATE asks SET status='dismissed' WHERE id IN (SELECT value FROM json_each(?))", (order["ask_ids"],))
        runtime.db.execute("UPDATE pending_alerts SET sent_at=coalesce(sent_at,?) WHERE change_order_id=?", (utcnow(), order_id))
