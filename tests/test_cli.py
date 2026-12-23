"""CLI checks use test-only model injection; the application has no fake mode."""

import json
import os
from pathlib import Path

import pytest

import run_agent
from tests.fakes import DEMO_REQUEST, FakeModel


def invoke(store, tmp_path, monkeypatch, *arguments, replies=(), fake_model=True):
    monkeypatch.setattr(run_agent, "ENV_FILE", tmp_path / ".env")
    if fake_model:
        monkeypatch.setattr(run_agent.GatewayModel, "from_environment", classmethod(lambda cls: FakeModel()))
    answers = iter(replies)
    def answer(_prompt):
        try:
            return next(answers)
        except StopIteration:
            raise EOFError()
    monkeypatch.setattr("builtins.input", answer)
    return run_agent.main(["--data-dir", str(store.data_dir), "--log-dir", str(tmp_path / "runs"), *arguments])


def test_cli_input_approval_result_and_log(agent_store, tmp_path, monkeypatch, capsys):
    before = agent_store.source_path.read_bytes()
    assert invoke(agent_store, tmp_path, monkeypatch, replies=(DEMO_REQUEST, "yes")) == 0
    output = capsys.readouterr().out
    assert "RESULT: DONE" in output and "[EVALUATE_MOVE]" in output
    assert agent_store.copy_path.exists() and agent_store.source_path.read_bytes() == before
    logs = list((tmp_path / "runs").glob("*.jsonl"))
    assert len(logs) == 1 and json.loads(logs[0].read_text().splitlines()[-1])["terminal"] == "DONE"
    assert invoke(agent_store, tmp_path, monkeypatch, "--show-log") == 0
    assert "apply_change" in capsys.readouterr().out


def test_demo_reset_preserves_original_policy_and_logs(agent_store, tmp_path, monkeypatch):
    assert invoke(agent_store, tmp_path, monkeypatch, "--demo", replies=("yes",)) == 0
    before = agent_store.source_path.read_bytes(), agent_store.policy_path.read_bytes()
    assert invoke(agent_store, tmp_path, monkeypatch, "--reset-demo") == 0
    assert not agent_store.copy_path.exists()
    assert (agent_store.source_path.read_bytes(), agent_store.policy_path.read_bytes()) == before
    assert list((tmp_path / "runs").glob("*.jsonl"))


def test_eof_is_not_approval(agent_store, tmp_path, monkeypatch):
    assert invoke(agent_store, tmp_path, monkeypatch, "--demo") == 2
    assert not agent_store.copy_path.exists()


