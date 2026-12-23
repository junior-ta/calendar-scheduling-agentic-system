"""Test-only responses. Never imported by the application or demo runner."""

from pathlib import Path

DEMO_REQUEST = (Path(__file__).resolve().parents[1] / "demo" / "request.txt").read_text(encoding="utf-8").strip()


class FakeModel:
    model_name = "unit-test-double"

    def complete_json(self, task, payload):
        if task == "parse":
            return {"status": "ready", "request": {
                "title": "Advisor meeting", "duration_minutes": 60,
                "preferred_start": "2026-11-10T10:00:00-05:00",
                "window": {"start": "2026-11-10T10:00:00-05:00", "end": "2026-11-10T11:00:00-05:00"},
                "priority": "HIGH", "movable": False, "time_flexible": False}}
        return {"candidate_ids": [c["id"] for c in payload["candidates"]]}
