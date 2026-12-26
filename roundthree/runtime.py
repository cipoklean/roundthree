from __future__ import annotations

from dataclasses import dataclass

from .clients.agentmail import AgentMailBase
from .config import Settings
from .db import Database
from .gateway import Gateway


@dataclass
class Runtime:
    settings: Settings
    db: Database
    gateway: Gateway
    agentmail: AgentMailBase
    llm: object
    transcriber: object
    box: object


async def create_runtime(settings: Settings | None = None) -> Runtime:
    from .clients.agentmail import make_agentmail
    from .clients.box import make_box
    from .clients.llm import make_llm
    from .clients.transcribe import make_transcriber

    settings = settings or Settings.from_env()
    settings.prepare()
    db = Database(settings.database_path)
    gateway = Gateway(settings)
    await gateway.discover()
    return Runtime(settings, db, gateway, make_agentmail(settings, db, gateway), make_llm(settings, db, gateway), make_transcriber(settings, db, gateway), make_box(settings))
