from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..config import Settings


class FakeLLM:
    def __init__(self, settings: Settings, fixtures: dict[str, dict[str, Any]] | None = None):
        self.settings = settings
        self.fixtures = fixtures or {}

    async def complete(self, prompt_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if prompt_name in self.fixtures:
            return deepcopy(self.fixtures[prompt_name])
        return {"fixture": prompt_name, "received": sorted(payload)}


def make_llm(settings: Settings) -> FakeLLM | None:
    return FakeLLM(settings) if settings.mode == "local" else None
