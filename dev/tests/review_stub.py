"""A throwaway adapters root with one stub reviewer host, for the self-apply review gate tests.

The stub is found through the real registry and started as a real process. `behave(code)` sets what
the process does; the code sees `base`, `head` (from the prompt) and `say(obj_or_text, **result)`.
"""

from __future__ import annotations

import json
from pathlib import Path

RUNNER = '''
import json, sys
from pathlib import Path
from core.runner.port import RunnerResult
HERE = Path(__file__).resolve().parent

class Stub:
    host = "stubhost"
    READ_ONLY

    def build_argv(self, request, binary=None):
        with open(HERE / "launches.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "prompt": request.prompt, "cwd": str(request.cwd), "model": request.model, "tools": list(request.tools),
                "allowed_tools": list(request.allowed_tools), "add_dirs": [str(d) for d in request.add_dirs],
                "write_access": request.write_access, "restricted": request.restricted,
                "strict_mcp_config": request.strict_mcp_config, "mcp_config": request.mcp_config,
                "setting_sources": list(request.setting_sources), "settings": request.settings,
                "resume": request.resume_session_id, "timeout": request.timeout}) + "\\n")
        return [sys.executable, str(HERE / "behave.py"), request.prompt]

    def parse_output(self, stdout, exit_code=0):
        try:
            return RunnerResult(exit_code=exit_code, **json.loads(stdout))
        except ValueError:
            return RunnerResult(text="", exit_code=exit_code, is_error=True, status="failed", error_message="crashed")

__all__ = ["Stub"]
'''

BEHAVE = '''
import json, re, sys, time
from pathlib import Path
base, head = re.findall(r"\\b[0-9a-f]{40}\\b", sys.argv[1])[:2]
def say(answer, **result):
    text = answer if isinstance(answer, str) else json.dumps(answer)
    print(json.dumps({"text": text, "session_id": "s-1", **result}))
def verdict(**over):
    return {"base": base, "head": head, "complete": True, "must_fix": [], "other": [], **over}
'''

CONFIG = {"pools": {"stub": {"host": "stubhost", "primary": True}}, "task_types": {"review": ["stub"]},
          "balancing": {"enabled": False}, "stale_after_min": 30}


class ReviewStub:
    def __init__(self, root: Path, read_only: bool = True):
        self.adapters = Path(root) / "adapters"
        self.dir = self.adapters / "stub" / "runner"
        self.dir.mkdir(parents=True)
        (self.dir / "__init__.py").write_text(
            RUNNER.replace("READ_ONLY", 'read_only_tools = ("Look",)' if read_only else ""), encoding="utf-8")
        self.behave("say(verdict())")

    def behave(self, code: str) -> None:
        (self.dir / "behave.py").write_text(BEHAVE + code + "\n", encoding="utf-8")

    def launches(self) -> list[dict]:
        log = self.dir / "launches.jsonl"
        return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
