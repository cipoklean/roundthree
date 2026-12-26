from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from ..db import Database, utcnow

log = logging.getLogger(__name__)


async def process_event(db: Database, event_id: str) -> None:
    with db.transaction() as connection:
        event = connection.execute("SELECT * FROM inbound_events WHERE event_id=?", (event_id,)).fetchone()
        if not event or event["status"] in {"done", "ignored"} or event["attempts"] >= 3:
            return
        connection.execute("UPDATE inbound_events SET status='processing',attempts=attempts+1,error=NULL WHERE event_id=?", (event_id,))
    try:
        event = db.fetchone("SELECT payload FROM inbound_events WHERE event_id=?", (event_id,))
        if not event:
            return
        db.execute("UPDATE inbound_events SET status='done' WHERE event_id=?", (event_id,))
    except Exception as exc:
        log.exception("Event %s failed", event_id)
        current = db.fetchone("SELECT attempts FROM inbound_events WHERE event_id=?", (event_id,))
        status = "error" if current and current["attempts"] >= 3 else "received"
        db.execute("UPDATE inbound_events SET status=?,error=? WHERE event_id=?", (status, str(exc)[:200], event_id))


async def recover_stuck(db: Database) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    events = db.fetchall("SELECT event_id FROM inbound_events WHERE status IN ('received','processing') AND received_at<? ORDER BY id", (cutoff,))
    for event in events:
        await process_event(db, event["event_id"])
