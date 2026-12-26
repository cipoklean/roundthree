from __future__ import annotations

import asyncio
import csv
import io
import json
import re
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from svix import Webhook, WebhookVerificationError

from .clients.agentmail import FakeAgentMail, make_agentmail
from .clients.box import make_box
from .clients.llm import make_llm
from .clients.transcribe import make_transcriber
from .config import Settings
from .db import Database, utcnow
from .gateway import Gateway
from .pipeline.actions import dismiss_order, dispatch_due_alerts, send_change_order, waive_order
from .pipeline.commands import execute_command
from .pipeline.processor import process_event, recover_stuck
from .qa import answer_question
from .runtime import Runtime
from .security import consume_action_token, create_action_token, csrf_token, get_action_token, hash_passphrase, make_session, valid_csrf, valid_session, verify_passphrase
from .setup_link import ensure_setup_link
from .sow import confirm_ledger, extract_document_text, extract_ledger, slugify, store_sow

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


def _session(request: Request) -> str | None:
    token = request.cookies.get("rt_session")
    return token if valid_session(token, request.app.state.settings.app_secret) else None


def _check_csrf(request: Request, form) -> None:
    session = _session(request)
    if not session or not valid_csrf(str(form.get("csrf", "")), session, request.app.state.settings.app_secret):
        raise PermissionError("Invalid form token")


templates.env.globals["csrf"] = lambda request: csrf_token(request.cookies.get("rt_session", ""), request.app.state.settings.app_secret)


