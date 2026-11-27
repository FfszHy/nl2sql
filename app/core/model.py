import asyncio
import hashlib
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.core.errors import AgentError


LOGGER = logging.getLogger(__name__)
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
_RETRYABLE_TRANSPORT = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
_RETRY_DELAY = 0.25
_MAX_RETRY_AFTER = 3.0
_MAX_TOOL_CALLS_PER_RESPONSE = 14


@dataclass(frozen=True)
class ChatAttempt:
    attempt: int
    elapsed_ms: int
    http_status: int | None
    outcome: str
    scheduled_retry_ms: int | None = None
    tool_call_count: int | None = None


def _retry_delay(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return _RETRY_DELAY
    try:
        delay = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            delay = when.timestamp() - time.time()
        except (ValueError, OverflowError, OSError):
            return _RETRY_DELAY
    if delay > _MAX_RETRY_AFTER:
        return None
    return max(_RETRY_DELAY, delay) if math.isfinite(delay) else _RETRY_DELAY


def _decode_completion(response: httpx.Response, *, retain_tool_reasoning: bool) -> dict[str, Any]:
    choices = response.json()["choices"]
    if not isinstance(choices, list) or len(choices) != 1:
        raise ValueError("expected exactly one model choice")
    choice = choices[0]
    finish_reason = choice.get("finish_reason")
    if finish_reason in ("length", "content_filter"):
        raise AgentError("MODEL_PROTOCOL", "问数模型未能完成本次响应。", 502, details={"reason": finish_reason})

    message = choice["message"]
    if message.get("role", "assistant") != "assistant":
        raise ValueError("expected an assistant message")
    calls = message.get("tool_calls")
    if calls is not None and not isinstance(calls, list):
        raise ValueError("expected a tool call list")
    if not calls:
        content = message.get("content")
        if not isinstance(content, str) or not content.strip() or finish_reason == "tool_calls":
            raise ValueError("expected assistant content or a tool call")
        return {"content": content[:1000]}
    if len(calls) > _MAX_TOOL_CALLS_PER_RESPONSE:
        raise ValueError("too many tool calls")

    actions = []
    seen_ids = set()
    for call in calls:
        identifier, function = call["id"], call["function"]
        name, arguments = function["name"], function["arguments"]
        if call.get("type", "function") != "function" or not (
            isinstance(identifier, str) and identifier.strip() and isinstance(name, str) and name.strip()
            and isinstance(arguments, str)
        ):
            raise ValueError("invalid tool call envelope")
        canonical_id = identifier[:160]
        if canonical_id in seen_ids:
            raise ValueError("duplicate tool call ID")
        seen_ids.add(canonical_id)
        # The graph validates tool names and argument JSON before any tool can run.
        actions.append({"id": canonical_id, "name": name[:128], "arguments": arguments})

    result = actions[0] if len(actions) == 1 else {"calls": actions}
    reasoning = message.get("reasoning_content") if retain_tool_reasoning else None
    if reasoning is not None:
        if not isinstance(reasoning, str):
            raise ValueError("expected text reasoning content")
        result["reasoning_content"] = reasoning
    return result


class ToolCallingModel:
    def __init__(
        self, client: httpx.AsyncClient, base_url: str, api_key: str, model: str, *,
        max_tokens: int | None = None, temperature: float | None = None,
        thinking: str | None = None, reasoning_effort: str | None = None,
        on_attempt: Callable[[ChatAttempt], None] | None = None,
    ) -> None:
        self.client = client
        self.url = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        if thinking not in (None, "enabled", "disabled"):
            raise ValueError("thinking must be enabled or disabled")
        self.thinking = thinking
        self.reasoning_effort = reasoning_effort
        self.on_attempt = on_attempt

    @property
    def reasoning_profile(self) -> str | None:
        if self.thinking == "disabled" or (self.thinking is None and self.reasoning_effort is None):
            return None
        profile = json.dumps((self.url, self.model, self.thinking, self.reasoning_effort), separators=(",", ":"))
        return hashlib.sha256(profile.encode()).hexdigest()

    def _record_attempt(self, attempt: int, started: float, status: int | None, outcome: str,
                        retry_delay: float | None = None, *, tool_call_count: int | None = None) -> None:
        if self.on_attempt is not None:
            elapsed_ms = round(1000 * (time.perf_counter() - started))
            retry_ms = None if retry_delay is None else round(1000 * retry_delay)
            self.on_attempt(ChatAttempt(attempt, elapsed_ms, status, outcome, retry_ms, tool_call_count))

    async def complete(self, messages: list[dict], tools: list[dict]) -> dict[str, Any]:
        payload = {"model": self.model, "messages": messages, "tools": tools, "stream": False}
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if self.temperature is not None:
            payload["temperature"] = self.temperature
        if self.thinking is not None:
            payload["thinking"] = {"type": self.thinking}
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        retain_tool_reasoning = self.reasoning_profile is not None
        for attempt in (1, 2):
            delay = _RETRY_DELAY
            started = time.perf_counter()
            status = None
            try:
                response = await self.client.post(self.url, headers={"Authorization": f"Bearer {self.api_key}"}, json=payload)
            except asyncio.CancelledError:
                self._record_attempt(attempt, started, status, "cancelled")
                raise
            except httpx.HTTPError as error:
                failure = AgentError("MODEL_UNAVAILABLE", "问数模型暂时不可用。", 503,
                                     details={"reason": type(error).__name__})
                if not isinstance(error, _RETRYABLE_TRANSPORT):
                    delay = None
            else:
                status = response.status_code
                if response.is_success:
                    try:
                        result = _decode_completion(response, retain_tool_reasoning=retain_tool_reasoning)
                    except AgentError as error:
                        failure, delay = error, None
                    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
                        failure = AgentError("MODEL_PROTOCOL", "问数模型返回了无法处理的响应。", 502,
                                             details={"reason": "invalid_response"})
                    else:
                        tool_call_count = 1 if "name" in result else len(result.get("calls", []))
                        self._record_attempt(attempt, started, status, "success", tool_call_count=tool_call_count)
                        return result
                else:
                    delay = _retry_delay(response) if status in _RETRYABLE_STATUS else None
                    reason = "retry_after_exceeds_budget" if status in _RETRYABLE_STATUS and delay is None else "http_status"
                    failure = AgentError("MODEL_UNAVAILABLE", "问数模型暂时不可用。", 503,
                                         details={"reason": reason, "http_status": status})

            retry_delay = delay if attempt == 1 else None
            self._record_attempt(attempt, started, status, failure.details["reason"], retry_delay)
            if retry_delay is None:
                failure.details["attempts"] = attempt
                LOGGER.warning("Model request failed: %s, reason=%s, http_status=%s, attempts=%s", failure.code,
                               failure.details["reason"], failure.details.get("http_status"), attempt)
                raise failure from None
            await asyncio.sleep(retry_delay)
