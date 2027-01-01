"""Mock only the local adapter transport; exercise the actual JSON envelope."""

from io import BytesIO
import json
from urllib.error import HTTPError, URLError

import pytest

from agent.errors import ToolError
from agent.local_model import LocalEndpoint
from tests.fakes import DEMO_REQUEST, FakeModel


def response(value):
    return BytesIO(json.dumps(value).encode())


def test_discovery_and_completions_use_local_endpoint(monkeypatch):
    endpoint = LocalEndpoint("http://127.0.0.1:1234/v1/", timeout=12)
    payload = {"user_request": DEMO_REQUEST}
    parsed = FakeModel().complete_json("parse", payload)

    def open_response(request, *, timeout):
        if request.get_method() == "GET":
            assert request.full_url == "http://127.0.0.1:1234/v1/models" and timeout == 3
            return response({"data": [{"id": "local-test"}]})
        assert request.full_url == "http://127.0.0.1:1234/v1/chat/completions" and timeout == 12
        assert not request.has_header("Authorization")
        body = json.loads(request.data)
        assert body["model"] == "local-test"
        assert json.loads(body["messages"][1]["content"]) == payload
        return response({"choices": [{"message": {"content": json.dumps(parsed)}}]})

    monkeypatch.setattr(endpoint.opener, "open", open_response)
    assert endpoint.create_model().complete_json("parse", payload) == parsed


def test_multiple_models_require_configured_id(monkeypatch):
    endpoint = LocalEndpoint("http://localhost:11434/v1")
    monkeypatch.setattr(endpoint.opener, "open",
                        lambda *_a, **_kw: response({"data": [{"id": "a"}, {"id": "b"}]}))
    with pytest.raises(ToolError) as raised:
        endpoint.create_model()
    assert raised.value.code == "local_model_selection"
    endpoint.model = "b"
    assert endpoint.select_model() == "b"
    assert endpoint.create_model().model_name == "b"


@pytest.mark.parametrize(("failure", "code"), [
    (URLError("transport details"), "local_connection"),
    (URLError(TimeoutError()), "local_timeout"),
    (HTTPError("http://localhost/v1", 307, "redirect", {}, BytesIO(b"body")), "local_http_error"),
])
def test_local_transport_errors_are_sanitized(monkeypatch, failure, code):
    endpoint = LocalEndpoint("http://localhost/v1", "local-test")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(endpoint.opener, "open", fail)
    with pytest.raises(ToolError) as raised:
        endpoint.create_model().complete_json("parse", {})
    assert raised.value.code == code
    assert "transport details" not in str(raised.value)


@pytest.mark.parametrize("envelope", [{}, {"choices": [{"message": {"content": "[1]"}}]}])
def test_bad_completion_has_stable_error(monkeypatch, envelope):
    endpoint = LocalEndpoint("http://localhost/v1", "local-test")
    monkeypatch.setattr(endpoint.opener, "open", lambda *_a, **_kw: response(envelope))
    with pytest.raises(ToolError) as raised:
        endpoint.create_model().complete_json("parse", {})
    assert raised.value.code == "bad_llm_json"


@pytest.mark.parametrize("url", ["http://192.168.1.20/v1", "http://localhost.example/v1",
                                 "http://localhost:bogus/v1", "https://user:secret@localhost/v1"])
def test_invalid_and_nonloopback_http_urls_are_rejected(url):
    with pytest.raises(ToolError) as raised:
        LocalEndpoint(url, "local-test")
    assert raised.value.code == "local_configuration"
