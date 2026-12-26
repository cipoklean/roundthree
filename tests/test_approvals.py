import asyncio
import hashlib
import json

from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.db import utcnow
from roundthree.pipeline.approvals import detect_approval
from roundthree.security import make_session


def seed_sent_order(runtime, number="CO-CLI-001"):
    db = runtime.db
    client_id = db.execute(
        "INSERT INTO clients(name,slug,domains,contacts,status,created_at) VALUES('Client',?,'[]',?,'active',?)",
        (number.lower(), json.dumps([{"name": "Jane", "email": "jane@client.test", "can_approve": True}]), utcnow()),
    )
    source_id = db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,to_emails,sent_at,body_text,raw_body,source_kind,role) VALUES('source-' || ?,'co-thread',?,'inbound','jane@client.test','[]',?,'Add work','Add work','email','client')",
        (number, client_id, utcnow()),
    )
    ask_id = db.execute(
        "INSERT INTO asks(client_id,message_id,quote,summary,verdict,billable,estimated_cents,reasoning,confidence,status,created_at) VALUES(?,?, 'Add work','Add work','out_of_scope',1,25000,'Extra',0.95,'change_order_sent',?)",
        (client_id, source_id, utcnow()),
    )
    order_id = db.execute(
        "INSERT INTO change_orders(client_id,ask_ids,number,title,body_text,amount_cents,currency,status,to_email,thread_id,created_at,sent_at) VALUES(?,?,?,'Extra work','Approved work',25000,'USD','sent','jane@client.test','co-thread',?,?)",
        (client_id, json.dumps([ask_id]), number, utcnow(), utcnow()),
    )
    return client_id, ask_id, order_id


def add_reply(runtime, client_id, body, sender="jane@client.test", external_id="reply"):
    return runtime.db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,from_name,to_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES(?,'co-thread',?,'inbound',?,'Jane','[]','Re: CO','2026-12-29T10:42:00+00:00',?,?, 'email','client')",
        (external_id, client_id, sender, body, body),
    )


def test_approval_creates_stable_receipt_and_notice(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        client_id, ask_id, order_id = seed_sent_order(runtime)
        message_id = add_reply(runtime, client_id, "Approved, go ahead!")
        assert asyncio.run(detect_approval(runtime, message_id)) == "approve"
        assert asyncio.run(detect_approval(runtime, message_id)) == "approve"
        receipt = runtime.db.fetchone("SELECT * FROM receipts")
        client.cookies.set("rt_session", make_session(settings.app_secret))
        page = client.get(f"/receipts/{receipt['id']}")

    assert runtime.db.fetchone("SELECT COUNT(*) AS count FROM receipts")["count"] == 1
    assert receipt["kind"] == "change_order_approved"
    assert receipt["quote"] == "Approved, go ahead!"
    assert receipt["content_sha256"] == hashlib.sha256(b"Approved, go ahead!").hexdigest()
    assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order_id,))["status"] == "approved"
    assert runtime.db.fetchone("SELECT status FROM asks WHERE id=?", (ask_id,))["status"] == "approved"
    assert "Receipt saved" in runtime.agentmail.outbox[-1]["subject"]
    assert page.status_code == 200
    assert "Approved, go ahead!" in page.text


def test_decline_and_question_paths(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        client_id, _, order_id = seed_sent_order(runtime)
        decline_id = add_reply(runtime, client_id, "Declined, no thanks.", external_id="decline")
        assert asyncio.run(detect_approval(runtime, decline_id)) == "decline"
        receipt = runtime.db.fetchone("SELECT * FROM receipts")
        assert receipt["kind"] == "change_order_declined"
        assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order_id,))["status"] == "declined"

        second_client, _, second_order = seed_sent_order(runtime, "CO-CLI-002")
        runtime.db.execute("UPDATE change_orders SET thread_id='co-thread' WHERE id=?", (second_order,))
        question_id = add_reply(runtime, second_client, "Can we discuss this first?", external_id="question")
        before = len(runtime.agentmail.outbox)
        assert asyncio.run(detect_approval(runtime, question_id)) == "question"

    assert runtime.db.fetchone("SELECT COUNT(*) AS count FROM receipts")["count"] == 1
    assert len(runtime.agentmail.outbox) == before + 1
    assert runtime.agentmail.outbox[-1]["to"] == [settings.am_email]
    assert "Question about" in runtime.agentmail.outbox[-1]["subject"]


def test_unauthorized_approver_is_flagged(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        client_id, _, _ = seed_sent_order(runtime)
        message_id = add_reply(runtime, client_id, "Approved, go ahead!", sender="other@client.test")
        asyncio.run(detect_approval(runtime, message_id))
        receipt = runtime.db.fetchone("SELECT * FROM receipts")

    assert json.loads(receipt["detail"])["approver_not_authorized"] is True
    assert "Unauthorized approver" in runtime.agentmail.outbox[-1]["subject"]


def test_work_approval_outside_change_order_thread(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        client_id = runtime.db.execute("INSERT INTO clients(name,slug,domains,contacts,status,created_at) VALUES('Client','client','[]','[]','active',?)", (utcnow(),))
        message_id = runtime.db.execute(
            "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,from_name,to_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES('work','other-thread',?,'inbound','jane@client.test','Jane','[]','Logo',?,'Love the blue one, approved!','Love the blue one, approved!','email','client')",
            (client_id, utcnow()),
        )
        assert asyncio.run(detect_approval(runtime, message_id)) == "work_approved"
        receipt = runtime.db.fetchone("SELECT * FROM receipts")

    assert receipt["kind"] == "work_approved"
    assert receipt["quote"] == "Love the blue one, approved!"


def test_draft_change_order_approval_alerts_am_without_receipt(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        client_id, ask_id, order_id = seed_sent_order(runtime)
        runtime.db.execute("UPDATE change_orders SET status='draft',sent_at=NULL WHERE id=?", (order_id,))
        runtime.db.execute("UPDATE asks SET status='alerted' WHERE id=?", (ask_id,))
        message_id = add_reply(runtime, client_id, "Approved, go ahead!", external_id="draft-approval")

        result = asyncio.run(detect_approval(runtime, message_id))

        assert result == "unsent_change_order"
        assert runtime.db.fetchone("SELECT COUNT(*) AS count FROM receipts")["count"] == 0
        assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order_id,))["status"] == "draft"
        assert runtime.db.fetchone("SELECT status FROM asks WHERE id=?", (ask_id,))["status"] == "alerted"

    assert len(runtime.agentmail.outbox) == 1
    assert runtime.agentmail.outbox[0]["to"] == [settings.am_email]
    assert "no approval receipt created" in runtime.agentmail.outbox[0]["subject"]
    assert "has not been sent" in runtime.agentmail.outbox[0]["text"]
