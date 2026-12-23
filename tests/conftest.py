"""Shared synthetic fixtures for the current agent and CLI tests."""
import shutil
from pathlib import Path
import pytest
from agent.tools import CalendarStore

ROOT = Path(__file__).resolve().parents[1]

@pytest.fixture
def agent_store(tmp_path):
    destination = tmp_path / "data"
    destination.mkdir()
    for name in ("calendar.json", "policy.json"):
        shutil.copy2(ROOT / "data" / name, destination / name)
    return CalendarStore(destination)
