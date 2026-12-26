from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


SCHEMA_V1 = r"""
CREATE TABLE clients (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  slug TEXT UNIQUE NOT NULL,
  domains TEXT NOT NULL,
  contacts TEXT NOT NULL DEFAULT '[]',
  currency TEXT NOT NULL DEFAULT 'USD',
  status TEXT NOT NULL DEFAULT 'draft',
  created_at TEXT NOT NULL
);
CREATE TABLE sow_documents (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  filename TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  text TEXT NOT NULL,
  uploaded_at TEXT NOT NULL
);
CREATE TABLE scope_items (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  key TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  included_qty REAL,
  unit TEXT,
  used_qty REAL NOT NULL DEFAULT 0,
  overage_rate_cents INTEGER,
  sow_quote TEXT NOT NULL DEFAULT '',
  confirmed INTEGER NOT NULL DEFAULT 0,
  UNIQUE(client_id, key)
);
CREATE TABLE exclusions (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  text TEXT NOT NULL,
  sow_quote TEXT NOT NULL DEFAULT ''
);
CREATE TABLE rate_card (
  id INTEGER PRIMARY KEY,
  client_id INTEGER REFERENCES clients(id),
  label TEXT NOT NULL,
  unit TEXT NOT NULL,
  rate_cents INTEGER NOT NULL
);
CREATE TABLE inbound_events (
  id INTEGER PRIMARY KEY,
  event_id TEXT UNIQUE NOT NULL,
  received_at TEXT NOT NULL,
  payload TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'received',
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE messages (
  id INTEGER PRIMARY KEY,
  agentmail_message_id TEXT UNIQUE NOT NULL,
  thread_id TEXT,
  client_id INTEGER REFERENCES clients(id),
  direction TEXT NOT NULL,
  from_email TEXT NOT NULL,
  from_name TEXT,
  to_emails TEXT NOT NULL,
  cc_emails TEXT NOT NULL DEFAULT '[]',
  subject TEXT,
  sent_at TEXT NOT NULL,
  body_text TEXT NOT NULL,
  source_kind TEXT NOT NULL,
  role TEXT NOT NULL
);
CREATE TABLE asks (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  message_id INTEGER NOT NULL REFERENCES messages(id),
  quote TEXT NOT NULL,
  summary TEXT NOT NULL,
  scope_item_id INTEGER REFERENCES scope_items(id),
  verdict TEXT NOT NULL,
  revision_number INTEGER,
  revision_allowed REAL,
  billable INTEGER NOT NULL DEFAULT 0,
  estimated_units REAL,
  estimated_cents INTEGER,
  reasoning TEXT NOT NULL,
  confidence REAL NOT NULL,
  status TEXT NOT NULL DEFAULT 'logged',
  created_at TEXT NOT NULL
);
CREATE TABLE change_orders (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  ask_ids TEXT NOT NULL,
  number TEXT UNIQUE NOT NULL,
  title TEXT NOT NULL,
  body_text TEXT NOT NULL,
  amount_cents INTEGER NOT NULL,
  currency TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  to_email TEXT NOT NULL,
  agentmail_message_id TEXT,
  thread_id TEXT,
  created_at TEXT NOT NULL,
  sent_at TEXT,
  decided_at TEXT
);
CREATE TABLE receipts (
  id INTEGER PRIMARY KEY,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  change_order_id INTEGER REFERENCES change_orders(id),
  ask_id INTEGER REFERENCES asks(id),
  kind TEXT NOT NULL,
  approver_name TEXT,
  approver_email TEXT NOT NULL,
  approved_at TEXT NOT NULL,
  quote TEXT NOT NULL,
  message_id INTEGER NOT NULL REFERENCES messages(id),
  subject TEXT,
  content_sha256 TEXT NOT NULL
);
CREATE TABLE action_tokens (
  id INTEGER PRIMARY KEY,
  token_hash TEXT UNIQUE NOT NULL,
  action TEXT NOT NULL,
  target_id INTEGER NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT
);
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  detail TEXT NOT NULL
);
CREATE INDEX idx_asks_client_status ON asks(client_id, status);
CREATE INDEX idx_messages_thread ON messages(thread_id);
CREATE INDEX idx_receipts_client ON receipts(client_id);
"""

