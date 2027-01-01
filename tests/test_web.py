"""Exercise the browser boundary around the real scheduler and working copy."""

from io import BytesIO
import json
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

pytest.importorskip("fastapi", reason="Install requirements-web.txt for browser API tests")
pytest.importorskip("httpx", reason="Install requirements-web.txt for browser API tests")
from fastapi.testclient import TestClient

from agent.errors import ToolError
from agent.llm import BULLSAI_BASE_URL, BULLSAI_MODEL_ID
from calendar_web.app import create_app
from tests.fakes import DEMO_REQUEST, FakeModel

ORIGIN = "http://127.0.0.1:8000"


def app_for(store, tmp_path, **options):
    options.setdefault("model_factory", FakeModel)
    return create_app(data_dir=store.data_dir, log_dir=tmp_path / "logs", **options)


@pytest.fixture
def client(agent_store, tmp_path):
    with TestClient(app_for(agent_store, tmp_path), base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        yield client


def await_phase(client, route, phase):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        response = client.get(route)
        assert response.status_code == 200
        run = response.json()
        if run["phase"] == phase or run["phase"] == "complete":
            assert run["phase"] == phase, run
            return run
        sleep(.01)
    pytest.fail(f"Run did not reach the {phase} phase")


def start(client):
    response = client.post("/api/requests", json={"text": DEMO_REQUEST})
    assert response.status_code == 202
    return "/api/requests/" + response.json()["id"]


def test_preview_then_approve_writes_once_to_working_copy(client, agent_store):
    original = agent_store.source_path.read_bytes()
    initial = client.get("/api/calendar").json()
    route = start(client)
    review = await_phase(client, route, "review")
    assert review["expires_at"]
    preview = review["preview"]
    assert preview["before"] == initial["events"]
    assert preview["added"]["title"] == "Advisor meeting"
    assert preview["moved"]["from"]["start"] == "2026-11-10T10:00:00-05:00"
    assert preview["moved"]["to"]["start"] == "2026-11-10T11:00:00-05:00"
    assert {event["id"] for event in preview["after"]} == {
        *[event["id"] for event in preview["before"]], preview["added"]["id"]}
    assert not agent_store.copy_path.exists()
    assert client.get("/api/calendar").json() == initial
    assert client.post("/api/requests", json={"text": DEMO_REQUEST}).status_code == 409
    assert client.post(route + "/decision", json={"decision": "approve", "plan": {}}).status_code == 422
    assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 202
    assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 409
    saved = await_phase(client, route, "complete")
    assert saved["calendar_changed"] and saved["terminal"] == "DONE"
    assert agent_store.copy_path.exists()
    assert agent_store.source_path.read_bytes() == original
    actual = client.get("/api/calendar").json()["events"]
    assert {event["id"]: event for event in actual} == {event["id"]: event for event in preview["after"]}


def test_cancel_keeps_calendar_unchanged(client, agent_store):
    route = start(client)
    await_phase(client, route, "review")
    assert client.post(route + "/decision", json={"decision": "cancel"}).status_code == 202
    assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 409
    result = await_phase(client, route, "complete")
    assert result["terminal"] == "ABSTAIN" and not result["calendar_changed"]
    assert "Cancelled" in result["message"]
    assert not agent_store.copy_path.exists()


def test_stale_review_does_not_overwrite_new_snapshot(client, agent_store):
    route = start(client)
    await_phase(client, route, "review")
    changed = agent_store.source_path.read_bytes().replace(b'"Research meeting"', b'"Research sync"')
    agent_store.copy_path.write_bytes(changed)
    assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 202
    result = await_phase(client, route, "complete")
    assert result["error_code"] == "stale_approval" and not result["calendar_changed"]
    assert agent_store.copy_path.read_bytes() == changed


def test_expired_review_cannot_be_approved(agent_store, tmp_path):
    app = app_for(agent_store, tmp_path, review_seconds=.15)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        route = start(client)
        result = await_phase(client, route, "complete")
        assert result["error_code"] == "review_expired"
        assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 409
        assert not agent_store.copy_path.exists()


def test_restart_discards_pending_review(agent_store, tmp_path):
    options = {"base_url": ORIGIN, "headers": {"Origin": ORIGIN}}
    with TestClient(app_for(agent_store, tmp_path), **options) as client:
        route = start(client)
        await_phase(client, route, "review")
    with TestClient(app_for(agent_store, tmp_path), **options) as client:
        assert client.get(route).status_code == 404
        assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 404
    assert not agent_store.copy_path.exists()


def test_rejects_cross_site_writes_and_unexpected_host(client):
    assert client.get("/api/calendar", headers={"Host": "example.test:8000"}).status_code == 403
    assert client.post("/api/requests", json={"text": DEMO_REQUEST},
                       headers={"Origin": "http://example.test"}).status_code == 403
    assert client.post("/api/requests", data={"text": DEMO_REQUEST}).status_code == 403
    route = start(client)
    await_phase(client, route, "review")
    assert client.post(route + "/decision", json={"decision": "approve"},
                       headers={"Origin": "null"}).status_code == 403


def test_model_connection_failure_ends_run_without_review(agent_store, tmp_path):
    def unavailable():
        raise ToolError("Could not reach the local model endpoint.", code="local_connection")

    app = app_for(agent_store, tmp_path, model_factory=unavailable, health_check=unavailable)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        assert client.get("/api/health").json()["available"] is False
        result = await_phase(client, start(client), "complete")
        assert result["error_code"] == "local_connection" and result["preview"] is None
    assert not agent_store.copy_path.exists()


@pytest.mark.parametrize(("reply", "terminal"), [
    ({"status": "incomplete", "missing": ["duration"]}, "DETAILS_INCOMPLETE"),
    ({"status": "ready", "request": {
        "title": "Advisor meeting", "duration_minutes": 60,
        "preferred_start": "2026-11-10T12:00:00-05:00",
        "window": {"start": "2026-11-10T12:00:00-05:00", "end": "2026-11-10T13:00:00-05:00"},
        "priority": "HIGH", "movable": False, "time_flexible": False,
    }}, "ABSTAIN"),
])
def test_requests_without_proposals_finish_without_review(agent_store, tmp_path, reply, terminal):
    class Model(FakeModel):
        def complete_json(self, task, payload):
            assert task == "parse"
            return reply

    with TestClient(app_for(agent_store, tmp_path, model_factory=Model),
                    base_url=ORIGIN, headers={"Origin": ORIGIN}) as client:
        result = await_phase(client, start(client), "complete")
        assert result["terminal"] == terminal and result["preview"] is None
        assert not result["calendar_changed"]
    assert not agent_store.copy_path.exists()


@pytest.mark.parametrize("model_id", [None, "openai/test-model"])
def test_cloud_selection_uses_bullsai_and_preserves_approval(client, agent_store, tmp_path, monkeypatch, model_id):
    calls = []
    secret = "example-cloud-key"

    def cloud_open(request, *, timeout):
        assert request.full_url == BULLSAI_BASE_URL + "/chat/completions"
        assert request.get_header("Authorization") == f"Bearer {secret}"
        body = json.loads(request.data)
        assert body["model"] == (model_id or BULLSAI_MODEL_ID)
        assert secret not in request.data.decode()
        calls.append(body)
        parsed = FakeModel().complete_json("parse", {})
        return BytesIO(json.dumps({"choices": [{"message": {"content": json.dumps(parsed)}}]}).encode())

    monkeypatch.setattr("agent.llm.build_opener", lambda *_: SimpleNamespace(open=cloud_open))
    model = {"provider": "bullsai", "api_key": secret}
    if model_id:
        model["model_id"] = model_id
    response = client.post("/api/requests", json={"text": DEMO_REQUEST, "model": model})
    assert response.status_code == 202
    route = "/api/requests/" + response.json()["id"]
    review = await_phase(client, route, "review")
    assert calls and review["provider"] == "bullsai" and review["preview"]["moved"]
    assert not agent_store.copy_path.exists()
    assert client.post(route + "/decision", json={"decision": "approve"}).status_code == 202
    result = await_phase(client, route, "complete")
    assert result["calendar_changed"] and secret not in json.dumps(result)
    assert all(secret not in path.read_text(encoding="utf-8") for path in (tmp_path / "logs").iterdir())


def test_cloud_auth_error_has_no_local_fallback(client, agent_store, monkeypatch):
    secret = "example-bad-cloud-key"

    def cloud_open(request, *, timeout):
        raise HTTPError(request.full_url, 401, "Unauthorized", {}, BytesIO(secret.encode()))

    monkeypatch.setattr("agent.llm.build_opener", lambda *_: SimpleNamespace(open=cloud_open))
    response = client.post("/api/requests", json={"text": DEMO_REQUEST,
                           "model": {"provider": "bullsai", "api_key": secret}})
    assert response.status_code == 202
    result = await_phase(client, "/api/requests/" + response.json()["id"], "complete")
    assert result["error_code"] == "llm_http_error" and "401" in result["message"]
    assert result["preview"] is None and not agent_store.copy_path.exists()
    assert secret not in json.dumps(result)


@pytest.mark.parametrize("model", [
    {"provider": "bullsai"},
    {"provider": "bullsai", "api_key": "test secret bad whitespace"},
    {"provider": "bullsai", "api_key": "test-secret", "base_url": "https://custom.example/v1"},
    {"provider": "local", "api_key": "test-secret"},
    {"provider": "unrecognized", "api_key": "test-secret"},
])
def test_invalid_model_selection_keeps_credentials_out_of_error(client, model):
    response = client.post("/api/requests", json={"text": DEMO_REQUEST, "model": model})
    assert response.status_code == 422
    assert response.json() == {"message": "Check the request and model settings."}
