"""Gateway contract tests use fake HTTP responses, never paid/network calls."""

import json
from urllib.error import HTTPError

import pytest

from agent.audit import RunLog
from agent.core import Agent
from agent.errors import ToolError
from agent.llm import GatewayModel
from tests.fakes import DEMO_REQUEST, FakeModel


class Response:
    def __init__(self, value):
        self.raw = json.dumps({"choices": [{"message": {"content": json.dumps(value)}}]}).encode()
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, limit):
        return self.raw[:limit]


def test_gateway_sends_expected_chat_contract_without_tool_authority(monkeypatch):
    seen = []
    def fake(request, timeout):
        seen.append((request, timeout))
        return Response({"candidate_ids": ["c01"]})
    monkeypatch.setattr("agent.llm.urlopen", fake)
    model = GatewayModel("https://example.test/v1", "course-model", "secret")
    assert model.complete_json("rank", {"candidates": []}) == {"candidate_ids": ["c01"]}
    request, timeout = seen[0]
    body = json.loads(request.data)
    assert request.full_url == "https://example.test/v1/chat/completions" and timeout == 30
    assert request.get_header("Authorization") == "Bearer secret"
    assert body["model"] == "course-model" and body["max_tokens"] == 2048
    assert "tools" not in body
    assert [m["role"] for m in body["messages"]] == ["system", "user"]


def test_live_provider_adapter_drives_the_entire_agent_with_mock_http(agent_store, tmp_path, monkeypatch):
    parsed = FakeModel().complete_json("parse", {"user_request": DEMO_REQUEST})
    replies = iter([parsed, {"candidate_ids": ["c01"]}])
    calls = []
    def fake(request, timeout):
        calls.append(json.loads(request.data))
        response = Response(next(replies))
        envelope = json.loads(response.raw)
        envelope["usage"] = {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140}
        response.raw = json.dumps(envelope).encode()
        return response
    monkeypatch.setattr("agent.llm.urlopen", fake)
    model = GatewayModel("https://example.test/v1", "course-model", "test-secret")
    result = Agent(agent_store, model, lambda _: "approve", log_dir=tmp_path / "runs", observer=lambda _: None).run(DEMO_REQUEST)
    assert result.terminal == "DONE" and len(calls) == 1
    rows = [json.loads(line) for line in open(result.log_path, encoding="utf-8")]
    reply = next(row for row in rows if row["event"] == "llm_response_received")
    assert reply["usage"] == {"input": 100, "output": 40, "total": 140}
    assert reply["elapsed_ms"] >= 0 and reply["cost"] is None


@pytest.mark.parametrize("ids", [["c01"], ["c03", "c07"]])
def test_rank_prompt_uses_only_actual_candidate_ids(monkeypatch, ids):
    bodies = []
    def fake(request, timeout):
        bodies.append(json.loads(request.data))
        return Response({"candidate_ids": ids})
    monkeypatch.setattr("agent.llm.urlopen", fake)
    GatewayModel("https://example.test/v1", "course-model", "key").complete_json(
        "rank", {"candidates": [{"id": value} for value in ids]})
    prompt = bodies[0]["messages"][0]["content"]
    assert "Permitted candidate ids: " + json.dumps(ids) in prompt
    assert '"c02"' not in prompt
    assert "Required array length: " + str(len(ids)) in prompt


def test_model_parameter_can_match_newer_chat_models(monkeypatch):
    bodies = []
    def fake(request, timeout):
        bodies.append(json.loads(request.data))
        return Response({"candidate_ids": []})
    monkeypatch.setattr("agent.llm.urlopen", fake)
    GatewayModel("https://example.test/v1", "model", "key", token_parameter="max_completion_tokens").complete_json("rank", {})
    assert "max_completion_tokens" in bodies[0] and "max_tokens" not in bodies[0]


def test_http_failure_does_not_expose_server_body_or_key(monkeypatch):
    def fail(*args, **kwargs):
        raise HTTPError("https://example.test", 401, "key-is-secret", {}, None)
    monkeypatch.setattr("agent.llm.urlopen", fail)
    with pytest.raises(ToolError) as exc:
        GatewayModel("https://example.test/v1", "model", "key-is-secret").complete_json("parse", {})
    assert exc.value.code == "llm_http_error" and "key-is-secret" not in str(exc.value)


def test_invalid_json_and_timeout_are_distinct(monkeypatch):
    response = Response({})
    response.raw = b"not JSON"
    monkeypatch.setattr("agent.llm.urlopen", lambda *a, **k: response)
    model = GatewayModel("https://example.test/v1", "model", "key")
    with pytest.raises(ToolError) as exc:
        model.complete_json("parse", {})
    assert exc.value.code == "bad_llm_json"
    def timeout(*args, **kwargs):
        raise TimeoutError()
    monkeypatch.setattr("agent.llm.urlopen", timeout)
    with pytest.raises(ToolError) as exc:
        model.complete_json("parse", {})
    assert exc.value.code == "llm_timeout"


def test_missing_configuration_is_actionable(monkeypatch):
    monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    with pytest.raises(ToolError, match="README") as exc:
        GatewayModel.from_environment()
    assert exc.value.code == "llm_configuration"


def test_user_selected_gateway_model_is_the_live_default(monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "test-key")
    for name in ("LLM_MODEL", "LLM_BASE_URL", "LLM_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)
    model = GatewayModel.from_environment()
    assert model.model_name == "openai/gpt-oss-120b"
    assert model.endpoint == "https://gateway.bullsai.buffalo.edu/v1/chat/completions"
    assert model.reasoning_effort == "low"


def test_log_redacts_credentials_and_tokens(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_API_KEY", "demo-secret-value")
    log = RunLog(tmp_path)
    log.event("test", "IDLE", request="contains demo-secret-value", approval_token="random-capability",
              nested={"Authorization": "Bearer xyz"})
    text = log.path.read_text()
    assert "demo-secret-value" not in text and "random-capability" not in text and "Bearer xyz" not in text
    assert "[REDACTED]" in text


def test_oversized_reply_is_not_retried_as_a_parse_error(monkeypatch):
    response = Response({})
    response.raw = b"x" * 262145
    monkeypatch.setattr("agent.llm.urlopen", lambda *a, **k: response)
    with pytest.raises(ToolError) as exc:
        GatewayModel("https://example.test/v1", "model", "key").complete_json("parse", {})
    assert exc.value.code == "llm_response_too_large"
