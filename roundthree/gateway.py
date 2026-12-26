from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from dataclasses import dataclass
from typing import Any

import httpx

from .config import Settings

log = logging.getLogger(__name__)


@dataclass
class ConnectorStatus:
    name: str
    match: str
    gateway_base_url: str | None = None
    next_step: str | None = None
    manage_url: str | None = None
    usage_snippet: str | None = None


class Gateway:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.statuses: dict[str, ConnectorStatus] = {}
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(60))

    async def close(self) -> None:
        await self.http.aclose()

    async def discover(self) -> dict[str, ConnectorStatus]:
        if self.settings.mode == "local":
            for name in ("agentmail", "openrouter", "assemblyai", "box"):
                self.statuses[name] = ConnectorStatus(name, "connected", f"local://{name}")
            return self.statuses
        for name in ("agentmail", "openrouter", "assemblyai", "box"):
            override = getattr(self.settings, f"gw_{name}")
            if override:
                self.statuses[name] = ConnectorStatus(name, "connected", override.rstrip("/"))
                continue
            try:
                result = await asyncio.to_thread(
                    subprocess.run,
                    ["sprite-env", "connectors", "find", name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                data = json.loads(result.stdout)
                connector = data.get("connector") or {}
                status = ConnectorStatus(
                    name=name,
                    match=data.get("match", "none"),
                    gateway_base_url=connector.get("gateway_base_url"),
                    next_step=data.get("next_step"),
                    manage_url=data.get("manage_url"),
                    usage_snippet=connector.get("usage_snippet"),
                )
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                status = ConnectorStatus(name, "none", next_step=str(exc))
            if status.gateway_base_url:
                status.gateway_base_url = status.gateway_base_url.rstrip("/")
            self.statuses[name] = status
            if status.match != "connected":
                log.warning("Connector %s is %s: %s %s", name, status.match, status.next_step or "", status.manage_url or "")
        return self.statuses

    def base_url(self, name: str, required: bool = True) -> str | None:
        status = self.statuses.get(name)
        if status and status.match == "connected" and status.gateway_base_url:
            return status.gateway_base_url.rstrip("/")
        if required:
            raise RuntimeError(f"Connector {name} is not connected")
        return None

    async def request(self, provider: str, method: str, path: str, **kwargs: Any) -> httpx.Response:
        headers = dict(kwargs.pop("headers", {}) or {})
        if any(key.lower() == "authorization" for key in headers):
            raise ValueError("Provider credentials must stay behind the connector gateway")
        base = self.base_url(provider)
        response = await self.http.request(method, f"{base}/{path.lstrip('/')}", headers=headers, **kwargs)
        response.raise_for_status()
        return response
