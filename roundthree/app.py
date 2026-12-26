from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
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
from .pipeline.processor import process_event, recover_stuck
from .security import get_action_token
from .setup_link import ensure_setup_link
from .sow import confirm_ledger, extract_document_text, extract_ledger, slugify, store_sow

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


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
    app.state.transcriber = make_transcriber(settings)
    app.state.box = make_box(settings)
    if isinstance(app.state.agentmail, FakeAgentMail):
        secret_path = settings.data_dir / "webhook_secret"
        if not secret_path.exists():
            secret_path.write_text(app.state.agentmail.webhook_secret)
            secret_path.chmod(0o600)
    ensure_setup_link(settings, app.state.db)
    await recover_stuck(app.state.db, settings, app.state.agentmail, app.state.llm)
    try:
        yield
    finally:
        await app.state.gateway.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="RoundThree", lifespan=lifespan)
    if settings is not None:
        app.state.settings = settings
    app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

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

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_inbox_page(request: Request, k: str):
        if not get_action_token(request.app.state.db, k, "setup"):
            return HTMLResponse("Invalid or expired setup link", status_code=401)
        return templates.TemplateResponse(request=request, name="setup_inbox.html", context={"k": k, "agent_email": request.app.state.agentmail.agent_address, "error": None})

    @app.post("/setup", response_class=HTMLResponse)
    async def setup_inbox(request: Request):
        form = await request.form()
        token = str(form.get("k", ""))
        if not get_action_token(request.app.state.db, token, "setup"):
            return HTMLResponse("Invalid or expired setup link", status_code=401)
        try:
            await request.app.state.agentmail.ensure_inbox()
            url = f"{request.app.state.settings.public_base_url}/webhooks/agentmail"
            webhook = await request.app.state.agentmail.ensure_webhook(url)
            secret = webhook.get("secret") or webhook.get("signing_secret") or (webhook.get("webhook") or {}).get("secret")
            if secret:
                path = request.app.state.settings.data_dir / "webhook_secret"
                path.write_text(secret)
                path.chmod(0o600)
            return templates.TemplateResponse(request=request, name="setup_inbox.html", context={"k": token, "agent_email": request.app.state.agentmail.agent_address, "connected": True, "error": None})
        except Exception as exc:
            return templates.TemplateResponse(request=request, name="setup_inbox.html", context={"k": token, "agent_email": request.app.state.agentmail.agent_address, "error": str(exc)[:200]}, status_code=400)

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
        await recover_stuck(db, request.app.state.settings, request.app.state.agentmail, request.app.state.llm)
        with db.transaction() as connection:
            cursor = connection.execute("INSERT OR IGNORE INTO inbound_events(event_id,received_at,payload) VALUES(?,?,?)", (event_id, utcnow(), raw.decode()))
            inserted = cursor.rowcount == 1
        if not inserted:
            return {"status": "duplicate"}
        background_tasks.add_task(process_event, db, event_id, request.app.state.settings, request.app.state.agentmail, request.app.state.llm)
        return {"status": "accepted"}

    @app.get("/new-client", response_class=HTMLResponse)
    async def new_client_page(request: Request):
        return templates.TemplateResponse(request=request, name="new_client.html", context={"error": None})

    @app.post("/new-client")
    async def new_client(request: Request):
        form = await request.form()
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
                "domains": json.loads(client["domains"]),
                "agent_email": request.app.state.agentmail.agent_address,
            },
        )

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

    return app

app = create_app()
