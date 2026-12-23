"""Controller-owned JSONL trace plus a compact final JSON summary."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, is_dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from uuid import uuid4


def jsonable(value):
    if is_dataclass(value) and not isinstance(value, type):
        return jsonable(asdict(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [jsonable(v) for v in value]
    return value


class RunLog:
    def __init__(self, directory: str | Path):
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid4().hex[:10]
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / f"{self.run_id}.jsonl"
        self.summary_path = self.directory / f"{self.run_id}.summary.json"
        self.path.touch(exist_ok=False)
        self.sequence = 0

    def _clean(self, value):
        """Never persist credentials, approval tokens, or known key values."""
        if isinstance(value, dict):
            return {k: "[REDACTED]" if any(term in k.lower() for term in ("token", "api_key", "authorization"))
                    else self._clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._clean(v) for v in value]
        if isinstance(value, str):
            for name in ("GATEWAY_API_KEY", "OPENAI_API_KEY"):
                secret = os.getenv(name)
                if secret:
                    value = value.replace(secret, "[REDACTED]")
        return value

    def event(self, kind: str, state: str, **details) -> None:
        self.sequence += 1
        row = self._clean(jsonable({"run_id": self.run_id, "sequence": self.sequence,
                                   "timestamp": datetime.now(timezone.utc), "state": state,
                                   "event": kind, **details}))
        # Opening/closing per event makes the trace readable during the live run.
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def summary(self, value: dict) -> None:
        self.summary_path.write_text(json.dumps(self._clean(jsonable(value)), indent=2), encoding="utf-8")
