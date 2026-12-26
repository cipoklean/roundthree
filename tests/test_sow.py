import asyncio
import io
import json
from pathlib import Path
from urllib.parse import urlencode

from docx import Document
from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.clients.llm import FakeLLM, ScopeItemOutput, SOWResult
from roundthree.db import Database, utcnow
from roundthree.security import PROMPT_INJECTION_POLICY, csrf_token, make_session
from roundthree.sow import confirm_ledger, extract_document_text, extract_ledger

FIXTURE = Path(__file__).parent / "fixtures" / "northpole_sow.md"


def make_client(db: Database) -> int:
    return db.execute(
        "INSERT INTO clients(name,slug,domains,created_at) VALUES('Northpole Bakery','northpole-bakery','[]',?)",
        (utcnow(),),
    )


def test_document_extraction_supports_text_and_docx():
    assert extract_document_text("sow.md", b"# Scope") == "# Scope"
    document = Document()
    document.add_paragraph("Two revision rounds")
    buffer = io.BytesIO()
    document.save(buffer)
    assert extract_document_text("sow.docx", buffer.getvalue()) == "Two revision rounds"


def test_fake_sow_extraction_builds_unconfirmed_ledger(settings):
    settings.prepare()
    db = Database(settings.database_path)
    client_id = make_client(db)
    llm = FakeLLM(settings)

    result, warnings = asyncio.run(extract_ledger(settings, db, llm, client_id, FIXTURE.read_text()))

    assert warnings == []
    assert result.client_name_guess == "Northpole Bakery"
    items = db.fetchall("SELECT * FROM scope_items WHERE client_id=?", (client_id,))
    assert len(items) == 4
    assert all(not item["confirmed"] for item in items)
    assert all(item["sow_quote"] in FIXTURE.read_text() for item in items)
    assert db.fetchone("SELECT status FROM clients WHERE id=?", (client_id,))["status"] == "draft"
    confirm_ledger(db, client_id)
    assert db.fetchone("SELECT status FROM clients WHERE id=?", (client_id,))["status"] == "active"


def test_inexact_llm_quote_is_removed(settings):
    settings.prepare()
    db = Database(settings.database_path)
    client_id = make_client(db)
    llm = FakeLLM(settings, {"sow_extract": {"items": [{"key": "logo", "title": "Logo", "kind": "deliverable", "sow_quote": "invented quote"}]}})

    _, warnings = asyncio.run(extract_ledger(settings, db, llm, client_id, "Actual SOW wording"))

    assert db.fetchone("SELECT sow_quote FROM scope_items WHERE client_id=?", (client_id,))["sow_quote"] == ""
    assert any("inexact" in warning for warning in warnings)


def test_sow_prompt_contains_injection_policy():
    prompt = Path("roundthree/prompts/sow_extract.md").read_text()
    assert PROMPT_INJECTION_POLICY in prompt


def test_new_client_review_edit_add_delete_and_confirm(settings):
    with TestClient(create_app(settings)) as client:
        session = make_session(settings.app_secret)
        client.cookies.set("rt_session", session)
        csrf = csrf_token(session, settings.app_secret)
        response = client.post(
            "/new-client",
            data={"name": "Northpole Bakery", "domains": "northpolebakery.com", "contact_name": "Jane Frost", "contact_email": "jane@northpolebakery.com", "can_approve": "0", "csrf": csrf},
            files={"sow": ("northpole_sow.md", FIXTURE.read_bytes(), "text/markdown")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        db = client.app.state.db
        stored = db.fetchone("SELECT * FROM clients WHERE slug='northpole-bakery'")
        review = client.get(response.headers["location"])
        assert review.status_code == 200
        assert "Logo revision rounds" in review.text
        items = db.fetchall("SELECT * FROM scope_items WHERE client_id=? ORDER BY id", (stored["id"],))
        data = [("csrf", csrf)]
        for index, item in enumerate(items):
            if index == 0:
                data.append(("delete", str(item["id"])))
            data.extend([
                ("item_id", str(item["id"])), ("key", item["key"]), ("title", item["title"]),
                ("description", item["description"]), ("kind", item["kind"]),
                ("included_qty", str(item["included_qty"] or "")), ("unit", item["unit"] or ""),
                ("rate", str(item["overage_rate_cents"] / 100) if item["overage_rate_cents"] is not None else ""),
                ("sow_quote", item["sow_quote"]),
            ])
        data.extend([("item_id", ""), ("key", "weekly-call"), ("title", "Weekly call"), ("description", ""), ("kind", "meetings"), ("included_qty", "1"), ("unit", "call"), ("rate", "95"), ("sow_quote", "")])
        data.extend([("exclusion_text", "Printing"), ("exclusion_quote", "Exclusions: printing, photography, and copywriting."), ("confirm", "1")])
        saved = client.post("/clients/northpole-bakery/ledger/edit", content=urlencode(data), headers={"content-type": "application/x-www-form-urlencoded"}, follow_redirects=False)

    assert saved.status_code == 303
    assert db.fetchone("SELECT status FROM clients WHERE id=?", (stored["id"],))["status"] == "active"
    remaining = db.fetchall("SELECT * FROM scope_items WHERE client_id=?", (stored["id"],))
    assert len(remaining) == len(items)
    assert all(item["confirmed"] for item in remaining)
    assert any(item["key"] == "weekly-call" for item in remaining)
    assert not any(item["id"] == items[0]["id"] for item in remaining)
