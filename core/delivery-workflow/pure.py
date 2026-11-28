"""Pure helpers behind the delivery CLI: no store access, JSON payload in, JSON-able value out.

Commands: allocate, prepare-sync, summary, snapshot, check-specs.
"""
import sys
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from daily_allocation import allocate_day  # noqa: E402
from git_snapshot import snapshot_repo  # noqa: E402
from spec_checks import check_specs  # noqa: E402
from sync_intent import prepare_sync  # noqa: E402
from work_summary import summarize_work  # noqa: E402

COMMANDS = ("allocate", "prepare-sync", "summary", "snapshot", "check-specs")


def run_pure(command: str, payload: dict) -> object:
    """Run one pure command. Raises ValueError on an unknown command, bad payload or bad input."""
    if command not in COMMANDS:
        raise ValueError(f"unknown pure command: {command}")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    try:
        if command == "snapshot":
            return snapshot_repo(payload["repo_path"])
        if command == "check-specs":
            # Read every key before inspecting git, so a bad payload fails the same way anywhere.
            repo_path, profile, attestations = (payload["repo_path"], payload["profile"],
                                                payload["attestations"])
            return check_specs(profile, snapshot_repo(repo_path), attestations)
        if command == "summary":
            return summarize_work(payload["records"], payload["reporting_timezone"])
        if command == "allocate":
            return allocate_day(payload["daily_budget"], payload["requirement_weights"],
                                payload.get("precision", "0.01"), payload.get("fixed"))
        return prepare_sync(payload["allocation"], payload["remote_snapshot"],
                            payload.get("previous_receipt"))
    except KeyError as exc:
        raise ValueError(f"missing payload key: {exc.args[0]}") from exc
