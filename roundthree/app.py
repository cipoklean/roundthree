from __future__ import annotations

import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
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
    app.state.llm = make_llm(settings)
    app.state.transcriber = make_transcriber(settings)
    app.state.box = make_box(settings)
    if isinstance(app.state.agentmail, FakeAgentMail):
        secret_path = settings.data_dir / "webhook_secret"
        if not secret_path.exists():
            secret_path.write_text(app.state.agentmail.webhook_secret)
            secret_path.chmod(0o600)
    ensure_setup_link(settings, app.state.db)
    await recover_stuck(app.state.db)
    try:
        yield
    finally:
        await app.state.gateway.close()


def create_app(settings: Settings | None = None) -> FastAPI:
    app = FastAPI(title="RoundThree", lifespan=lifespan)
    if settings is not None:
        app.state.settings = settings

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
        await recover_stuck(db)
        with db.transaction() as connection:
            cursor = connection.execute("INSERT OR IGNORE INTO inbound_events(event_id,received_at,payload) VALUES(?,?,?)", (event_id, utcnow(), raw.decode()))
            inserted = cursor.rowcount == 1
        if not inserted:
            return {"status": "duplicate"}
        background_tasks.add_task(process_event, db, event_id)
        return {"status": "accepted"}

    return app


app = create_app()
