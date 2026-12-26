import sqlite3

import pytest

from roundthree.db import Database, utcnow


EXPECTED_TABLES = {
    "clients", "sow_documents", "scope_items", "exclusions", "rate_card",
    "inbound_events", "messages", "asks", "change_orders", "receipts",
    "action_tokens", "audit_log",
}


def test_migration_is_idempotent_and_complete(settings):
    database = Database(settings.database_path)
    database.migrate()
    rows = database.fetchall("SELECT name FROM sqlite_master WHERE type='table'")

    assert EXPECTED_TABLES <= {row["name"] for row in rows}
    assert database.fetchone("PRAGMA user_version")[0] == 2
    assert database.fetchone("PRAGMA foreign_keys")[0] == 1
    assert database.fetchone("PRAGMA journal_mode")[0].lower() == "wal"


def test_inbound_event_id_is_unique(settings):
    database = Database(settings.database_path)
    values = ("event-1", utcnow(), "{}")
    database.execute("INSERT INTO inbound_events(event_id,received_at,payload) VALUES(?,?,?)", values)

    with pytest.raises(sqlite3.IntegrityError):
        database.execute("INSERT INTO inbound_events(event_id,received_at,payload) VALUES(?,?,?)", values)


def test_foreign_keys_are_enforced(settings):
    database = Database(settings.database_path)

    with pytest.raises(sqlite3.IntegrityError):
        database.execute(
            "INSERT INTO sow_documents(client_id,filename,sha256,text,uploaded_at) VALUES(999,'sow.md','hash','text',?)",
            (utcnow(),),
        )
