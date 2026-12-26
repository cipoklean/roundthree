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
