import asyncio
import itertools

import pytest
from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.clients.agentmail import OutboundGuardError
from roundthree.db import utcnow
from roundthree.pipeline.actions import create_alert_for_message, dispatch_due_alerts, send_change_order
from roundthree.pipeline.commands import handle_am_message
from roundthree.security import create_action_token, get_action_token

ids = itertools.count(1)


def seed_order(runtime, confidence=0.95):
    db = runtime.db
    client = db.fetchone("SELECT * FROM clients WHERE slug='client'")
    if not client:
        client_id = db.execute(
            "INSERT INTO clients(name,slug,domains,contacts,status,created_at) VALUES('Client','client','[]',?,'active',?)",
            ('[{"name":"Jane","email":"jane@client.test","can_approve":true}]', utcnow()),
        )
        db.execute("INSERT INTO scope_items(client_id,key,title,kind,included_qty,unit,overage_rate_cents,sow_quote,confirmed) VALUES(?,'website','Website','deliverable',5,'pages',40000,'Five pages are included.',1)", (client_id,))
        client = db.fetchone("SELECT * FROM clients WHERE id=?", (client_id,))
    number = next(ids)
    body = f"Can you add page {number}?"
    message_id = db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,to_emails,sent_at,body_text,raw_body,source_kind,role) VALUES(?,?,?,'inbound','jane@client.test','[]',?,?,?,'email','client')",
        (f"client-{number}", f"source-{number}", client["id"], utcnow(), body, body),
    )
    item = db.fetchone("SELECT * FROM scope_items WHERE client_id=?", (client["id"],))
    ask_id = db.execute(
        "INSERT INTO asks(client_id,message_id,quote,summary,scope_item_id,verdict,billable,estimated_units,estimated_cents,reasoning,confidence,created_at) VALUES(?,?,?,?,?,'out_of_scope',1,1,40000,'Extra page',?,?)",
        (client["id"], message_id, body, f"Add page {number}", item["id"], confidence, utcnow()),
    )
    return asyncio.run(create_alert_for_message(runtime, message_id))


def test_alert_draft_and_client_send_require_am_transition(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        order_id = seed_order(runtime)
        assert not runtime.agentmail.outbox
        asyncio.run(dispatch_due_alerts(runtime, force=True))
        assert len(runtime.agentmail.outbox) == 1
        assert runtime.agentmail.outbox[0]["to"] == [settings.am_email]
        with pytest.raises(OutboundGuardError):
            asyncio.run(runtime.agentmail.send(["jane@client.test"], "Unapproved", "No"))
        with pytest.raises(PermissionError):
            asyncio.run(send_change_order(runtime, order_id, "agent"))
        assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order_id,))["status"] == "draft"
        asyncio.run(send_change_order(runtime, order_id, "am"))
        order = runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,))

    assert order["status"] == "sent"
    assert runtime.agentmail.outbox[-1]["to"] == ["jane@client.test"]
    assert runtime.agentmail.outbox[-1]["cc"] == [settings.am_email]
    assert len(runtime.agentmail.outbox) == 2


def test_signed_action_get_does_not_act_and_post_is_single_use(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        order_id = seed_order(runtime)
        token = create_action_token(runtime.db, "send_co", order_id)
        page = client.get(f"/a/{token}")
        assert page.status_code == 200
        assert not runtime.agentmail.outbox
        first = client.post(f"/a/{token}")
        second = client.post(f"/a/{token}")
        expired = create_action_token(runtime.db, "send_co", order_id, hours=-1)

    assert first.status_code == 200
    assert second.status_code == 410
    assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order_id,))["status"] == "sent"
    assert get_action_token(runtime.db, expired) is None
    assert len(runtime.agentmail.outbox) == 1


def test_three_alerts_batch_into_one_digest(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        order_ids = [seed_order(runtime) for _ in range(3)]
        asyncio.run(dispatch_due_alerts(runtime, force=True))
        outbox = runtime.agentmail.outbox

    assert len(outbox) == 1
    assert "3 scope alerts" in outbox[0]["subject"]
    assert all(runtime.db.fetchone("SELECT sent_at FROM pending_alerts WHERE change_order_id=?", (order_id,))["sent_at"] for order_id in order_ids)


def add_am_command(runtime, thread_id: str, text: str = "SEND") -> int:
    return runtime.db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,direction,from_email,to_emails,sent_at,body_text,raw_body,source_kind,role) VALUES(?,?,'inbound',?,'[]',?,?,?,'email','am')",
        (f"am-{next(ids)}", thread_id, runtime.settings.am_email, utcnow(), text, text),
    )


def test_verified_am_send_command_and_unverified_command(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        order_id = seed_order(runtime)
        asyncio.run(dispatch_due_alerts(runtime, force=True))
        thread_id = runtime.agentmail.outbox[-1]["thread_id"]
        message_id = add_am_command(runtime, thread_id)
        asyncio.run(handle_am_message(runtime, message_id, {"authentication": {"spf": "pass", "dkim": "pass"}}))
        assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (order_id,))["status"] == "sent"

        second_id = seed_order(runtime)
        asyncio.run(dispatch_due_alerts(runtime, force=True))
        second_thread = runtime.agentmail.outbox[-1]["thread_id"]
        unverified_id = add_am_command(runtime, second_thread)
        before = len(runtime.agentmail.outbox)
        asyncio.run(handle_am_message(runtime, unverified_id, {}))

    assert runtime.db.fetchone("SELECT status FROM change_orders WHERE id=?", (second_id,))["status"] == "draft"
    assert len(runtime.agentmail.outbox) == before + 1
    assert runtime.agentmail.outbox[-1]["subject"] == "Confirm your RoundThree command"
    assert all(settings.am_email in message["to"] for message in runtime.agentmail.outbox if message.get("reply_to") is None or message.get("to") != ["jane@client.test"])
