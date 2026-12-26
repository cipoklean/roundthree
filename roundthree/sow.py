from __future__ import annotations

import hashlib
import io
import re

from docx import Document
from pypdf import PdfReader

from .clients.llm import SOWResult
from .db import Database, utcnow


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "client"


def extract_document_text(filename: str, content: bytes) -> str:
    suffix = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    if suffix in {"txt", "md"}:
        return content.decode("utf-8-sig")
    if suffix == "pdf":
        return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages)
    if suffix == "docx":
        return "\n".join(paragraph.text for paragraph in Document(io.BytesIO(content)).paragraphs)
    raise ValueError("SOW must be a .pdf, .txt, .md, or .docx file")


def store_sow(settings, db: Database, client_id: int, filename: str, content: bytes, text: str) -> int:
    digest = hashlib.sha256(content).hexdigest()
    path = settings.data_dir / "uploads" / f"{client_id}-{digest[:16]}-{slugify(filename)}"
    path.write_bytes(content)
    return db.execute(
        "INSERT INTO sow_documents(client_id,filename,sha256,text,uploaded_at) VALUES(?,?,?,?,?)",
        (client_id, filename, digest, text, utcnow()),
    )


async def extract_ledger(settings, db: Database, llm, client_id: int, sow_text: str) -> tuple[SOWResult, list[str]]:
    rates = [dict(row) for row in db.fetchall("SELECT * FROM rate_card WHERE client_id IS NULL")]
    wrapped = f'<sow_document id="client-{client_id}">{sow_text}</sow_document>'
    try:
        result = await llm.structured(
            "sow_extract",
            {"sow_text": wrapped, "agency_default_rate_card": rates, "currency": settings.currency},
            SOWResult,
        )
    except Exception:
        result = SOWResult(warnings=["The SOW could not be parsed. Add the ledger rows manually."])
    warnings = list(result.warnings)
    for item in result.items:
        if item.sow_quote and item.sow_quote not in sow_text:
            warnings.append(f"Removed an inexact SOW quote for {item.title}.")
            item.sow_quote = ""
    for exclusion in result.exclusions:
        if exclusion.get("sow_quote") and exclusion["sow_quote"] not in sow_text:
            exclusion["sow_quote"] = ""
            warnings.append("Removed an inexact exclusion quote.")
    with db.transaction() as connection:
        connection.execute("DELETE FROM scope_items WHERE client_id=? AND confirmed=0", (client_id,))
        connection.execute("DELETE FROM exclusions WHERE client_id=?", (client_id,))
        connection.execute("DELETE FROM rate_card WHERE client_id=?", (client_id,))
        for item in result.items:
            connection.execute(
                "INSERT OR REPLACE INTO scope_items(client_id,key,title,description,kind,included_qty,unit,overage_rate_cents,sow_quote,confirmed) VALUES(?,?,?,?,?,?,?,?,?,0)",
                (client_id, item.key, item.title, item.description, item.kind, item.included_qty, item.unit, item.overage_rate_cents, item.sow_quote),
            )
        for exclusion in result.exclusions:
            connection.execute("INSERT INTO exclusions(client_id,text,sow_quote) VALUES(?,?,?)", (client_id, exclusion.get("text", ""), exclusion.get("sow_quote", "")))
        for rate in result.rates:
            connection.execute("INSERT INTO rate_card(client_id,label,unit,rate_cents) VALUES(?,?,?,?)", (client_id, rate["label"], rate["unit"], rate["rate_cents"]))
    return result, warnings


def confirm_ledger(db: Database, client_id: int) -> None:
    with db.transaction() as connection:
        connection.execute("UPDATE scope_items SET confirmed=1 WHERE client_id=?", (client_id,))
        connection.execute("UPDATE clients SET status='active' WHERE id=?", (client_id,))
