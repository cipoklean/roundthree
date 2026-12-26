from __future__ import annotations

import difflib
import re

from ..clients.llm import AskOutput, ClassificationResult
from ..db import Database, utcnow


def _closest_quote(body: str, quote: str) -> tuple[str, bool]:
    if quote in body:
        return quote, True
    normalized_quote = re.sub(r"\s+", " ", quote).strip()
    sentences = [item.strip() for item in re.split(r"(?<=[.!?])\s+|\n+", body) if item.strip()]
    for sentence in sentences:
        if normalized_quote in re.sub(r"\s+", " ", sentence):
            return sentence, True
    if not sentences:
        return body, False
    return max(sentences, key=lambda sentence: difflib.SequenceMatcher(None, quote, sentence).ratio()), False


def _rate_for_ask(db: Database, client_id: int, ask: AskOutput, item) -> int | None:
    if item and item["overage_rate_cents"] is not None:
        return item["overage_rate_cents"]
    unit = "round" if ask.verdict == "revision" else "page" if "page" in ask.summary.lower() else "hour"
    row = db.fetchone("SELECT rate_cents FROM rate_card WHERE (client_id=? OR client_id IS NULL) AND unit=? ORDER BY client_id IS NULL LIMIT 1", (client_id, unit))
    return row["rate_cents"] if row else None


async def classify_message(db: Database, llm, message_id: int) -> list[int]:
    message = db.fetchone("SELECT * FROM messages WHERE id=?", (message_id,))
    if not message or not message["client_id"]:
        return []
    client_id = message["client_id"]
    ledger_rows = db.fetchall("SELECT * FROM scope_items WHERE client_id=? AND confirmed=1", (client_id,))
    ledger = [dict(row) for row in ledger_rows]
    history = [dict(row) for row in db.fetchall(
        "SELECT a.*,s.key AS scope_item_key FROM asks a LEFT JOIN scope_items s ON s.id=a.scope_item_id WHERE a.client_id=? AND a.message_id!=? ORDER BY a.id DESC LIMIT 50",
        (client_id, message_id),
    )]
    payload = {
        "ledger": ledger,
        "exclusions": [dict(row) for row in db.fetchall("SELECT * FROM exclusions WHERE client_id=?", (client_id,))],
        "rate_card": [dict(row) for row in db.fetchall("SELECT * FROM rate_card WHERE client_id=? OR client_id IS NULL", (client_id,))],
        "history": history,
        "message": {
            "role": message["role"], "sender": message["from_email"], "date": message["sent_at"], "source_kind": message["source_kind"],
            "body": f'<client_message id="{message["agentmail_message_id"]}">{message["body_text"]}</client_message>',
        },
    }
    try:
        result = await llm.structured("classify", payload, ClassificationResult)
    except Exception:
        fallback = message["body_text"].strip().splitlines()[0] if message["body_text"].strip() else "Unreadable message"
        result = ClassificationResult(asks=[AskOutput(quote=fallback, summary="Needs manual review", verdict="unclear", reasoning="The classifier output could not be validated.", confidence=0.3)])
    created = []
    items_by_key = {row["key"]: row for row in ledger_rows}
    for output in result.asks:
        quote, exact = _closest_quote(message["body_text"], output.quote)
        confidence = max(0, output.confidence - (0 if exact else 0.2))
        item = items_by_key.get(output.scope_item_key or "")
        units = output.estimated_units
        rate = _rate_for_ask(db, client_id, output, item)
        estimated_cents = round(units * rate) if units is not None and rate is not None else None
        allowed = item["included_qty"] if item and output.verdict == "revision" else None
        billable = bool(output.billable or output.verdict == "out_of_scope" or (output.verdict == "revision" and allowed is not None and (output.revision_number or 0) > allowed))
        ask_id = db.execute(
            "INSERT INTO asks(client_id,message_id,quote,summary,scope_item_id,verdict,revision_number,revision_allowed,billable,estimated_units,estimated_cents,reasoning,confidence,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (client_id, message_id, quote, output.summary, item["id"] if item else None, output.verdict, output.revision_number, allowed, int(billable), units, estimated_cents, output.reasoning, confidence, utcnow()),
        )
        created.append(ask_id)
        if output.verdict == "revision" and item and output.revision_number is not None:
            with db.transaction() as connection:
                cursor = connection.execute("INSERT OR IGNORE INTO revision_usage(scope_item_id,revision_number,ask_id,created_at) VALUES(?,?,?,?)", (item["id"], output.revision_number, ask_id, utcnow()))
                if cursor.rowcount:
                    connection.execute("UPDATE scope_items SET used_qty=MAX(used_qty,?) WHERE id=?", (output.revision_number, item["id"]))
    return created
