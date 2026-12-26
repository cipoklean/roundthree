from __future__ import annotations

import re

from ..runtime import Runtime
from ..security import create_action_token
from .actions import dashboard_link, dismiss_order, email_am, send_change_order, waive_order


def am_authenticated(message: dict) -> bool:
    auth = message.get("authentication") or message.get("auth") or {}

    def passed(name: str) -> bool:
        value = auth.get(name) if isinstance(auth, dict) else None
        if isinstance(value, dict):
            value = value.get("result") or value.get("status")
        return value is True or (isinstance(value, str) and value.lower() == "pass")

    return passed("spf") and passed("dkim")


def _order_for_alert(runtime: Runtime, thread_id: str | None):
    order_id = runtime.db.get_setting(f"alert_thread:{thread_id}") if thread_id else None
    return runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,)) if order_id else None


async def execute_command(runtime: Runtime, message_id: int, command: str) -> str:
    message = runtime.db.fetchone("SELECT * FROM messages WHERE id=?", (message_id,))
    normalized = re.sub(r"\s+", " ", command.strip()).upper()
    order = _order_for_alert(runtime, message["thread_id"])
    if normalized == "SEND":
        if not order:
            return "No draft change order is linked to this thread."
        await send_change_order(runtime, order["id"], "am")
        return f"Sent {order['number']}."
    if normalized in {"FREE", "WAIVE"}:
        if order:
            await waive_order(runtime, order["id"])
        return "Waived. The value will appear in your report."
    if normalized in {"IGNORE", "NOT AN ASK"}:
        if order:
            await dismiss_order(runtime, order["id"])
        return "Dismissed."
    if normalized == "REPORT":
        from ..report import send_report
        await send_report(runtime)
        return "Report sent."
    question = command.strip()[4:].strip() if normalized.startswith("ASK:") else command.strip()
    if normalized.startswith("ASK:") or "?" in question:
        from ..qa import answer_question
        answer, citations = await answer_question(runtime, question, message["client_id"])
        await email_am(runtime, "RoundThree answer", "answer_am", message["client_id"], answer=answer, citations=citations)
        return answer
    return "No recognized command. Reply SEND, FREE, IGNORE, REPORT, or ASK: your question."


async def handle_am_message(runtime: Runtime, message_id: int, raw_message: dict) -> None:
    message = runtime.db.fetchone("SELECT * FROM messages WHERE id=?", (message_id,))
    command = message["body_text"].strip()
    if not command:
        return
    if not am_authenticated(raw_message):
        token = create_action_token(runtime.db, "am_command", message_id, hours=24)
        runtime.db.set_setting(f"am_command:{message_id}", command)
        await email_am(runtime, "Confirm your RoundThree command", "command_confirm", message["client_id"], command=command[:200], confirm_url=dashboard_link(runtime, f"/a/{token}"))
        return
    result = await execute_command(runtime, message_id, command)
    await email_am(runtime, "RoundThree command complete", "command_result_am", message["client_id"], result=result)
