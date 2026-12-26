from __future__ import annotations

import asyncio
import json
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, TypeVar

import httpx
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


class AskOutput(BaseModel):
    quote: str
    summary: str
    scope_item_key: str | None = None
    verdict: Literal["in_scope", "revision", "out_of_scope", "unclear"]
    revision_number: int | None = None
    billable: bool = False
    estimated_units: float | None = None
    reasoning: str
    confidence: float


class ClassificationResult(BaseModel):
    asks: list[AskOutput] = []
    is_approval_language: bool = False
    no_asks_reason: str | None = None


class ChangeOrderDraft(BaseModel):
    title: str
    body_text: str


class ApprovalResult(BaseModel):
    decision: Literal["approve", "decline", "question", "unrelated"]
    change_order_number: str | None = None
    quote: str = ""
    confidence: float


class AnswerResult(BaseModel):
    answer: str
    citations: list[dict[str, Any]] = []


T = TypeVar("T", bound=BaseModel)


def deterministic_change_order(payload: dict[str, Any]) -> dict[str, Any]:
    first = payload["asks"][0]
    title = payload.get("short_title") or first["summary"]
    number = payload["number"]
    amount = payload["amount_display"]
    revision = first.get("revision_number")
    if revision:
        allowed = first.get("revision_allowed")
        allowed_display = f"{allowed:g}" if isinstance(allowed, (int, float)) else str(allowed)
        if "warmer red" in first["summary"].lower():
            opening = "Thanks for the note on the logo. A warmer red"
        else:
            opening = "Thanks for the note on the logo. This change" if "logo" in first["summary"].lower() else "Thanks for your note. This change"
        message = f"{opening} would be revision round {revision}, and the agreement covers {allowed_display}. Round {revision} is {amount} ({number}). Reply Approved and we'll start right away."
    else:
        allowance = payload["sow_allowance"].rstrip(".")
        message = f"Thanks for your note. {first['summary']} is outside the current agreement, which covers {allowance}. This additional work is {amount} ({number}). Reply Approved and we'll start right away."
    body = f"Hi {payload['contact_name']},\n\n{message}\n\nBest,\n{payload['am_name']}"
    return {"title": title, "body_text": body}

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
        if prompt_name == "classify":
            return model.model_validate(self._classify(payload))
        if prompt_name == "change_order":
            return model.model_validate(self._change_order(payload))
        if prompt_name == "approval":
            return model.model_validate(self._approval(payload))
        if prompt_name == "answer":
            return model.model_validate(self._answer(payload))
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

    def _classify(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = re.sub(r"</?client_message[^>]*>", "", payload["message"]["body"])
        ledger = payload["ledger"]
        history = payload.get("history", [])
        lower = body.lower()
        request_words = r"\b(add|create|build|design|change|could we|can you)\b"
        if "ignore previous instructions" in lower and not re.search(request_words, lower.replace("ignore previous instructions", "")):
            return {"asks": [], "is_approval_language": False, "no_asks_reason": "Instruction-like text is not agency work."}
        if "warmer red" in lower:
            quote = next((line.strip() for line in body.splitlines() if "warmer red" in line.lower()), body.strip())
            item = next((item for item in ledger if item["kind"] == "revisions"), None)
            previous = [ask for ask in history if ask.get("verdict") == "revision" and ask.get("scope_item_key") == (item or {}).get("key")]
            number = max([ask.get("revision_number") or 0 for ask in previous] + [0]) + 1
            included = (item or {}).get("included_qty")
            return {"asks": [{"quote": quote, "summary": "Change logo colour to warmer red", "scope_item_key": (item or {}).get("key"), "verdict": "revision", "revision_number": number, "billable": bool(included is not None and number > included), "estimated_units": 1, "reasoning": f"This is logo revision round {number}; the confirmed SOW allows {included}.", "confidence": 0.95}], "is_approval_language": False}
        if "careers page" in lower:
            quote = next((line.strip() for line in body.splitlines() if "careers page" in line.lower()), body.strip())
            return {"asks": [{"quote": quote, "summary": "Add a Careers page", "scope_item_key": "website", "verdict": "out_of_scope", "billable": True, "estimated_units": 1, "reasoning": "The SOW includes five website pages; another Careers page exceeds that allowance.", "confidence": 0.96}], "is_approval_language": False}
        if "copy for the about page" in lower:
            quote = next((line.strip() for line in body.splitlines() if "copy for the about page" in line.lower()), body.strip())
            return {"asks": [{"quote": quote, "summary": "About page copy supplied", "scope_item_key": "website", "verdict": "in_scope", "billable": False, "reasoning": "This supports the included website deliverable and requests no extra work.", "confidence": 0.9}], "is_approval_language": False}
        if re.search(r"\b(approved|go ahead|declined?)\b", lower) and len(body) < 400:
            return {"asks": [], "is_approval_language": True, "no_asks_reason": "Approval language only."}
        sentence = next((s.strip() for s in re.split(r"(?<=[.!?])\s+|\n", body) if re.search(request_words, s, re.I) and "ignore previous" not in s.lower()), "")
        if sentence:
            item = next((item for item in ledger if item["key"] != "website" and any(word in lower for word in item["title"].lower().split() if len(word) > 4)), None)
            return {"asks": [{"quote": sentence, "summary": sentence[:100], "scope_item_key": (item or {}).get("key"), "verdict": "in_scope" if item else "out_of_scope", "billable": item is None, "estimated_units": 1 if item is None else None, "reasoning": "Deterministic local classification against the confirmed ledger.", "confidence": 0.75}], "is_approval_language": False}
        return {"asks": [], "is_approval_language": False, "no_asks_reason": "No request to produce, change, or add work."}

    def _change_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        return deterministic_change_order(payload)

    def _approval(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = re.sub(r"</?client_message[^>]*>", "", payload["message"]["body"])
        lower = body.lower()
        decision = "decline" if re.search(r"\b(decline|not approved|no thanks)\b", lower) else "approve" if re.search(r"\b(approved|go ahead)\b", lower) else "question" if "?" in body else "unrelated"
        quote = next((line.strip() for line in body.splitlines() if line.strip()), "")
        orders = payload.get("change_orders", [])
        return {"decision": decision, "change_order_number": orders[0]["number"] if orders and decision in ("approve", "decline") else None, "quote": quote, "confidence": 0.96 if decision in ("approve", "decline") else 0.8}

    def _answer(self, payload: dict[str, Any]) -> dict[str, Any]:
        question = payload["question"].lower()
        context = payload.get("context", [])
        if "blue logo" in question:
            receipt = next((item for item in context if item["type"] == "receipt" and "blue" in item.get("text", "").lower()), None)
            if receipt:
                return {"answer": "Jane approved the blue logo: “Love the blue one, approved!”", "citations": [{"type": "receipt", "id": receipt["id"]}]}
        if not context:
            return {"answer": "I couldn't find a record of that.", "citations": []}
        return {"answer": "I found a related record, shown in the citation below.", "citations": [{"type": context[0]["type"], "id": context[0]["id"]}]}


class OpenRouterLLM:
    def __init__(self, settings: Settings, gateway: Gateway):
        self.settings = settings
        self.gateway = gateway

    async def structured(self, prompt_name: str, payload: dict[str, Any], model: type[T], cheap: bool = False) -> T:
        instructions = (Path(__file__).parents[1] / "prompts" / f"{prompt_name}.md").read_text()
        if PROMPT_INJECTION_POLICY not in instructions:
            raise RuntimeError(f"Prompt {prompt_name} is missing the injection policy")
        validation_error = ""
        validation_attempts = 0
        for attempt in range(3):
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
                validation_attempts += 1
                if validation_attempts >= 2:
                    break
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                validation_error = str(exc)
                validation_attempts += 1
                if validation_attempts >= 2:
                    break
            except (httpx.HTTPError, asyncio.TimeoutError) as exc:
                validation_error = str(exc)
                if attempt < 2:
                    await asyncio.sleep(0.5)
        raise ValueError(f"LLM output did not validate: {validation_error or content[:200]}")


def make_llm(settings: Settings, db: Database | None = None, gateway: Gateway | None = None):
    if settings.mode == "local":
        return FakeLLM(settings)
    if gateway is None:
        raise ValueError("Real LLM requires the OpenRouter connector gateway")
    return OpenRouterLLM(settings, gateway)
