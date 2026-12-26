from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path

from roundthree.clients.agentmail import FakeAgentMail
from roundthree.clients.llm import FakeLLM
from roundthree.config import Settings
from roundthree.db import Database
from roundthree.sow import confirm_ledger, extract_ledger, store_sow

ROOT = Path(__file__).resolve().parents[1]


def reset_database(settings: Settings) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(f"{settings.database_path}{suffix}").unlink(missing_ok=True)


async def seed(settings: Settings, client_email: str, reset: bool = False) -> int:
    if settings.mode != "local":
        raise ValueError("Demo seeding is restricted to RT_MODE=local")
    settings.prepare()
    if reset:
        reset_database(settings)
    db = Database(settings.database_path)
    if db.fetchone("SELECT id FROM clients WHERE slug='northpole-bakery'"):
        raise ValueError("Demo data already exists; rerun with --reset")
    for key, value in {"agency_name": "Tinsel Studio", "am_name": "Holly Berry", "am_email": settings.am_email, "timezone": settings.timezone, "currency": "USD"}.items():
        db.set_setting(key, value)
    settings.agency_name = "Tinsel Studio"
    settings.am_name = "Holly Berry"
    agentmail = FakeAgentMail(settings, db)
    await agentmail.ensure_inbox()
    await agentmail.ensure_webhook(f"{settings.public_base_url}/webhooks/agentmail")
    secret_path = settings.data_dir / "webhook_secret"
    secret_path.write_text(agentmail.webhook_secret)
    secret_path.chmod(0o600)

    client_id = db.execute(
        "INSERT INTO clients(name,slug,domains,contacts,currency,status,created_at) VALUES('Northpole Bakery','northpole-bakery',?,?,'USD','draft',datetime('now'))",
        (json.dumps(["northpolebakery.com"]), json.dumps([{"name": "Jane Frost", "email": client_email.lower(), "can_approve": True}])),
    )
    sow_path = ROOT / "tests" / "fixtures" / "northpole_sow.md"
    sow_text = sow_path.read_text()
    store_sow(settings, db, client_id, sow_path.name, sow_path.read_bytes(), sow_text)
    result, warnings = await extract_ledger(settings, db, FakeLLM(settings), client_id, sow_text)
    if warnings or not result.items:
        raise ValueError(f"Demo SOW did not produce a clean ledger: {warnings}")
    confirm_ledger(db, client_id)
    revisions = db.fetchone("SELECT id FROM scope_items WHERE client_id=? AND key='logo-revisions'", (client_id,))
    history = [
        ("demo-round-1", "2026-12-27T14:00:00+00:00", "Can we make the logo a little friendlier?", 1),
        ("demo-round-2", "2026-12-28T15:30:00+00:00", "Could you make the lettering bolder?", 2),
    ]
    for external_id, sent_at, body, number in history:
        message_id = db.execute(
            "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,from_name,to_emails,cc_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES(?,'northpole-logo',?,'inbound',?,'Jane Frost','[]','[]','Logo feedback',?,?,?,'email','client')",
            (external_id, client_id, client_email.lower(), sent_at, body, body),
        )
        ask_id = db.execute(
            "INSERT INTO asks(client_id,message_id,quote,summary,scope_item_id,verdict,revision_number,revision_allowed,billable,reasoning,confidence,status,created_at) VALUES(?,?,?,'Logo feedback',?,'revision',?,2,0,'Within the two included logo revision rounds.',0.98,'logged',?)",
            (client_id, message_id, body, revisions["id"], number, sent_at),
        )
        db.execute("INSERT INTO revision_usage(scope_item_id,revision_number,ask_id,created_at) VALUES(?,?,?,?)", (revisions["id"], number, ask_id, sent_at))
    db.execute("UPDATE scope_items SET used_qty=2 WHERE id=?", (revisions["id"],))
    approval_body = "Love the blue one, approved!"
    approval_message = db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,from_name,to_emails,cc_emails,subject,sent_at,body_text,raw_body,source_kind,role) VALUES('demo-blue-approved','northpole-logo',?,'inbound',?,'Jane Frost','[]','[]','Re: Logo concepts','2026-12-28T16:00:00+00:00',?,?,'email','client')",
        (client_id, client_email.lower(), approval_body, approval_body),
    )
    db.execute(
        "INSERT INTO receipts(client_id,kind,approver_name,approver_email,approved_at,quote,message_id,subject,content_sha256,detail) VALUES(?,'work_approved','Jane Frost',?,'2026-12-28T16:00:00+00:00',?,?,'Re: Logo concepts',?,?)",
        (client_id, client_email.lower(), approval_body, approval_message, hashlib.sha256(approval_body.encode()).hexdigest(), json.dumps({"approver_not_authorized": False})),
    )
    db.execute("INSERT INTO audit_log(at,actor,action,detail) VALUES(datetime('now'),'system','demo_seeded',?)", (json.dumps({"client_id": client_id}),))
    print(f"Seeded Tinsel Studio / Northpole Bakery for {settings.am_email}")
    print(f"Agent address: {agentmail.agent_address}")
    print(f"Database: {settings.database_path}")
    return client_id


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the local RoundThree demo")
    parser.add_argument("--reset", action="store_true", help="Delete only the demo database and its SQLite sidecars first")
    parser.add_argument("--client-email", default="jane@northpolebakery.com")
    args = parser.parse_args()
    settings = Settings.from_env()
    asyncio.run(seed(settings, args.client_email, args.reset))


if __name__ == "__main__":
    main()
