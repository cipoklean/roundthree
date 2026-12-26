from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone

from .pipeline.actions import email_am, money
from .runtime import Runtime, create_runtime


def build_report(runtime: Runtime, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    since = (now - timedelta(days=7)).isoformat()
    sections = []
    total_caught = total_at_risk = total_waived = 0
    caught_clients = set()
    clients = runtime.db.fetchall("SELECT * FROM clients WHERE status='active' ORDER BY name")
    for client in clients:
        ledger = []
        for item in runtime.db.fetchall("SELECT * FROM scope_items WHERE client_id=? AND confirmed=1 ORDER BY id", (client["id"],)):
            included = item["included_qty"]
            used = item["used_qty"]
            if included is None:
                bar = "────────"
            else:
                filled = min(8, round((used / included) * 8)) if included else (8 if used else 0)
                bar = "█" * filled + "░" * (8 - filled)
            ledger.append({"item": item, "bar": bar, "over": max(0, used - (included or 0))})
        new_asks = runtime.db.fetchone("SELECT COUNT(*) AS count FROM asks WHERE client_id=? AND created_at>=?", (client["id"], since))["count"]
        open_alerts = runtime.db.fetchone("SELECT COUNT(*) AS count FROM asks WHERE client_id=? AND billable=1 AND status IN ('logged','alerted','change_order_sent')", (client["id"],))["count"]
        orders = runtime.db.fetchall("SELECT * FROM change_orders WHERE client_id=? AND created_at>=? ORDER BY id", (client["id"], since))
        caught = runtime.db.fetchone("SELECT coalesce(sum(amount_cents),0) AS total FROM change_orders WHERE client_id=? AND status='approved' AND decided_at>=?", (client["id"], since))["total"]
        at_risk = runtime.db.fetchone("SELECT coalesce(sum(estimated_cents),0) AS total FROM asks WHERE client_id=? AND billable=1 AND status IN ('logged','alerted','change_order_sent')", (client["id"],))["total"]
        waived = runtime.db.fetchone("SELECT coalesce(sum(amount_cents),0) AS total FROM change_orders WHERE client_id=? AND status='waived' AND decided_at>=?", (client["id"], since))["total"]
        total_caught += caught
        total_at_risk += at_risk
        total_waived += waived
        if caught:
            caught_clients.add(client["id"])
        sections.append({"client": client, "ledger": ledger, "new_asks": new_asks, "open_alerts": open_alerts, "orders": orders, "caught": caught, "at_risk": at_risk, "waived": waived})
    currency = clients[0]["currency"] if clients else runtime.settings.currency
    return {"sections": sections, "total_caught": total_caught, "total_at_risk": total_at_risk, "total_waived": total_waived, "caught_clients": len(caught_clients), "currency": currency, "since": since, "headline": f"RoundThree caught {money(total_caught, currency)} this week across {len(caught_clients)} clients."}


def render_report(runtime: Runtime, report: dict) -> str:
    from .pipeline.actions import emails
    return emails.get_template("weekly_report.txt").render(report=report, money=money, dashboard_url=runtime.settings.public_base_url)


async def send_report(runtime: Runtime) -> dict:
    report = build_report(runtime)
    return await email_am(runtime, report["headline"], "weekly_report", report=report)


def main() -> None:
    parser = argparse.ArgumentParser(description="Print or send the weekly scope report")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--print", action="store_true", dest="print_report")
    group.add_argument("--send", action="store_true")
    args = parser.parse_args()

    async def run() -> None:
        runtime = await create_runtime()
        try:
            if args.send:
                await send_report(runtime)
            else:
                print(render_report(runtime, build_report(runtime)))
        finally:
            await runtime.gateway.close()

    asyncio.run(run())


if __name__ == "__main__":
    main()
