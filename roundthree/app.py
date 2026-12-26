from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from .clients.agentmail import make_agentmail
from .clients.box import make_box
from .clients.llm import make_llm
from .clients.transcribe import make_transcriber
from .config import Settings
from .db import Database


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = getattr(app.state, "settings", None) or Settings.from_env()
    settings.prepare()
    app.state.settings = settings
    app.state.db = Database(settings.database_path)
    app.state.agentmail = make_agentmail(settings)
    app.state.llm = make_llm(settings)
    app.state.transcriber = make_transcriber(settings)
    app.state.box = make_box(settings)
    yield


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

    return app


app = create_app()
