import json

from roundthree.db import Database, utcnow
from roundthree.pipeline.extract import parse_forwarded, strip_signature
from roundthree.pipeline.router import route_message


def add_client(db: Database, slug: str, domain: str, contact: str) -> int:
    return db.execute(
        "INSERT INTO clients(name,slug,domains,contacts,status,created_at) VALUES(?,?,?,?, 'active',?)",
        (slug, slug, json.dumps([domain]), json.dumps([{"name": "Contact", "email": contact, "can_approve": True}]), utcnow()),
    )


def test_contact_match_precedes_domain_and_freemail_requires_contact(settings):
    db = Database(settings.database_path)
    first = add_client(db, "first", "first.test", "jane@gmail.com")
    second = add_client(db, "second", "gmail.com", "other@example.test")

    assert route_message(db, "jane@gmail.com", None, "am@test", "agent@test").client_id == first
    assert route_message(db, "unknown@gmail.com", None, "am@test", "agent@test").unknown
    assert route_message(db, "person@first.test", None, "am@test", "agent@test").client_id == first
    assert second != first


def test_thread_fallback_am_role_and_loop_guard(settings):
    db = Database(settings.database_path)
    client_id = add_client(db, "first", "first.test", "jane@first.test")
    db.execute(
        "INSERT INTO messages(agentmail_message_id,thread_id,client_id,direction,from_email,to_emails,sent_at,body_text,source_kind,role) VALUES('m1','thread-1',?,'inbound','jane@first.test','[]',?,'Hello','email','client')",
        (client_id, utcnow()),
    )

    assert route_message(db, "unknown@gmail.com", "thread-1", "am@test", "agent@test").client_id == client_id
    assert route_message(db, "am@test", None, "am@test", "agent@test").role == "am"
    assert route_message(db, "agent@test", None, "am@test", "agent@test").ignore


def test_gmail_and_outlook_forward_parsing_and_cleanup():
    gmail = "---------- Forwarded message ---------\nFrom: Jane Frost <jane@client.test>\nDate: Tue, 29 Dec 2026 10:42:00 +0000\nSubject: Logo\n\nCould we change it?\nBest,\nJane"
    outlook = "From: Jane Frost <jane@client.test>\nSent: Tue, 29 Dec 2026 10:42:00 +0000\nTo: Holly <holly@agency.test>\nSubject: Site\n\nCan you add a page?"

    first = parse_forwarded(gmail)
    second = parse_forwarded(outlook)
    assert first.from_email == "jane@client.test"
    assert first.subject == "Logo"
    assert strip_signature(first.body) == "Could we change it?"
    assert second.from_email == "jane@client.test"
    assert second.subject == "Site"
    assert second.body == "Can you add a page?"
