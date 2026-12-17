"""Thin wrapper: one structured Claude call per agent turn."""
from __future__ import annotations

import logging
from typing import Protocol, TypeVar

import anthropic
from pydantic import BaseModel

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLM(Protocol):
    def ask(self, system: str, user: str, schema: type[T], effort: str = "medium",
            web_search: bool = False) -> T | None: ...


class ClaudeLLM:
    """Every agent goes through here. Returns None when no usable answer came back;
    callers treat None as 'no opinion' (and the trader then holds)."""

    def __init__(self, model: str = "claude-opus-5-5", client: anthropic.Anthropic | None = None):
        self.model = model
        self.client = client or anthropic.Anthropic()

    def ask(self, system, user, schema, effort="medium", web_search=False):
        tools = []
        if web_search:
            tools.append({"type": "web_search_20260318", "name": "web_search", "max_uses": 5})
        messages = [{"role": "user", "content": user}]
        try:
            for _ in range(3):  # server tools can pause a long turn; resume up to twice
                resp = self.client.beta.messages.parse(
                    model=self.model,
                    max_tokens=16000,
                    system=system,
                    messages=messages,
                    output_format=schema,
                    output_config={"effort": effort},
                    betas=[FALLBACK_BETA],
                    fallbacks="default",
                    **({"tools": tools} if tools else {}),
                )
                if resp.stop_reason != "pause_turn":
                    break
                messages = messages + [{"role": "assistant", "content": resp.content}]
        except anthropic.RateLimitError as e:
            log.warning("rate limited: %s", e)
            return None
        except anthropic.APIStatusError as e:
            log.error("Claude API error %s: %s", e.status_code, e.message)
            return None
        except anthropic.APIConnectionError as e:
            log.error("Claude connection error: %s", e)
            return None

        if resp.stop_reason == "refusal":
            log.warning("model declined (%s)", getattr(resp.stop_details, "category", None))
            return None
        if resp.stop_reason == "max_tokens":
            log.warning("response cut off at max_tokens")
            return None
        return resp.parsed_output