def test_missing_key_never_calls_network(agent_store, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GATEWAY_API_KEY", "")
    assert invoke(agent_store, tmp_path, monkeypatch, "--demo", fake_model=False) == 2
    assert "llm_configuration" in capsys.readouterr().out
    assert not agent_store.copy_path.exists()


@pytest.mark.parametrize("shell_model", [None, "shell-takes-precedence"])
def test_env_loads_from_project_path_and_respects_shell(agent_store, tmp_path, monkeypatch, shell_model):
    # Track both environment names so teardown restores any original values,
    # even though load_dotenv itself writes to os.environ directly.
    for name in ("GATEWAY_API_KEY", "LLM_MODEL"):
        monkeypatch.setenv(name, "tracked-test-value")
        monkeypatch.delenv(name)
    if shell_model:
        monkeypatch.setenv("LLM_MODEL", shell_model)
    (tmp_path / ".env").write_text("GATEWAY_API_KEY=file-test-key\nLLM_MODEL=file-test-model\n", encoding="utf-8")
    seen = []
    def configured(cls):
        seen.append((os.getenv("GATEWAY_API_KEY"), os.getenv("LLM_MODEL")))
        return FakeModel()
    monkeypatch.setattr(run_agent.GatewayModel, "from_environment", classmethod(configured))
    elsewhere = tmp_path / "another-directory"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert invoke(agent_store, tmp_path, monkeypatch, "--demo", replies=("cancel",), fake_model=False) == 2
    assert seen == [("file-test-key", shell_model or "file-test-model")]


def test_no_runtime_offline_option():
    with pytest.raises(SystemExit) as failure:
        run_agent.main(["--mode", "offline"])
    assert failure.value.code == 2


def summaries(tmp_path):
    # Run ids contain random suffixes, so two runs within one second must be
    # ordered by write time rather than lexicographically by their ids.
    paths = sorted((tmp_path / "runs").glob("*.summary.json"), key=lambda path: path.stat().st_mtime_ns)
    return [json.loads(path.read_text()) for path in paths]


def test_session_continues_after_denial_with_fresh_budgets(agent_store, tmp_path, monkeypatch, capsys):
    assert invoke(agent_store, tmp_path, monkeypatch,
                  replies=(DEMO_REQUEST, "no", DEMO_REQUEST, "yes", "exit")) == 0
    results = summaries(tmp_path)
    assert [r["terminal"] for r in results] == ["ABSTAIN", "DONE"]
    assert [r["counters"]["human_denials"] for r in results] == [1, 0]
    assert [r["counters"]["candidate_attempts"] for r in results] == [1, 1]
    assert results[0]["run_id"] != results[1]["run_id"]
    assert "Ready for another request" in capsys.readouterr().out


def test_next_request_sees_previous_committed_calendar(agent_store, tmp_path, monkeypatch):
    initial_count = len(agent_store.load().events)
    assert invoke(agent_store, tmp_path, monkeypatch,
                  replies=(DEMO_REQUEST, "yes", DEMO_REQUEST, "quit")) == 0
    results = summaries(tmp_path)
    # The second request conflicts with the newly booked immovable advisor
    # meeting. It cannot book over the previous request's approved change.
    assert [r["terminal"] for r in results] == ["DONE", "ABSTAIN"]
    assert results[1]["counters"]["candidate_attempts"] == 0
    assert len(agent_store.load().events) == initial_count + 1


def test_session_continues_after_parse_failure(agent_store, tmp_path, monkeypatch):
    class RecoveringModel(FakeModel):
        def __init__(self):
            self.calls = 0
        def complete_json(self, task, payload):
            if task == "parse":
                self.calls += 1
                if self.calls <= 3:
                    return {}
            return super().complete_json(task, payload)
    model = RecoveringModel()
    monkeypatch.setattr(run_agent.GatewayModel, "from_environment", classmethod(lambda cls: model))
    assert invoke(agent_store, tmp_path, monkeypatch, fake_model=False,
                  replies=("first request", DEMO_REQUEST, "yes", "exit")) == 0
    results = summaries(tmp_path)
    assert [r["terminal"] for r in results] == ["PARSE_FAILED", "DONE"]
    assert [r["counters"]["parse_retries"] for r in results] == [2, 0]
    assert [r["counters"]["llm_calls"] for r in results] == [3, 1]


def test_explicit_request_is_still_one_shot(agent_store, tmp_path, monkeypatch, capsys):
    assert invoke(agent_store, tmp_path, monkeypatch, "--request", DEMO_REQUEST, replies=("yes",)) == 0
    assert len(summaries(tmp_path)) == 1
    assert "Ready for another request" not in capsys.readouterr().out


@pytest.mark.parametrize("command", ["exit", " QUIT "])
def test_exit_and_quit_do_not_create_runs(agent_store, tmp_path, monkeypatch, command):
    assert invoke(agent_store, tmp_path, monkeypatch, replies=("", "  ", command)) == 0
    assert not (tmp_path / "runs").exists()
    assert not agent_store.copy_path.exists()


def test_approval_eof_ends_session_without_another_reader(agent_store, tmp_path, monkeypatch, capsys):
    assert invoke(agent_store, tmp_path, monkeypatch, replies=(DEMO_REQUEST,)) == 0
    assert [r["terminal"] for r in summaries(tmp_path)] == ["ABSTAIN"]
    assert "Ready for another request" not in capsys.readouterr().out
    assert not agent_store.copy_path.exists()


def test_timed_out_approval_closes_session(agent_store, tmp_path, monkeypatch, capsys):
    def timed_out(_proposal, *, session_closed):
        session_closed.set()
        return "cancel"
    monkeypatch.setattr(run_agent, "human_approval", timed_out)
    assert invoke(agent_store, tmp_path, monkeypatch, replies=(DEMO_REQUEST, "unread next request")) == 0
    assert len(summaries(tmp_path)) == 1
    assert "Ready for another request" not in capsys.readouterr().out


def test_timeout_marks_input_session_closed(monkeypatch):
    import threading
    from types import SimpleNamespace
    class ExpiredQueue:
        def put(self, value):
            pass
        def get(self, timeout):
            raise run_agent.queue.Empty()
    monkeypatch.setattr(run_agent.queue, "Queue", lambda **kwargs: ExpiredQueue())
    # Simulate an input reader that has not replied, without leaving a real
    # background thread reading pytest's stdin after this test finishes.
    monkeypatch.setattr(run_agent.threading, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    closed = threading.Event()
    assert run_agent.human_approval(None, session_closed=closed) == "cancel"
    assert closed.is_set()
