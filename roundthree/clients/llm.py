from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ValidationError

from ..config import Settings
from ..db import Database
from ..gateway import Gateway
from ..security import PROMPT_INJECTION_POLICY


class ScopeItemOutput(BaseModel):
    key: str
    title: str
    kind: Literal["deliverable", "revisions", "hours", "meetings", "other"]
    description: str = ""
    included_qty: float | None = None
    unit: str | None = None
    overage_rate_cents: int | None = None
    sow_quote: str = ""


class SOWResult(BaseModel):
    client_name_guess: str = ""
    items: list[ScopeItemOutput] = []
    exclusions: list[dict[str, str]] = []
    rates: list[dict[str, Any]] = []
    warnings: list[str] = []


T = TypeVar("T", bound=BaseModel)


class FakeLLM:
    def __init__(self, settings: Settings, fixtures: dict[str, dict[str, Any]] | None = None):
        self.settings = settings
        self.fixtures = fixtures or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def complete(self, prompt_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        if prompt_name in self.fixtures:
            return deepcopy(self.fixtures[prompt_name])
        return {"fixture": prompt_name, "received": sorted(payload)}

    async def structured(self, prompt_name: str, payload: dict[str, Any], model: type[T], cheap: bool = False) -> T:
        self.calls.append((prompt_name, payload))
        if prompt_name in self.fixtures:
            return model.model_validate(deepcopy(self.fixtures[prompt_name]))
        if prompt_name == "sow_extract":
            return model.model_validate(self._sow(payload["sow_text"]))
        return model.model_validate(await self.complete(prompt_name, payload))

    def _sow(self, wrapped_text: str) -> dict[str, Any]:
        text = re.sub(r"</?sow_document[^>]*>", "", wrapped_text)
        if "Northpole Bakery" not in text:
            return {"client_name_guess": "", "items": [], "exclusions": [], "rates": [], "warnings": ["No ledger entries could be determined by the local fixture."]}
        quotes = {
            "logo": "Logo design: 1 primary logo + 2 variations.",
            "revisions": "Logo design includes 2 revision rounds.",
            "website": "Website: one 5-page website.",
            "social": "Social media kit: 1 kit with 10 templates.",
            "revision_rate": "Additional revision round: $250.",
            "page_rate": "Additional website page: $400.",
            "hourly": "Hourly work: $95 per hour.",
            "exclusions": "Exclusions: printing, photography, and copywriting.",
        }
        if any(quote not in text for quote in quotes.values()):
            return {"client_name_guess": "Northpole Bakery", "items": [], "warnings": ["Local fixture SOW wording does not match."]}
        return {
            "client_name_guess": "Northpole Bakery",
            "items": [
                {"key": "logo", "title": "Logo design", "kind": "deliverable", "description": "1 primary logo + 2 variations", "included_qty": 1, "unit": "logo", "sow_quote": quotes["logo"]},
                {"key": "logo-revisions", "title": "Logo revision rounds", "kind": "revisions", "included_qty": 2, "unit": "revision rounds", "overage_rate_cents": 25000, "sow_quote": quotes["revisions"]},
                {"key": "website", "title": "5-page website", "kind": "deliverable", "included_qty": 5, "unit": "pages", "overage_rate_cents": 40000, "sow_quote": quotes["website"]},
                {"key": "social-media-kit", "title": "Social media kit", "kind": "deliverable", "description": "10 templates", "included_qty": 1, "unit": "kit", "sow_quote": quotes["social"]},
            ],
            "exclusions": [{"text": name.capitalize(), "sow_quote": quotes["exclusions"]} for name in ("printing", "photography", "copywriting")],
            "rates": [
                {"label": "Additional revision round", "unit": "round", "rate_cents": 25000, "sow_quote": quotes["revision_rate"]},
                {"label": "Additional website page", "unit": "page", "rate_cents": 40000, "sow_quote": quotes["page_rate"]},
                {"label": "Hourly", "unit": "hour", "rate_cents": 9500, "sow_quote": quotes["hourly"]},
            ],
            "warnings": [],
        }


class OpenRouterLLM:
    def __init__(self, settings: Settings, gateway: Gateway):
        self.settings = settings
        self.gateway = gateway

    async def structured(self, prompt_name: str, payload: dict[str, Any], model: type[T], cheap: bool = False) -> T:
        instructions = (Path(__file__).parent / "prompts" / f"{prompt_name}.md").read_text()
        if PROMPT_INJECTION_POLICY not in instructions:
            raise RuntimeError(f"Prompt {prompt_name} is missing the injection policy")
        validation_error = ""
        for attempt in range(2):
            content = ""
            try:
                user = json.dumps(payload, ensure_ascii=False)
                if validation_error:
                    user += f"\nPrevious output failed validation: {validation_error}. Return corrected JSON only."
                response = await self.gateway.request(
                    "openrouter", "POST", "/api/v1/chat/completions",
                    json={
                        "model": self.settings.llm_model_cheap if cheap else self.settings.llm_model,
                        "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": user}],
                        "response_format": {"type": "json_object"}, "temperature": 0,
                    },
                    timeout=60,
                )
                content = response.json()["choices"][0]["message"]["content"]
                try:
                    data = json.loads(content)
                except json.JSONDecodeError:
                    match = re.search(r"\{.*\}", content, re.S)
                    if not match:
                        raise
                    data = json.loads(match.group())
                return model.model_validate(data)
            except ValidationError as exc:
                validation_error = str(exc)
            except (ValueError, KeyError, json.JSONDecodeError):
                if attempt == 0:
                    await asyncio.sleep(0.5)
        raise ValueError(f"LLM output did not validate: {validation_error or content[:200]}")


def make_llm(settings: Settings, db: Database | None = None, gateway: Gateway | None = None):
    if settings.mode == "local":
        return FakeLLM(settings)
    if gateway is None:
        raise ValueError("Real LLM requires the OpenRouter connector gateway")
    return OpenRouterLLM(settings, gateway)
