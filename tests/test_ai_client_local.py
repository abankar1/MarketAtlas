"""Tests for src/ai/client.py — Anthropic vs local (Ollama) payloads. No network."""
import httpx
import pytest

from src.ai import client as client_mod
from src.ai.client import AIClient, LocalModelUnavailable, check_local_model


class _FakeResponse:
    def __init__(self, data, status=200):
        self._data = data
        self.status_code = status
        self.text = str(data)

    def raise_for_status(self):
        if self.status_code >= 400:
            req = httpx.Request("POST", "http://x")
            raise httpx.HTTPStatusError("err", request=req, response=httpx.Response(self.status_code, text=self.text))

    def json(self):
        return self._data


def _reply(text="<json>{}", stop_reason="end_turn"):
    return {
        "content": [{"type": "text", "text": text}],
        "usage": {"input_tokens": 5, "output_tokens": 3},
        "stop_reason": stop_reason,
        "model": "m",
    }


@pytest.fixture
def capture(monkeypatch):
    calls = []
    state = {"reply": _reply(), "raise": None}

    class FakeClient:
        def __init__(self, timeout):
            calls.append({"timeout": timeout})

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json, headers):
            calls[-1].update(url=url, json=json, headers=headers)
            if state["raise"] is not None:
                raise state["raise"]
            return _FakeResponse(state["reply"])

    monkeypatch.setattr(client_mod.httpx, "Client", FakeClient)
    return calls, state


def test_anthropic_payload_unchanged(capture):
    calls, _ = capture
    c = AIClient(api_key="sk-real", model="claude-haiku-4-5")
    assert not c.local and c.label == "claude-haiku-4-5"
    c.complete("SYS", "hi", cacheable_system=True, stop_sequences=["</json>"])
    sent = calls[-1]
    assert sent["url"] == "https://api.anthropic.com/v1/messages"
    assert sent["headers"]["x-api-key"] == "sk-real"
    assert sent["json"]["system"] == [
        {"type": "text", "text": "SYS", "cache_control": {"type": "ephemeral"}}
    ]
    assert "thinking" not in sent["json"]
    assert sent["timeout"] == 30.0


def test_anthropic_requires_key():
    with pytest.raises(ValueError):
        AIClient(api_key="", model="claude-haiku-4-5")


def test_local_payload(capture):
    calls, _ = capture
    c = AIClient(api_key="sk-real", model="qwen3.8:27b", base_url="http://localhost:11434/v1/")
    assert c.local and c.label == "qwen3.8:27b (local)"
    c.complete("SYS", "hi", cacheable_system=True)
    sent = calls[-1]
    assert sent["url"] == "http://localhost:11434/v1/messages"
    assert sent["json"]["system"] == "SYS"                  # plain text, no cache_control
    assert sent["json"]["thinking"] == {"type": "disabled"}
    assert sent["headers"]["x-api-key"] != "sk-real"        # real key never leaves for a local server
    assert sent["timeout"] >= 120


def test_local_needs_no_key():
    assert AIClient(model="qwen3.8:27b", base_url="http://localhost:11434").local


def test_local_stop_sequence_is_reported(capture):
    _, state = capture
    c = AIClient(model="q", base_url="http://localhost:11434")
    # Ollama strips the matched stop sequence but says end_turn.
    state["reply"] = _reply('<json>{"template": null}', "end_turn")
    r = c.complete("S", "u", stop_sequences=["</json>"])
    assert r.stop_reason == "stop_sequence"
    # No stop sequences asked for: leave it alone.
    assert c.complete("S", "u").stop_reason == "end_turn"


def test_anthropic_stop_reason_untouched(capture):
    _, state = capture
    state["reply"] = _reply("<json>{}", "end_turn")
    r = AIClient(api_key="k").complete("S", "u", stop_sequences=["</json>"])
    assert r.stop_reason == "end_turn"


def test_local_connect_error_says_start_ollama(capture):
    _, state = capture
    state["raise"] = httpx.ConnectError("refused")
    with pytest.raises(LocalModelUnavailable, match="Start Ollama"):
        AIClient(model="q", base_url="http://localhost:11434").complete("S", "u")


class _RouterClient:
    """Stands in for AIClient in route(); `local` decides the bare-JSON fallback."""
    model = "m"

    def __init__(self, text, local):
        self.text, self.local = text, local

    def complete(self, **kw):
        return client_mod.AIResponse(self.text, 1, 1, 0, 0, "stop_sequence", "m")


def test_router_accepts_bare_json_from_local_model():
    from src.ai.intent_router import RoutedTemplate, RoutingMiss, route
    from src.ai.nl_to_sql import GenerationError

    # Seen from qwen on questions no template covers: no opening <json> tag.
    assert isinstance(route(_RouterClient('{"template": null}', local=True), "q"), RoutingMiss)
    hit = route(_RouterClient('{"template": "sector_count_by_index", "params": {"index": "dow30"}}',
                              local=True), "q")
    assert isinstance(hit, RoutedTemplate) and hit.params == {"index": "dow30"}
    assert isinstance(route(_RouterClient('<json>{"template": null}', local=True), "q"), RoutingMiss)
    # Claude's output must keep the tags, as before.
    with pytest.raises(GenerationError, match="no <json> block"):
        route(_RouterClient('{"template": null}', local=False), "q")
    with pytest.raises(GenerationError):
        route(_RouterClient("Sorry, I can't help with that.", local=True), "q")


def test_check_local_model(monkeypatch):
    def fake_get(url, timeout):
        assert url == "http://localhost:11434/api/tags"
        return _FakeResponse({"models": [{"name": "qwen3.8:27b"}, {"name": "nomic-embed-text:latest"}]})

    monkeypatch.setattr(client_mod.httpx, "get", fake_get)
    assert check_local_model("http://localhost:11434/", "qwen3.8:27b") is None
    assert check_local_model("http://localhost:11434", "nomic-embed-text") is None
    assert "ollama pull llama9" in check_local_model("http://localhost:11434", "llama9")

    def down(url, timeout):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(client_mod.httpx, "get", down)
    assert "isn't running" in check_local_model("http://localhost:11434", "qwen3.8:27b")
