"""Interactive entry point. Run --help or read README.md before the class demo."""

from __future__ import annotations

import argparse
import json
import os
import queue
import threading
from pathlib import Path

from dotenv import load_dotenv

from agent.core import Agent
from agent.errors import ToolError
from agent.guardrails import resolve_data_path
from agent.llm import GatewayModel
from agent.tools import CalendarStore

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"


def human_approval(_proposal, *, session_closed: threading.Event | None = None) -> str:
    """Fail closed on EOF, invalid input, or the ten-minute review timeout."""
    replies: queue.Queue = queue.Queue(maxsize=1)

    def read_reply():
        try:
            replies.put(input("Approve this exact proposal? [yes / no / cancel]: ").strip().lower())
        except EOFError:
            replies.put(None)

    # A daemon input thread lets the process terminate when the deadline passes.
    threading.Thread(target=read_reply, daemon=True).start()
    try:
        reply = replies.get(timeout=600)
    except queue.Empty:
        print("\nApproval timed out.")
        # The daemon input reader is still waiting. End this session rather
        # than let it compete with the next request prompt for stdin.
        if session_closed is not None:
            session_closed.set()
        return "cancel"
    except KeyboardInterrupt:
        if session_closed is not None:
            session_closed.set()
        return "cancel"
    if reply is None:
        if session_closed is not None:
            session_closed.set()
        return "cancel"
    return {"yes": "approve", "no": "reject", "cancel": "cancel"}.get(reply, "cancel")


def reset_demo(store: CalendarStore) -> None:
    """Delete only the generated working copy; never rewrite source or policy."""
    store._check_paths()
    lock = resolve_data_path(store.data_dir, store.copy_name + ".lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except OSError:
        raise ToolError("Cannot reset while the calendar is locked. Do not remove an active writer's lock.", code="write_locked") from None
    try:
        os.close(fd)
        store.copy_path.unlink(missing_ok=True)
    finally:
        lock.unlink(missing_ok=True)


def show_latest_log(directory: Path) -> None:
    logs = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime_ns)
    if not logs:
        print("No run log yet. Run the agent first.")
        return
    path = logs[-1]
    print(f"LOG: {path}\n")
    for line in path.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        details = {k: v for k, v in row.items() if k not in ("run_id", "timestamp", "sequence", "state", "event")}
        print(f"{row['sequence']:02d} {row['state']} | {row['event']} | {json.dumps(details, sort_keys=True)}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Interactive calendar agent: bounded requests, exact approval and separate run logs.")
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--request", help="Run one request; omit for a session that continues until exit/quit")
    inputs.add_argument("--demo", action="store_true", help="Use the single documented relocation request")
    inputs.add_argument("--reset-demo", action="store_true", help="Remove only the generated calendar copy, then exit")
    inputs.add_argument("--show-log", action="store_true", help="Print the latest JSONL run trace, then exit")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data", help="Trusted synthetic data root")
    parser.add_argument("--log-dir", type=Path, default=ROOT / "runs", help="Controller-owned run logs")
    args = parser.parse_args(argv)
    try:
        # Resolve .env against this file, not the terminal's current directory.
        # Shell-provided settings retain precedence over values in the file.
        load_dotenv(ENV_FILE, override=False)
        if args.show_log:
            show_latest_log(args.log_dir)
            return 0
        store = CalendarStore(args.data_dir)
        if args.reset_demo:
            reset_demo(store)
            print("Demo reset: working copy removed. Original calendar, policy and logs preserved.")
            return 0
        model = GatewayModel.from_environment()
        print(f"BULLSAI MODEL: {model.model_name}")
        request = (ROOT / "demo" / "request.txt").read_text(encoding="utf-8").strip() if args.demo else args.request
        interactive = request is None
        session_closed = threading.Event()
        if interactive:
            print("Enter a scheduling request. Type exit or quit to close the session.")
        while True:
            if interactive:
                try:
                    request = input("Scheduling request: ")
                except (EOFError, KeyboardInterrupt):
                    print("\nSession closed.")
                    return 0
                if request.strip().lower() in ("exit", "quit"):
                    print("Session closed.")
                    return 0
                if not request.strip():
                    continue
            print(f"REQUEST: {request!r}\n")
            # A session retains the calendar, not the authority/budgets of an
            # earlier request. Every request receives a NEW Agent/FSM and log.
            result = Agent(store, model,
                           lambda proposal: human_approval(proposal, session_closed=session_closed),
                           log_dir=args.log_dir).run(request)
            print(f"\nRESULT: {result.terminal}\n{result.message}")
            print(f"Calendar copy changed: {result.calendar_changed}")
            print(f"Counters: {json.dumps(result.counters)}")
            if result.calendar_changed:
                print(f"Calendar copy: {store.copy_path}")
            print(f"Log: {result.log_path}\nSummary: {result.summary_path}")
            if result.error_code:
                print(f"Error code: {result.error_code}")
            if not interactive:
                return 0 if result.terminal == "DONE" else 2
            if session_closed.is_set() or result.error_code == "interrupted":
                print("Session closed.")
                return 0
            print("\nReady for another request. Type exit or quit to close the session.\n")
    except (ToolError, OSError) as exc:
        code = exc.code if isinstance(exc, ToolError) else "file_error"
        print(f"ERROR [{code}]: {exc}")
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\nCancelled.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
