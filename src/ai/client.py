"""
Thin client for the Anthropic Messages API. Reused across all AI features.

Given a base_url other than Anthropic's, it talks to a local model server
that speaks the same API instead (Ollama serves it at /v1/messages), so the
everyday Ask AI steps can run on a local model with no Anthropic calls.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import httpx

from src.ai import local_server


ANTHROPIC_BASE_URL = "https://api.anthropic.com"
ANTHROPIC_URL = f"{ANTHROPIC_BASE_URL}/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"

DEFAULT_LOCAL_URL = "http://localhost:11434"
LOCAL_TIMEOUT_S = 120.0
# Local servers ignore the key, and the real Anthropic key is never sent to them.
_LOCAL_KEY = "local"


@dataclass
class AIResponse:
    text: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    stop_reason: str
    model: str


class AIClientError(Exception):
    """Raised on API failures."""


class LocalModelUnavailable(AIClientError):
    """The local model server could not be reached (not started?)."""


def normalise_base_url(base_url: str | None) -> str:
    """'http://localhost:11434/v1/' -> 'http://localhost:11434'."""
    base = (base_url or ANTHROPIC_BASE_URL).strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return base


class AIClient:
    """
    Synchronous Anthropic Messages API client.

    Supports prompt caching via cache_control on system blocks.
    Use cacheable_system=True when the system prompt is large and reused
    across many calls (e.g., NL-to-SQL schema + examples).

    Local mode (any base_url other than Anthropic's):
      - the system prompt is sent as plain text: local servers don't take
        cache_control and reuse a matching prompt prefix on their own;
      - thinking is turned off: these are single-shot steps with tight
        output limits, and with thinking on Ollama can return a thinking
        block and no text at all;
      - a placeholder key and a longer timeout (a cold model takes a while
        to load);
      - Ollama strips a matched stop sequence but reports "end_turn", so the
        reply is reported as "stop_sequence" and callers re-append the tag
        exactly as they do for Anthropic.
    """

    def __init__(
        self,
        api_key: str = "",
        model: str = "claude-haiku-4-5",
        timeout: float = 30.0,
        base_url: str | None = None,
    ):
        base = normalise_base_url(base_url)
        self.base_url = base
        self.local = base != ANTHROPIC_BASE_URL
        if not self.local and not api_key:
            raise ValueError("anthropic_api_key is required")
        self.api_key = _LOCAL_KEY if self.local else api_key
        self.model = model
        self.timeout = max(timeout, LOCAL_TIMEOUT_S) if self.local else timeout
        self.url = f"{base}/v1/messages"

    @property
    def label(self) -> str:
        """Model name for captions: 'qwen3.8:27b (local)' or the Claude id."""
        return f"{self.model} (local)" if self.local else self.model

    def complete(
        self,
        system: str,
        user: str,
        max_tokens: int = 1024,
        stop_sequences: Optional[list[str]] = None,
        temperature: float = 0.0,
        cacheable_system: bool = False,
    ) -> AIResponse:
        """
        Single-turn completion.

        If cacheable_system is True, the system prompt is marked with
        cache_control={"type": "ephemeral"} so Anthropic caches it and
        subsequent identical calls within ~5 minutes pay reduced cost
        on the cached portion. Ignored in local mode.
        """
        if cacheable_system and not self.local:
            system_payload: Any = [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        else:
            system_payload = system

        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system_payload,
            "messages": [{"role": "user", "content": user}],
            "temperature": temperature,
        }
        if stop_sequences:
            payload["stop_sequences"] = stop_sequences
        if self.local:
            payload["thinking"] = {"type": "disabled"}

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }

        data = self._post(payload, headers)

        text = "".join(
            block["text"] for block in data["content"] if block["type"] == "text"
        )
        usage = data.get("usage", {})
        stop_reason = data.get("stop_reason", "") or ""
        if (
            self.local
            and stop_sequences
            and stop_reason == "end_turn"
            and not any(s in text for s in stop_sequences)
        ):
            stop_reason = "stop_sequence"
        return AIResponse(
            text=text,
            input_tokens=usage.get("input_tokens", 0) or 0,
            output_tokens=usage.get("output_tokens", 0) or 0,
            cache_read_tokens=usage.get("cache_read_input_tokens", 0) or 0,
            cache_creation_tokens=usage.get("cache_creation_input_tokens", 0) or 0,
            stop_reason=stop_reason,
            model=data.get("model", self.model),
        )

    def _post(self, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        """POST to the Messages endpoint. A local server that isn't running is
        started once (see local_server) and the request sent again."""
        who = "Local model server" if self.local else "Anthropic API"
        for attempt in (1, 2):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    r = client.post(self.url, json=payload, headers=headers)
                    r.raise_for_status()
                    return r.json()
            except httpx.HTTPStatusError as e:
                raise AIClientError(
                    f"{who} returned {e.response.status_code}: "
                    f"{e.response.text[:500]}"
                ) from e
            except httpx.ConnectError as e:
                if not self.local:
                    raise AIClientError(f"{who} request failed: {e}") from e
                problem = local_server.ensure_running(self.base_url) if attempt == 1 else None
                if attempt == 1 and problem is None:
                    continue
                raise LocalModelUnavailable(
                    problem
                    or f"Can't reach the local model server at {self.base_url}. "
                    "Start Ollama (`ollama serve`) and try again."
                ) from e
            except httpx.TimeoutException as e:
                raise AIClientError(
                    f"{who} timed out after {self.timeout:.0f}s"
                    + (" (the model may still be loading; try again)." if self.local else ".")
                ) from e
            except httpx.RequestError as e:
                raise AIClientError(f"{who} request failed: {e}") from e
        raise AssertionError("unreachable")


def check_local_model(base_url: str, model: str, timeout: float = 2.0) -> str | None:
    """
    None if `model` looks usable, otherwise a short message saying what to do.

    With the server up, asks it (/api/tags). With it down, that's fine when it
    can be started on first use (local URL, Ollama installed): the model is
    then looked up on disk, and nothing is started here.
    """
    base = normalise_base_url(base_url)
    try:
        r = httpx.get(f"{base}/api/tags", timeout=timeout)
        r.raise_for_status()
        names = {m.get("name") for m in r.json().get("models", [])}
    except httpx.ConnectError:
        if local_server.can_start(base):
            if local_server.model_downloaded(model) is False:
                return (
                    f"The local model `{model}` isn't downloaded. "
                    f"Run `ollama serve`, then `ollama pull {model}` in another terminal."
                )
            return None
        return (
            f"The local model server isn't running at {base}. "
            "Start Ollama (`ollama serve`) and reload."
        )
    except (httpx.HTTPError, ValueError) as e:
        return f"Couldn't check the local model server at {base}: {e}"
    wanted = {model, f"{model}:latest"} if ":" not in model else {model}
    if not names & wanted:
        return f"The local model `{model}` isn't downloaded. Run `ollama pull {model}`."
    return None