SCHEMA_V2 = r"""
CREATE TABLE app_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

SCHEMA_V3 = r"""
ALTER TABLE messages ADD COLUMN raw_body TEXT NOT NULL DEFAULT '';
CREATE TABLE revision_usage (
  id INTEGER PRIMARY KEY,
  scope_item_id INTEGER NOT NULL REFERENCES scope_items(id),
  revision_number INTEGER NOT NULL,
  ask_id INTEGER NOT NULL UNIQUE REFERENCES asks(id),
  created_at TEXT NOT NULL,
  UNIQUE(scope_item_id, revision_number)
);
"""

SCHEMA_V4 = r"""
CREATE TABLE pending_alerts (
  id INTEGER PRIMARY KEY,
  change_order_id INTEGER NOT NULL UNIQUE REFERENCES change_orders(id),
  client_id INTEGER NOT NULL REFERENCES clients(id),
  due_at TEXT NOT NULL,
  sent_at TEXT,
  low_confidence INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE outbound_log (
  id INTEGER PRIMARY KEY,
  at TEXT NOT NULL,
  recipients TEXT NOT NULL,
  subject TEXT NOT NULL,
  change_order_id INTEGER REFERENCES change_orders(id)
);
"""

SCHEMA_V5 = r"""
ALTER TABLE receipts ADD COLUMN detail TEXT NOT NULL DEFAULT '{}';
"""

SCHEMA_V6 = r"""
CREATE VIRTUAL TABLE messages_fts USING fts5(body_text, subject, content='messages', content_rowid='id');
CREATE VIRTUAL TABLE asks_fts USING fts5(summary, quote, content='asks', content_rowid='id');
CREATE VIRTUAL TABLE receipts_fts USING fts5(quote, subject, content='receipts', content_rowid='id');
INSERT INTO messages_fts(rowid,body_text,subject) SELECT id,body_text,coalesce(subject,'') FROM messages;
INSERT INTO asks_fts(rowid,summary,quote) SELECT id,summary,quote FROM asks;
INSERT INTO receipts_fts(rowid,quote,subject) SELECT id,quote,coalesce(subject,'') FROM receipts;
CREATE TRIGGER messages_fts_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid,body_text,subject) VALUES (new.id,new.body_text,coalesce(new.subject,''));
END;
CREATE TRIGGER asks_fts_ai AFTER INSERT ON asks BEGIN
  INSERT INTO asks_fts(rowid,summary,quote) VALUES (new.id,new.summary,new.quote);
END;
CREATE TRIGGER receipts_fts_ai AFTER INSERT ON receipts BEGIN
  INSERT INTO receipts_fts(rowid,quote,subject) VALUES (new.id,new.quote,coalesce(new.subject,''));
END;
"""

SCHEMA_V7 = r"""
CREATE TABLE transcript_jobs (
  id INTEGER PRIMARY KEY,
  event_id TEXT NOT NULL REFERENCES inbound_events(event_id),
  transcript_id TEXT NOT NULL,
  attachment_name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  text TEXT,
  created_at TEXT NOT NULL
);
"""

MIGRATIONS = ((1, SCHEMA_V1), (2, SCHEMA_V2), (3, SCHEMA_V3), (4, SCHEMA_V4), (5, SCHEMA_V5), (6, SCHEMA_V6), (7, SCHEMA_V7))


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.migrate()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def migrate(self) -> None:
        with self._lock, self.connect() as connection:
            current = connection.execute("PRAGMA user_version").fetchone()[0]
            for version, schema in MIGRATIONS:
                if version > current:
                    connection.executescript(schema)
                    connection.execute(f"PRAGMA user_version={version}")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self.connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()

    def execute(self, sql: str, params: tuple | dict = ()) -> int:
        with self.transaction() as connection:
            cursor = connection.execute(sql, params)
            return cursor.lastrowid

    def fetchone(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.connect() as connection:
            return connection.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.connect() as connection:
            return list(connection.execute(sql, params).fetchall())

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.fetchone("SELECT value FROM app_settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.execute(
            "INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
