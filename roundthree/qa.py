from __future__ import annotations

import re

from .clients.llm import AnswerResult
from .pipeline.actions import dashboard_link
from .runtime import Runtime

STOP_WORDS = {"the", "and", "who", "what", "when", "where", "was", "did", "for", "with", "that", "this", "our", "you", "are", "any"}


def _terms(question: str) -> list[str]:
    return [term for term in re.findall(r"[\w'-]+", question.lower()) if len(term) > 2 and term not in STOP_WORDS]


def _search(runtime: Runtime, question: str, client_id: int | None) -> list[dict]:
    terms = _terms(question)
    if not terms:
        return []
    match = " OR ".join(f'"{term.replace(chr(34), chr(34) * 2)}"' for term in terms)
    hits = []
    specs = [
        ("message", "messages_fts", "messages", "source.body_text"),
        ("ask", "asks_fts", "asks", "source.summary || ' ' || source.quote"),
        ("receipt", "receipts_fts", "receipts", "source.quote"),
    ]
    for kind, fts, table, text in specs:
        params = [match]
        client_filter = ""
        if client_id:
            client_filter = "AND source.client_id=?"
            params.append(client_id)
        rows = runtime.db.fetchall(
            f"SELECT source.*,{text} AS search_text,bm25({fts}) AS rank FROM {fts} JOIN {table} source ON source.id={fts}.rowid WHERE {fts} MATCH ? {client_filter} ORDER BY rank LIMIT 12",
            tuple(params),
        )
        hits.extend({"type": kind, "id": row["id"], "text": row["search_text"], "rank": row["rank"], "client_id": row["client_id"]} for row in rows)
    hits.sort(key=lambda item: item["rank"])
    return hits[:12]


def _citation(runtime: Runtime, hit: dict) -> dict | None:
    if hit["type"] == "receipt":
        row = runtime.db.fetchone("SELECT * FROM receipts WHERE id=?", (hit["id"],))
        if not row:
            return None
        return {"type": "receipt", "id": row["id"], "label": f"{row['approver_name'] or row['approver_email']} <{row['approver_email']}>, {row['approved_at']}, '{row['subject'] or ''}'", "url": dashboard_link(runtime, f"/receipts/{row['id']}")}
    if hit["type"] == "message":
        row = runtime.db.fetchone("SELECT m.*,c.slug FROM messages m LEFT JOIN clients c ON c.id=m.client_id WHERE m.id=?", (hit["id"],))
        if not row:
            return None
        path = f"/clients/{row['slug']}#message-{row['id']}" if row["slug"] else "/receipts"
        return {"type": "message", "id": row["id"], "label": f"{row['from_name'] or row['from_email']} <{row['from_email']}>, {row['sent_at']}, '{row['subject'] or ''}'", "url": dashboard_link(runtime, path)}
    row = runtime.db.fetchone("SELECT a.*,c.slug,m.from_name,m.from_email,m.sent_at,m.subject FROM asks a JOIN clients c ON c.id=a.client_id JOIN messages m ON m.id=a.message_id WHERE a.id=?", (hit["id"],))
    if not row:
        return None
    return {"type": "ask", "id": row["id"], "label": f"{row['from_name'] or row['from_email']} <{row['from_email']}>, {row['sent_at']}, '{row['subject'] or ''}' — {row['summary']}", "url": dashboard_link(runtime, f"/clients/{row['slug']}#ask-{row['id']}")}


async def answer_question(runtime: Runtime, question: str, client_id: int | None = None) -> tuple[str, list[dict]]:
    context = _search(runtime, question, client_id)
    ledger_client = client_id
    if not ledger_client:
        first = runtime.db.fetchone("SELECT id FROM clients WHERE status='active' ORDER BY id LIMIT 1")
        ledger_client = first["id"] if first else None
    ledger = [dict(row) for row in runtime.db.fetchall("SELECT * FROM scope_items WHERE client_id=? AND confirmed=1", (ledger_client,))] if ledger_client else []
    try:
        result = await runtime.llm.structured("answer", {"question": question, "context": context, "ledger": ledger}, AnswerResult)
    except Exception:
        result = AnswerResult(answer="I couldn't find a record of that." if not context else "I found related records, but the answer needs review.", citations=[])
    valid = {(hit["type"], hit["id"]): hit for hit in context}
    citations = []
    for reference in result.citations:
        hit = valid.get((reference.get("type"), reference.get("id")))
        if hit:
            citation = _citation(runtime, hit)
            if citation:
                citations.append(citation)
    if not context:
        return "I couldn't find a record of that.", []
    return result.answer, citations