async def _alert_scheduler(runtime: Runtime) -> None:
    while True:
        await asyncio.sleep(15)
        try:
            await dispatch_due_alerts(runtime)
        except Exception:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = getattr(app.state, "settings", None) or Settings.from_env()
    settings.prepare()
    app.state.settings = settings
    app.state.db = Database(settings.database_path)
    app.state.gateway = Gateway(settings)
    await app.state.gateway.discover()
    app.state.agentmail = make_agentmail(settings, app.state.db, app.state.gateway)
    app.state.llm = make_llm(settings, app.state.db, app.state.gateway)
    app.state.transcriber = make_transcriber(settings, app.state.db, app.state.gateway)
    app.state.box = make_box(settings)
    app.state.runtime = Runtime(settings, app.state.db, app.state.gateway, app.state.agentmail, app.state.llm, app.state.transcriber, app.state.box)
    if isinstance(app.state.agentmail, FakeAgentMail):
        secret_path = settings.data_dir / "webhook_secret"
        if not secret_path.exists():
            secret_path.write_text(app.state.agentmail.webhook_secret)
            secret_path.chmod(0o600)
    if not app.state.db.get_setting("dashboard_passphrase"):
        ensure_setup_link(settings, app.state.db)
    if hasattr(app.state.transcriber, "resume_jobs"):
        await app.state.transcriber.resume_jobs()
    await recover_stuck(app.state.db, settings, app.state.agentmail, app.state.llm, app.state.runtime)
    scheduler = asyncio.create_task(_alert_scheduler(app.state.runtime))
    try:
        yield
    finally:
        scheduler.cancel()
        await app.state.gateway.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="RoundThree", lifespan=lifespan)
    if settings is not None:
        app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

    @app.exception_handler(PermissionError)
    async def permission_denied(request: Request, exc: PermissionError):
        return HTMLResponse("Forbidden", status_code=403)

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        path = request.url.path
        public = path in {"/healthz", "/webhooks/agentmail", "/login", "/setup"} or path.startswith("/static/") or path.startswith("/a/")
        if public or _session(request):
            return await call_next(request)
        return RedirectResponse("/login", status_code=303)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, object]:
        database = request.app.state.db
        return {
            "ok": True,
            "service": "roundthree",
            "mode": request.app.state.settings.mode,
            "database": "ready" if database.fetchone("SELECT 1 AS ready") else "unavailable",
            "schema_version": database.fetchone("PRAGMA user_version")[0],
        }

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        return templates.TemplateResponse(request=request, name="login.html", context={"error": None})

    @app.post("/login")
    async def login(request: Request):
        form = await request.form()
        encoded = request.app.state.db.get_setting("dashboard_passphrase")
        if not encoded or not verify_passphrase(str(form.get("passphrase", "")), encoded):
            return templates.TemplateResponse(request=request, name="login.html", context={"error": "That passphrase did not match."}, status_code=401)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie("rt_session", make_session(request.app.state.settings.app_secret), max_age=30 * 86400, httponly=True, secure=True, samesite="lax")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        form = await request.form()
        _check_csrf(request, form)
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie("rt_session")
        return response

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_page(request: Request, k: str, step: int | None = None):
        db = request.app.state.db
        if not get_action_token(db, k, "setup"):
            return HTMLResponse("Invalid or expired setup link", status_code=401)
        current = step or (1 if not db.get_setting("agency_name") else 2 if not db.get_setting("inbox_id") else 3)
        return templates.TemplateResponse(request=request, name="setup_inbox.html", context={"k": k, "step": current, "agent_email": request.app.state.agentmail.agent_address, "error": None})

    @app.post("/setup", response_class=HTMLResponse)
    async def setup_submit(request: Request):
        form = await request.form()
        token = str(form.get("k", ""))
        if not get_action_token(request.app.state.db, token, "setup"):
            return HTMLResponse("Invalid or expired setup link", status_code=401)
        step = int(form.get("step", "1"))
        settings = request.app.state.settings
        db = request.app.state.db
        try:
            if step == 1:
                values = {key: str(form.get(key, "")).strip() for key in ("agency_name", "am_name", "am_email", "timezone", "currency")}
                if not values["agency_name"] or not values["am_email"]:
                    raise ValueError("Agency name and AM email are required.")
                values["am_email"] = values["am_email"].lower()
                for key, value in values.items():
                    db.set_setting(key, value)
                    setattr(settings, key, value)
                if not db.fetchone("SELECT id FROM rate_card WHERE client_id IS NULL LIMIT 1"):
                    db.execute("INSERT INTO rate_card(client_id,label,unit,rate_cents) VALUES(NULL,'Extra revision round','round',25000)")
                    db.execute("INSERT INTO rate_card(client_id,label,unit,rate_cents) VALUES(NULL,'Hourly','hour',9500)")
                return RedirectResponse(f"/setup?k={token}&step=2", status_code=303)
            if step == 2:
                await request.app.state.agentmail.ensure_inbox()
                url = f"{settings.public_base_url}/webhooks/agentmail"
                webhook = await request.app.state.agentmail.ensure_webhook(url)
                secret = webhook.get("secret") or webhook.get("signing_secret") or (webhook.get("webhook") or {}).get("secret")
                if secret:
                    path = settings.data_dir / "webhook_secret"
                    path.write_text(secret)
                    path.chmod(0o600)
                return RedirectResponse(f"/setup?k={token}&step=3", status_code=303)
            passphrase = str(form.get("passphrase", ""))
            if len(passphrase) < 10:
                raise ValueError("Use at least 10 characters for the dashboard passphrase.")
            db.set_setting("dashboard_passphrase", hash_passphrase(passphrase))
            consume_action_token(db, token, "setup")
            response = RedirectResponse("/", status_code=303)
            response.set_cookie("rt_session", make_session(settings.app_secret), max_age=30 * 86400, httponly=True, secure=True, samesite="lax")
            return response
        except Exception as exc:
            return templates.TemplateResponse(request=request, name="setup_inbox.html", context={"k": token, "step": step, "agent_email": request.app.state.agentmail.agent_address, "error": str(exc)[:200]}, status_code=400)

    @app.post("/webhooks/agentmail")
    async def agentmail_webhook(request: Request, background_tasks: BackgroundTasks):
        raw = await request.body()
        secret_path = request.app.state.settings.data_dir / "webhook_secret"
        if not secret_path.exists():
            return JSONResponse({"error": "Webhook is not configured"}, status_code=401)
        try:
            Webhook(secret_path.read_text().strip()).verify(raw, dict(request.headers))
        except (WebhookVerificationError, ValueError, KeyError):
            return JSONResponse({"error": "Invalid signature"}, status_code=401)
        payload = json.loads(raw)
        if (payload.get("event_type") or payload.get("type") or "message.received") != "message.received":
            return {"status": "ignored"}
        event_id = str(payload.get("event_id") or payload.get("id") or request.headers.get("svix-id") or "")
        if not event_id:
            return JSONResponse({"error": "Missing event id"}, status_code=400)
        db = request.app.state.db
        await recover_stuck(db, request.app.state.settings, request.app.state.agentmail, request.app.state.llm, request.app.state.runtime)
        with db.transaction() as connection:
            cursor = connection.execute("INSERT OR IGNORE INTO inbound_events(event_id,received_at,payload) VALUES(?,?,?)", (event_id, utcnow(), raw.decode()))
            inserted = cursor.rowcount == 1
        if not inserted:
            return {"status": "duplicate"}
        background_tasks.add_task(process_event, db, event_id, request.app.state.settings, request.app.state.agentmail, request.app.state.llm, request.app.state.runtime)
        return {"status": "accepted"}

    @app.get("/new-client", response_class=HTMLResponse)
    async def new_client_page(request: Request):
        return templates.TemplateResponse(request=request, name="new_client.html", context={"error": None})

    @app.post("/new-client")
    async def new_client(request: Request):
        form = await request.form()
        _check_csrf(request, form)
        upload = form.get("sow")
        name = str(form.get("name", "")).strip()
        if not name or upload is None or not getattr(upload, "filename", None):
            return templates.TemplateResponse(request=request, name="new_client.html", context={"error": "Client name and a SOW file are required."}, status_code=400)
        content = await upload.read(10 * 1024 * 1024 + 1)
        if len(content) > 10 * 1024 * 1024:
            return templates.TemplateResponse(request=request, name="new_client.html", context={"error": "SOW files must be 10 MB or smaller."}, status_code=400)
        try:
            text = extract_document_text(upload.filename, content)
        except (ValueError, UnicodeDecodeError) as exc:
            return templates.TemplateResponse(request=request, name="new_client.html", context={"error": str(exc)}, status_code=400)
        base_slug = slugify(name)
        slug = base_slug
        suffix = 2
        db = request.app.state.db
        while db.fetchone("SELECT id FROM clients WHERE slug=?", (slug,)):
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        domains = [item.strip().lower().lstrip("@") for item in re.split(r"[,\s]+", str(form.get("domains", ""))) if item.strip()]
        contacts = []
        names = form.getlist("contact_name")
        emails = form.getlist("contact_email")
        approvals = form.getlist("can_approve")
        for index, email in enumerate(emails):
            if email.strip():
                contacts.append({"name": names[index].strip() if index < len(names) else "", "email": email.strip().lower(), "can_approve": str(index) in approvals})
        client_id = db.execute(
            "INSERT INTO clients(name,slug,domains,contacts,currency,created_at) VALUES(?,?,?,?,?,?)",
            (name, slug, json.dumps(domains), json.dumps(contacts), request.app.state.settings.currency, utcnow()),
        )
        store_sow(request.app.state.settings, db, client_id, upload.filename, content, text)
        _, warnings = await extract_ledger(request.app.state.settings, db, request.app.state.llm, client_id, text)
        db.set_setting(f"ledger_warnings:{client_id}", json.dumps(warnings))
        return RedirectResponse(f"/clients/{slug}/ledger/edit?review=1", status_code=303)

    @app.get("/clients/{slug}", response_class=HTMLResponse)
    async def client_page(request: Request, slug: str):
        db = request.app.state.db
        client = db.fetchone("SELECT * FROM clients WHERE slug=?", (slug,))
        if not client:
            return HTMLResponse("Client not found", status_code=404)
        return templates.TemplateResponse(
            request=request, name="client.html",
            context={
                "client": client,
                "items": db.fetchall("SELECT * FROM scope_items WHERE client_id=? ORDER BY id", (client["id"],)),
                "exclusions": db.fetchall("SELECT * FROM exclusions WHERE client_id=?", (client["id"],)),
                "asks": db.fetchall("SELECT a.*,m.from_email,m.from_name,m.sent_at,m.subject FROM asks a JOIN messages m ON m.id=a.message_id WHERE a.client_id=? ORDER BY a.id DESC LIMIT 100", (client["id"],)),
                "orders": db.fetchall("SELECT * FROM change_orders WHERE client_id=? ORDER BY id DESC", (client["id"],)),
                "receipts": db.fetchall("SELECT * FROM receipts WHERE client_id=? ORDER BY id DESC LIMIT 50", (client["id"],)),
                "domains": json.loads(client["domains"]),
                "agent_email": request.app.state.agentmail.agent_address,
            },
        )

    @app.get("/setup/health", response_class=HTMLResponse)
    async def setup_health(request: Request):
        if not _session(request):
            return RedirectResponse("/setup", 303)
        runtime = request.app.state.runtime
        await runtime.gateway.discover()
        last = runtime.db.fetchone("SELECT * FROM inbound_events ORDER BY received_at DESC LIMIT 1")
        size = runtime.db.path.stat().st_size if runtime.db.path.exists() else 0
        return templates.TemplateResponse(request=request, name="health.html", context={"statuses": runtime.gateway.statuses.values(), "webhook": runtime.db.get_setting("webhook_url"), "last": last, "data_dir": runtime.settings.data_dir, "size": size})

    @app.get("/clients/{slug}/invoice.csv")
    async def invoice_csv(request: Request, slug: str):
        db = request.app.state.db
        client = db.fetchone("SELECT * FROM clients WHERE slug=?", (slug,))
        if not client:
            return HTMLResponse("Client not found", status_code=404)
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["change_order", "title", "approved_at", "amount", "currency", "approver", "receipt", "receipt_sha256"])
        rows = db.fetchall("SELECT co.*,r.id AS receipt_id,r.approved_at,r.approver_email,r.content_sha256 FROM change_orders co JOIN receipts r ON r.change_order_id=co.id AND r.kind='change_order_approved' WHERE co.client_id=? AND co.status='approved' ORDER BY co.id", (client["id"],))
        for row in rows:
            writer.writerow([row["number"], row["title"], row["approved_at"], f"{row['amount_cents']/100:.2f}", row["currency"], row["approver_email"], f"{request.app.state.settings.public_base_url}/receipts/{row['receipt_id']}", row["content_sha256"]])
        return Response(output.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{slug}-approved-change-orders.csv"'})

    @app.get("/clients/{slug}/ledger/edit", response_class=HTMLResponse)
    async def ledger_page(request: Request, slug: str, review: int = 0):
        db = request.app.state.db
        client = db.fetchone("SELECT * FROM clients WHERE slug=?", (slug,))
        if not client:
            return HTMLResponse("Client not found", status_code=404)
        warnings = json.loads(db.get_setting(f"ledger_warnings:{client['id']}", "[]"))
        return templates.TemplateResponse(
            request=request, name="ledger_edit.html",
            context={"client": client, "items": db.fetchall("SELECT * FROM scope_items WHERE client_id=? ORDER BY id", (client["id"],)), "exclusions": db.fetchall("SELECT * FROM exclusions WHERE client_id=?", (client["id"],)), "warnings": warnings, "review": review},
        )

    @app.post("/clients/{slug}/ledger/edit")
    async def ledger_save(request: Request, slug: str):
        db = request.app.state.db
        client = db.fetchone("SELECT * FROM clients WHERE slug=?", (slug,))
        if not client:
            return HTMLResponse("Client not found", status_code=404)
        form = await request.form()
        _check_csrf(request, form)
        ids = form.getlist("item_id")
        deleted = set(form.getlist("delete"))
        keep = []

        def field(name: str, index: int) -> str:
            values = form.getlist(name)
            return str(values[index]).strip() if index < len(values) else ""

        with db.transaction() as connection:
            for index, raw_id in enumerate(ids):
                title = field("title", index)
                if not title or (raw_id and raw_id in deleted):
                    continue
                key = slugify(field("key", index) or title)
                included = float(field("included_qty", index)) if field("included_qty", index) else None
                rate = round(float(field("rate", index)) * 100) if field("rate", index) else None
                values = (key, title, field("description", index), field("kind", index), included, field("unit", index) or None, rate, field("sow_quote", index), client["id"])
                if raw_id:
                    connection.execute("UPDATE scope_items SET key=?,title=?,description=?,kind=?,included_qty=?,unit=?,overage_rate_cents=?,sow_quote=? WHERE id=? AND client_id=?", values[:-1] + (int(raw_id), client["id"]))
                    keep.append(int(raw_id))
                else:
                    cursor = connection.execute("INSERT INTO scope_items(key,title,description,kind,included_qty,unit,overage_rate_cents,sow_quote,client_id,confirmed) VALUES(?,?,?,?,?,?,?,?,?,0)", values)
                    keep.append(cursor.lastrowid)
            if keep:
                connection.execute(f"DELETE FROM scope_items WHERE client_id=? AND id NOT IN ({','.join('?' for _ in keep)})", (client["id"], *keep))
            else:
                connection.execute("DELETE FROM scope_items WHERE client_id=?", (client["id"],))
            connection.execute("DELETE FROM exclusions WHERE client_id=?", (client["id"],))
            exclusion_text = form.getlist("exclusion_text")
            exclusion_quotes = form.getlist("exclusion_quote")
            for index, text in enumerate(exclusion_text):
                if text.strip():
                    quote = exclusion_quotes[index].strip() if index < len(exclusion_quotes) else ""
                    connection.execute("INSERT INTO exclusions(client_id,text,sow_quote) VALUES(?,?,?)", (client["id"], text.strip(), quote))
        if form.get("confirm"):
            confirm_ledger(db, client["id"])
        return RedirectResponse(f"/clients/{slug}", status_code=303)

    @app.get("/ask", response_class=HTMLResponse)
    async def ask_page(request: Request):
        return templates.TemplateResponse(request=request, name="ask.html", context={"answer": None, "citations": [], "question": ""})

    @app.post("/ask", response_class=HTMLResponse)
    async def ask_submit(request: Request):
        form = await request.form()
        _check_csrf(request, form)
        question = str(form.get("question", "")).strip()
        answer, citations = await answer_question(request.app.state.runtime, question) if question else ("Ask a question about your clients.", [])
        return templates.TemplateResponse(request=request, name="ask.html", context={"answer": answer, "citations": citations, "question": question})

    @app.get("/receipts", response_class=HTMLResponse)
    async def receipts_page(request: Request, q: str = ""):
        like = f"%{q}%"
        receipts = request.app.state.db.fetchall("SELECT r.*,c.name AS client_name,c.slug,co.number FROM receipts r JOIN clients c ON c.id=r.client_id LEFT JOIN change_orders co ON co.id=r.change_order_id WHERE (?='' OR c.name LIKE ? OR r.quote LIKE ? OR r.approved_at LIKE ? OR r.approver_email LIKE ?) ORDER BY r.id DESC LIMIT 200", (q, like, like, like, like))
        return templates.TemplateResponse(request=request, name="receipts.html", context={"receipts": receipts, "q": q})

    @app.get("/receipts/{receipt_id}", response_class=HTMLResponse)
    async def receipt_page(request: Request, receipt_id: int):
        db = request.app.state.db
        receipt = db.fetchone("SELECT r.*,c.name AS client_name,c.slug,co.number FROM receipts r JOIN clients c ON c.id=r.client_id LEFT JOIN change_orders co ON co.id=r.change_order_id WHERE r.id=?", (receipt_id,))
        if not receipt:
            return HTMLResponse("Receipt not found", status_code=404)
        message = db.fetchone("SELECT * FROM messages WHERE id=?", (receipt["message_id"],))
        return templates.TemplateResponse(request=request, name="receipt.html", context={"receipt": receipt, "message": message, "detail": json.loads(receipt["detail"])})

    @app.get("/", response_class=HTMLResponse)
    async def dashboard(request: Request):
        db = request.app.state.db
        month = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()
        cards = []
        for client in db.fetchall("SELECT * FROM clients WHERE status!='archived' ORDER BY name"):
            items = db.fetchall("SELECT * FROM scope_items WHERE client_id=? AND confirmed=1 ORDER BY id", (client["id"],))
            alerts = db.fetchone("SELECT COUNT(*) AS count FROM asks WHERE client_id=? AND billable=1 AND status IN ('logged','alerted','change_order_sent')", (client["id"],))["count"]
            caught = db.fetchone("SELECT coalesce(sum(amount_cents),0) AS total FROM change_orders WHERE client_id=? AND status='approved' AND decided_at>=?", (client["id"], month))["total"]
            risk = db.fetchone("SELECT coalesce(sum(estimated_cents),0) AS total FROM asks WHERE client_id=? AND billable=1 AND status IN ('logged','alerted','change_order_sent')", (client["id"],))["total"]
            cards.append({"client": client, "items": items, "alerts": alerts, "caught": caught, "risk": risk})
        activity = db.fetchall("SELECT * FROM audit_log ORDER BY id DESC LIMIT 20")
        return templates.TemplateResponse(request=request, name="dashboard.html", context={"cards": cards, "activity": activity})

    @app.get("/change-orders/{order_id}", response_class=HTMLResponse)
    async def change_order_page(request: Request, order_id: int, notice: str | None = None):
        db = request.app.state.db
        order = db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,))
        if not order:
            return HTMLResponse("Change order not found", status_code=404)
        client = db.fetchone("SELECT * FROM clients WHERE id=?", (order["client_id"],))
        asks = db.fetchall("SELECT * FROM asks WHERE id IN (SELECT value FROM json_each(?))", (order["ask_ids"],))
        return templates.TemplateResponse(request=request, name="change_order.html", context={"order": order, "client": client, "asks": asks, "notice": notice})

    @app.post("/change-orders/{order_id}")
    async def change_order_save(request: Request, order_id: int):
        form = await request.form()
        _check_csrf(request, form)
        db = request.app.state.db
        order = db.fetchone("SELECT * FROM change_orders WHERE id=?", (order_id,))
        if not order:
            return HTMLResponse("Change order not found", status_code=404)
        action = str(form.get("action", "save"))
        if action in {"save", "send"} and order["status"] == "draft":
            amount = round(float(form.get("amount", "0")) * 100)
            db.execute("UPDATE change_orders SET title=?,body_text=?,amount_cents=? WHERE id=?", (str(form.get("title", "")), str(form.get("body_text", "")), amount, order_id))
        if action == "send":
            await send_change_order(request.app.state.runtime, order_id, "am")
            return RedirectResponse(f"/change-orders/{order_id}?notice=Sent", status_code=303)
        if action == "waive":
            await waive_order(request.app.state.runtime, order_id)
        if action == "dismiss":
            await dismiss_order(request.app.state.runtime, order_id)
        return RedirectResponse(f"/change-orders/{order_id}?notice=Saved", status_code=303)

    @app.get("/a/{token}", response_class=HTMLResponse)
    async def action_confirm(request: Request, token: str):
        row = get_action_token(request.app.state.db, token)
        return templates.TemplateResponse(request=request, name="action.html", context={"valid": bool(row), "token": token, "action": row["action"] if row else ""}, status_code=200 if row else 410)

    @app.post("/a/{token}", response_class=HTMLResponse)
    async def action_perform(request: Request, token: str):
        runtime = request.app.state.runtime
        row = get_action_token(runtime.db, token)
        if not row:
            return templates.TemplateResponse(request=request, name="action.html", context={"valid": False, "token": token, "action": ""}, status_code=410)
        action = row["action"]
        target_id = consume_action_token(runtime.db, token, action)
        if target_id is None:
            return templates.TemplateResponse(request=request, name="action.html", context={"valid": False, "token": token, "action": ""}, status_code=410)
        if action == "send_co":
            order = runtime.db.fetchone("SELECT * FROM change_orders WHERE id=?", (target_id,))
            await send_change_order(runtime, target_id, "am")
            return templates.TemplateResponse(request=request, name="action_done.html", context={"message": f"Sent to {order['to_email']}."})
        if action == "waive":
            await waive_order(runtime, target_id)
            return templates.TemplateResponse(request=request, name="action_done.html", context={"message": "Marked as free this time."})
        if action == "dismiss":
            await dismiss_order(runtime, target_id)
            return templates.TemplateResponse(request=request, name="action_done.html", context={"message": "Dismissed. No email was sent."})
        if action == "edit_co":
            return RedirectResponse(f"/change-orders/{target_id}", status_code=303)
        if action == "am_command":
            command = runtime.db.get_setting(f"am_command:{target_id}", "")
            result = await execute_command(runtime, target_id, command)
            return templates.TemplateResponse(request=request, name="action_done.html", context={"message": result})
        if action.startswith("assign_client:"):
            from .pipeline.classify import classify_message
            from .pipeline.actions import create_alert_for_message
            client_id = int(action.split(":", 1)[1])
            runtime.db.execute("UPDATE messages SET client_id=?,role='client' WHERE id=?", (client_id, target_id))
            await classify_message(runtime.db, runtime.llm, target_id)
            await create_alert_for_message(runtime, target_id)
            return templates.TemplateResponse(request=request, name="action_done.html", context={"message": "Client assigned and message classified."})
        if action == "ignore_unknown":
            return templates.TemplateResponse(request=request, name="action_done.html", context={"message": "Sender ignored."})
        return HTMLResponse("Unknown action", status_code=400)

    return app
app = create_app()
