import asyncio
import hashlib

from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.db import utcnow
from roundthree.qa import answer_question
from roundthree.security import csrf_token, make_session


def seed_receipt(runtime):
    db = runtime.db
    client_id = db.execute("INSERT INTO clients(name,slug,domains,status,created_at) VALUES('Northpole Bakery','northpole-bakery','[]','active',?)", (utcnow(),))
    message_id = db.execute(
        "INSERT INTO messages(agentmail_message_id,client_id,direction,from_email,from_name,to_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES('blue',?,'inbound','jane@northpolebakery.com','Jane Frost','[]','Blue logo','2026-12-28T10:42:00+00:00','Love the blue one, approved!','Love the blue one, approved!','email','client')",
        (client_id,),
    )
    receipt_id = db.execute(
        "INSERT INTO receipts(client_id,kind,approver_name,approver_email,approved_at,quote,message_id,subject,content_sha256) VALUES(?,'work_approved','Jane Frost','jane@northpolebakery.com','2026-12-28T10:42:00+00:00','Love the blue one, approved!',?,'Blue logo',?)",
        (client_id, message_id, hashlib.sha256(b"Love the blue one, approved!").hexdigest()),
    )
    return client_id, receipt_id


def test_blue_logo_question_returns_receipt_citation(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        _, receipt_id = seed_receipt(runtime)
        answer, citations = asyncio.run(answer_question(runtime, "Who approved the blue logo?"))
        unknown, unknown_citations = asyncio.run(answer_question(runtime, "What is the capital of France?"))

    assert "Jane approved" in answer
    assert citations[0]["type"] == "receipt"
    assert citations[0]["id"] == receipt_id
    assert f"/receipts/{receipt_id}" in citations[0]["url"]
    assert unknown == "I couldn't find a record of that."
    assert unknown_citations == []


def test_ask_page_renders_answer_and_sources(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        seed_receipt(runtime)
        session = make_session(settings.app_secret)
        client.cookies.set("rt_session", session)
        response = client.post("/ask", data={"question": "Who approved the blue logo?", "csrf": csrf_token(session, settings.app_secret)})

    assert response.status_code == 200
    assert "Jane approved" in response.text
    assert "Sources" in response.text
