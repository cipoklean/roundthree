import asyncio
import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from roundthree.app import create_app
from roundthree.clients.agentmail import FakeAgentMail
from roundthree.config import Settings
from roundthree.db import Database, utcnow
from roundthree.gateway import Gateway
from roundthree.report import build_report, render_report, send_report
from roundthree.runtime import Runtime


def make_runtime(settings: Settings) -> Runtime:
    db = Database(settings.database_path)
    client_id = db.execute(
        "INSERT INTO clients(name,slug,domains,contacts,currency,status,created_at) VALUES('Northpole','northpole','[]','[]','USD','active',?)",
        (utcnow(),),
    )
    db.execute("INSERT INTO scope_items(client_id,key,title,kind,included_qty,used_qty,unit,confirmed) VALUES(?,'pages','Pages','pages',3,4,'pages',1)", (client_id,))
    message_id = db.execute("INSERT INTO messages(agentmail_message_id,client_id,direction,from_email,to_emails,cc_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES('weekly-1',?,'inbound','jane@client.test','[]','[]','Ask',?,'Add a page','Add a page','email','client')", (client_id, utcnow()))
    ask_id = db.execute("INSERT INTO asks(message_id,client_id,summary,verdict,billable,estimated_cents,reasoning,quote,confidence,status,created_at) VALUES(?,?,'Add a page','out_of_scope',1,25000,'New','Add a page',0.99,'alerted',?)", (message_id, client_id, utcnow()))
    order_id = db.execute("INSERT INTO change_orders(client_id,number,to_email,title,body_text,amount_cents,currency,ask_ids,status,created_at,decided_at) VALUES(?,'NP-001','jane@client.test','New page','Approved',25000,'USD',?,'approved',?,?)", (client_id, json.dumps([ask_id]), utcnow(), utcnow()))
    db.execute("INSERT INTO change_orders(client_id,number,to_email,title,body_text,amount_cents,currency,ask_ids,status,created_at,decided_at) VALUES(?,'NP-002','jane@client.test','Goodwill','Waived',9500,'USD','[]','waived',?,?)", (client_id, utcnow(), utcnow()))
    return Runtime(settings, db, Gateway(settings), FakeAgentMail(settings, db), None, None, None)


def test_weekly_totals_ledger_bars_and_email(settings):
    runtime = make_runtime(settings)
    report = build_report(runtime)
    text = render_report(runtime, report)
    sent = asyncio.run(send_report(runtime))

    assert report["total_caught"] == 25000
    assert report["total_at_risk"] == 25000
    assert report["total_waived"] == 9500
    assert report["caught_clients"] == 1
    assert "4 of 3" in text and "1 over" in text
    assert "NP-001 · approved · $250" in text
    assert sent["to"] == [settings.am_email]
    assert "$250 this week across 1 clients" in sent["subject"]


def test_report_cli_prints_real_report(settings):
    runtime = make_runtime(settings)
    environment = {**os.environ, "RT_MODE": "local", "RT_AM_EMAIL": settings.am_email, "RT_DATA_DIR": str(settings.data_dir)}
    result = subprocess.run([str(Path(__import__("sys").executable)), "-m", "roundthree.report", "--print"], cwd=Path(__file__).parents[1], env=environment, capture_output=True, text=True, check=True)
    assert "RoundThree caught $250" in result.stdout
    assert "Northpole" in result.stdout


def test_health_page_and_automation_script(settings):
    with TestClient(create_app(settings)) as client:
        from roundthree.security import make_session
        client.cookies.set("rt_session", make_session(settings.app_secret))
        health = client.get("/setup/health")
    assert health.status_code == 200
    assert "agentmail" in health.text
    assert "weekly-report" in health.text
    script = (Path(__file__).parents[1] / "deploy" / "sprite_setup.sh").read_text()
    assert "--cron '0 9 * * MON'" in script
    assert "--after sleep_if_woken" in script
    assert "service register http --port 8080 --protocol http" in script
