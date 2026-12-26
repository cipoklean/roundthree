import hashlib
import json

from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.db import utcnow
from roundthree.security import make_session


def test_invoice_export_contains_approved_order_and_receipt(settings):
    with TestClient(create_app(settings)) as client:
        db = client.app.state.db
        client_id = db.execute("INSERT INTO clients(name,slug,domains,status,created_at) VALUES('Client','client','[]','active',?)", (utcnow(),))
        message_id = db.execute("INSERT INTO messages(agentmail_message_id,client_id,direction,from_email,to_emails,sent_at,body_text,source_kind,role) VALUES('m',?,'inbound','jane@client.test','[]',?,'Approved','email','client')", (client_id, utcnow()))
        ask_id = db.execute("INSERT INTO asks(client_id,message_id,quote,summary,verdict,billable,reasoning,confidence,created_at) VALUES(?,?,'Add','Add','out_of_scope',1,'Extra',0.9,?)", (client_id, message_id, utcnow()))
        order_id = db.execute("INSERT INTO change_orders(client_id,ask_ids,number,title,body_text,amount_cents,currency,status,to_email,created_at,decided_at) VALUES(?,?,'CO-CLI-001','Extra page','Approved',40000,'USD','approved','jane@client.test',?,?)", (client_id, json.dumps([ask_id]), utcnow(), utcnow()))
        digest = hashlib.sha256(b"Approved").hexdigest()
        db.execute("INSERT INTO receipts(client_id,change_order_id,kind,approver_email,approved_at,quote,message_id,content_sha256) VALUES(?,?,'change_order_approved','jane@client.test','2026-12-30T10:00:00+00:00','Approved',?,?)", (client_id, order_id, message_id, digest))
        client.cookies.set("rt_session", make_session(settings.app_secret))
        response = client.get("/clients/client/invoice.csv")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "CO-CLI-001" in response.text
    assert "400.00" in response.text
    assert digest in response.text
    assert "/receipts/" in response.text
