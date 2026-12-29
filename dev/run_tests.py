#!/usr/bin/env python3
"""Parallel test runner for loome with diff-scoped test selection.

Python standard library only. Runs unittest methods dynamically across a pool of
persistent worker subprocesses (LPT order: slow integration modules queued
first) so large modules spread across cores without per-test startup overhead.

Usage:
    python3 -B dev/run_tests.py                     # full parallel suite
    python3 -B dev/run_tests.py --changed [base]    # diff-scoped parallel suite
    python3 -B dev/run_tests.py --files <path ...>  # explicit test files
    python3 -B dev/run_tests.py --jobs 4 --timings
    python3 -B dev/run_tests.py --changed --dry-run
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse  # noqa: E402
import contextlib  # noqa: E402
import importlib.util  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import queue  # noqa: E402
import re  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import traceback  # noqa: E402
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402

# Historically slow / heavy integration modules queued first (LPT scheduling)
# to eliminate tail stragglers across worker processes.
SLOW_MODULES = (
    "test_init",
    "test_sync",
    "test_cloud_colleague",
    "test_extensions",
    "test_delivery",
    "test_codex",
    "test_restore",
    "test_retention_enforcement",
    "test_install",
    "test_hooks",
    "test_data_store",
    "test_permissions",
    "test_rollout_trigger",
    "test_personal_main",
    "test_environment_profiles",
)
SLOW_RANK = {name: i for i, name in enumerate(SLOW_MODULES)}

# Fast static guardrails always included in --changed runs when present.
STATIC_GUARDRAILS = (
    "dev/tests/test_skills.py",
    "dev/tests/test_doc_budget.py",
    "dev/tests/test_always_on_rules.py",
)
HOST_HOME_VARS = ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "ANTIGRAVITY_HOME", "ANTIGRAVITY_CLI_HOME")
_TEST_TOKENS_PATH = Path(__file__).resolve().parents[1] / "core" / "workflow" / "test_tokens.py"


def _load_test_tokens():
    if not _TEST_TOKENS_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location("loome_test_tokens", _TEST_TOKENS_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_test_tokens = _load_test_tokens()


# -- glob & git helpers (same semantics as core/delivery-workflow/testing.py)

def glob_re(pattern: str) -> re.Pattern:
    """Path glob: `**/` any dirs (or none), `**` anything, `*` and `?` within one segment."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, globs) -> bool:
    return any(glob_re(g).match(path) for g in globs or ())


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def _nul_paths(text: str) -> list[str]:
    return [x for x in text.split("\0") if x]


def default_base(root: Path) -> str:
    if _git(root, "rev-parse", "--verify", "--quiet", "origin/main").returncode == 0:
        return "origin/main"
    return "main"


def changed_files(root: Path, base: str) -> list[str]:
    """Changed since merge base with `base`, plus uncommitted and untracked files."""
    p1 = _git(root, "diff", "--no-renames", "-z", "--relative", "--name-only", f"{base}...HEAD")
    if p1.returncode != 0:
        raise RuntimeError(f"git diff {base}...HEAD failed: {p1.stderr.strip()[:200]}")
    p2 = _git(root, "diff", "--no-renames", "-z", "--relative", "--name-only", "HEAD")
    if p2.returncode != 0:
        raise RuntimeError(f"git diff HEAD failed: {p2.stderr.strip()[:200]}")
    p3 = _git(root, "ls-files", "-z", "--others", "--exclude-standard")
    if p3.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {p3.stderr.strip()[:200]}")
    names = set(_nul_paths(p1.stdout)) | set(_nul_paths(p2.stdout)) | set(_nul_paths(p3.stdout))
    return sorted(names)


def all_test_files(root: Path, globs: list[str], tests_dir: Path) -> list[str]:
    """All existing test files under root matching `globs` (repo-relative POSIX paths)."""
    if not tests_dir.is_dir():
        return []
    found = []
    for p in sorted(tests_dir.rglob("*.py")):
        if not p.is_file():
            continue
        rel = p.resolve().relative_to(root.resolve()).as_posix()
        if matches(rel, globs):
            found.append(rel)
    return found


def _new_project_json_targets(root: Path, base: str, test_set: set[str]) -> list[str]:
    """Extract newly added `"to"` test targets from dev/loome-project.json diff."""
    targets: list[str] = []
    for diff_args in (
        ("diff", "--no-color", "-U0", f"{base}...HEAD", "--", "dev/loome-project.json"),
        ("diff", "--no-color", "-U0", "HEAD", "--", "dev/loome-project.json"),
    ):
        proc = _git(root, *diff_args)
        if proc.returncode != 0 or not proc.stdout:
            continue
        for line in proc.stdout.splitlines():
            if not line.startswith("+") or line.startswith("+++"):
                continue
            for m in re.finditer(r'"to"\s*:\s*"([^"]+)"', line):
                cand = m.group(1)
                if cand in test_set and cand not in targets:
                    targets.append(cand)
    return targets


def _heuristic_test_matches(path: str, test_set: set[str]) -> list[str]:
    """Lightweight stem-based matcher for unmapped changed files."""
    stem = Path(path).stem
    if not stem or stem == "__init__":
        return []
    exact_name = f"test_{stem}.py"
    exact: list[str] = []
    partial: list[str] = []
    for tf in sorted(test_set):
        name = Path(tf).name
        if name == exact_name:
            exact.append(tf)
        elif len(stem) >= 3 and name.startswith("test_") and name.endswith(".py") and stem in name[5:-3]:
            partial.append(tf)
    return exact or partial


def select_changed(root: Path, tests_dir: Path, base: str | None, escalate: bool | None = None) -> dict:
    """Select test files for `--changed [base]`, escalating to full suite when unsafe."""
    resolved_base = base if base else default_base(root)
    config_path = root / "dev" / "loome-project.json"
    fallback_globs = ["dev/tests/test_*.py"]
    if not config_path.is_file():
        return {
            "mode": "full",
            "base": resolved_base,
            "changed": [],
            "files": all_test_files(root, fallback_globs, tests_dir),
            "escalation": "missing dev/loome-project.json",
            "deferred_unmapped": [],
        }
    try:
        conf = json.loads(config_path.read_text(encoding="utf-8"))
        rc = conf["delivery"]["tests"]["loome"]
    except (OSError, KeyError, TypeError, ValueError) as exc:
        return {
            "mode": "full",
            "base": resolved_base,
            "changed": [],
            "files": all_test_files(root, fallback_globs, tests_dir),
            "escalation": f"invalid dev/loome-project.json ({exc})",
            "deferred_unmapped": [],
        }

    if escalate is None:
        if rc.get("full_suite") == "batched":
            batched_cfg = rc.get("batched") if isinstance(rc.get("batched"), dict) else {}
            effective_escalate = bool(batched_cfg.get("escalate_on_merge", False))
        else:
            effective_escalate = True
    else:
        effective_escalate = bool(escalate)

    file_globs = rc.get("files") or fallback_globs
    test_files = all_test_files(root, file_globs, tests_dir)
    test_set = set(test_files)

    try:
        changed = changed_files(root, resolved_base)
    except RuntimeError as exc:
        return {
            "mode": "full",
            "base": resolved_base,
            "changed": [],
            "files": test_files,
            "escalation": str(exc),
            "deferred_unmapped": [],
        }

    if not changed:
        return {
            "mode": "full",
            "base": resolved_base,
            "changed": [],
            "files": test_files,
            "escalation": f"no changed files vs {resolved_base}",
            "deferred_unmapped": [],
        }

    triggers = [p for p in changed if matches(p, rc.get("full_triggers"))]
    if triggers and effective_escalate:
        return {
            "mode": "full",
            "base": resolved_base,
            "changed": changed,
            "files": test_files,
            "escalation": f"full_trigger matched ({', '.join(triggers)})",
            "deferred_unmapped": [],
        }

    ignore = rc.get("ignore") or []
    rules = rc.get("map") or []
    selected: set[str] = set()
    unmapped: list[str] = []

    for path in changed:
        in_tests = path in test_set
        if in_tests:
            selected.add(path)
        elif matches(path, file_globs) and not (root / path).is_file():
            # Deleted test file needs no test run.
            continue
        elif matches(path, ignore):
            continue
        mapped = False
        for rule in rules:
            m = re.fullmatch(rule["from"], path)
            if not m:
                continue
            target = m.expand(rule["to"])
            if target in test_set:
                selected.add(target)
                mapped = True
        if not effective_escalate and path in triggers:
            if path == "dev/loome-project.json":
                for cand in (
                    "dev/tests/test_testing.py",
                    "dev/tests/test_merge_check.py",
                    *_new_project_json_targets(root, resolved_base, test_set),
                ):
                    if cand in test_set:
                        selected.add(cand)
                        mapped = True
            elif path in ("dev/run_tests.py", "dev/check.sh"):
                for cand in (
                    "dev/tests/test_testing.py",
                    "dev/tests/test_batched_full_suite.py",
                    "dev/tests/test_merge_check.py",
                ):
                    if cand in test_set:
                        selected.add(cand)
                        mapped = True
        if not in_tests and not mapped:
            unmapped.append(path)

    deferred_unmapped: list[str] = []
    if unmapped:
        if effective_escalate:
            return {
                "mode": "full",
                "base": resolved_base,
                "changed": changed,
                "files": test_files,
                "escalation": f"unmapped changed files ({', '.join(unmapped)})",
                "deferred_unmapped": [],
            }
        for path in unmapped:
            heur = _heuristic_test_matches(path, test_set)
            if heur:
                selected.update(heur)
            else:
                deferred_unmapped.append(path)

    for guard in STATIC_GUARDRAILS:
        if guard in test_set:
            selected.add(guard)

    if not selected:
        return {
            "mode": "full",
            "base": resolved_base,
            "changed": changed,
            "files": test_files,
            "escalation": f"no tests selected for diff vs {resolved_base}",
            "deferred_unmapped": deferred_unmapped,
        }

    return {
        "mode": "changed",
        "base": resolved_base,
        "changed": changed,
        "files": sorted(selected),
        "escalation": None,
        "deferred_unmapped": deferred_unmapped,
    }


# -- discovery

def _is_failed_test(case: unittest.TestCase) -> bool:
    cls = case.__class__
    return cls.__name__ == "_FailedTest" and cls.__module__ == "unittest.loader"


def discover_tests(root: Path, tests_dir: Path, files: list[str] | None) -> tuple[list[str], list[tuple[str, str]]]:
    """Return (sorted_test_ids, load_errors)."""
    tests_dir = tests_dir.resolve()
    if str(tests_dir) not in sys.path:
        sys.path.insert(0, str(tests_dir))

    loader = unittest.TestLoader()
    test_ids: list[str] = []
    load_errors: list[tuple[str, str]] = []

    def collect(suite: unittest.TestSuite) -> None:
        for item in suite:
            if isinstance(item, unittest.TestSuite):
                collect(item)
            elif _is_failed_test(item):
                res = unittest.TestResult()
                item(res)
                for test, tb in res.errors + res.failures:
                    load_errors.append((str(test), tb))
            else:
                test_ids.append(item.id())

    if files is None:
        if tests_dir.is_dir():
            collect(loader.discover(start_dir=str(tests_dir), pattern="test_*.py", top_level_dir=str(tests_dir)))
    else:
        for raw in files:
            p = Path(raw) if Path(raw).is_absolute() else (root / raw)
            p = p.resolve()
            if not p.is_file():
                load_errors.append((raw, f"FileNotFoundError: test file not found: {raw}\n"))
                continue
            top = tests_dir if tests_dir in p.parents else p.parent
            if str(top) not in sys.path:
                sys.path.insert(0, str(top))
            collect(loader.discover(start_dir=str(p.parent), pattern=p.name, top_level_dir=str(top)))

    unique_ids = list(dict.fromkeys(test_ids))
    unique_ids.sort(key=lambda tid: (SLOW_RANK.get(tid.split(".", 1)[0], len(SLOW_MODULES)), tid))
    return unique_ids, load_errors


# -- worker mode

def run_worker(tests_dir: Path) -> int:
    """Persistent worker loop: reads {"id": "..."} lines on stdin, writes JSON results."""
    if hasattr(os, "nice"):
        try:
            cur = os.nice(0)
            if cur < 10:
                os.nice(10 - cur)
        except OSError:
            pass

    # Isolate protocol channel on a duplicated fd so stray writes to fd 1 cannot corrupt IPC.
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    proto_out = os.fdopen(proto_fd, "w", encoding="utf-8")

    tests_dir = tests_dir.resolve()
    if str(tests_dir) not in sys.path:
        sys.path.insert(0, str(tests_dir))

    loader = unittest.TestLoader()

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        test_id = req["id"]
        t0 = time.monotonic()
        buf = io.StringIO()
        failures: list[list[str]] = []
        errors: list[list[str]] = []
        unexpected: list[str] = []
        was_skipped = False
        skip_reason = ""
        tests_run = 0

        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                suite = loader.loadTestsFromName(test_id)
                res = unittest.TestResult()
                suite.run(res)
                tests_run = res.testsRun
                failures = [[str(t), tb] for t, tb in res.failures]
                errors = [[str(t), tb] for t, tb in res.errors]
                unexpected = [str(t) for t in res.unexpectedSuccesses]
                if res.skipped:
                    was_skipped = True
                    skip_reason = res.skipped[0][1]
            except BaseException:
                tests_run = 1
                errors = [[test_id, traceback.format_exc()]]

        duration = round(time.monotonic() - t0, 4)
        captured = buf.getvalue().strip()
        if errors:
            status = "error"
            if captured:
                errors[-1][1] = f"{errors[-1][1]}\n--- captured output ---\n{captured}\n"
        elif failures or unexpected:
            status = "fail"
            if captured and failures:
                failures[-1][1] = f"{failures[-1][1]}\n--- captured output ---\n{captured}\n"
        elif was_skipped:
            status = "skip"
        else:
            status = "ok"

        payload = {
            "id": test_id,
            "status": status,
            "tests_run": tests_run,
            "duration": duration,
            "skip_reason": skip_reason,
            "failures": failures,
            "errors": errors,
            "unexpected_successes": unexpected,
        }
        proto_out.write(json.dumps(payload) + "\n")
        proto_out.flush()

    proto_out.close()
    return 0


# -- coordinator

def default_jobs(*, slotted: bool = False) -> int:
    cpus = max(1, os.cpu_count() or 4)
    env_val = os.environ.get("LOOME_TEST_JOBS", "").strip()
    if env_val.isascii() and env_val.isdigit():
        parsed = int(env_val)
        if parsed > 0:
            return max(1, min(parsed, cpus))
    unslotted = max(1, min(cpus, 8, max(4, cpus // 2)))
    if slotted and _test_tokens is not None:
        return min(unslotted, _test_tokens.slotted_default_jobs(cpus))
    return unslotted


def run_parallel(
    root: Path,
    tests_dir: Path,
    test_ids: list[str],
    jobs: int,
    *,
    slot_held: bool = False,
    slot_bypassed: bool = False,
) -> list[dict]:
    if not test_ids:
        return []
    work: queue.Queue[str] = queue.Queue()
    for tid in test_ids:
        work.put(tid)

    results: list[dict] = []
    lock = threading.Lock()
    stop_event = threading.Event()
    active_workers: set[tuple[subprocess.Popen, object, tempfile.TemporaryDirectory]] = set()
    script = str(Path(__file__).resolve())
    # Strip ambient loome/git/host-home/external-platform overrides so workers never inherit real state roots or credentials;
    # keep LOOME_TEST_* knobs (such as LOOME_TEST_JOBS, LOOME_TEST_SLOT_HELD, and LOOME_TEST_DATA_CLI).
    base_worker_env = {
        k: v for k, v in os.environ.items()
        if (not k.startswith(("LOOME_", "GIT_", "GITLAB_", "TAPD_", "EXT_SUITE_")) or k.startswith("LOOME_TEST_"))
        and k not in HOST_HOME_VARS
    }
    base_worker_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if slot_held:
        base_worker_env["LOOME_TEST_SLOT_HELD"] = "1"
    if slot_bypassed:
        base_worker_env["LOOME_NO_TEST_SLOT"] = "1"
    num_workers = max(1, min(jobs, len(test_ids)))

    def _cleanup_resources(stderr_file, home_ctx) -> None:
        try:
            if stderr_file is not None:
                try:
                    stderr_file.close()
                except OSError:
                    pass
        finally:
            home_ctx.cleanup()

    def spawn_worker():
        if stop_event.is_set():
            return None
        # Give each worker its own isolated HOME/LOOME_HOME so concurrent tests never share state.
        home_ctx = tempfile.TemporaryDirectory(prefix="loome-test-home-")
        worker_env = dict(base_worker_env)
        worker_env["HOME"] = home_ctx.name
        worker_env["LOOME_HOME"] = str(Path(home_ctx.name) / ".loome")
        stderr_file = None
        proc = None
        try:
            stderr_file = tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace")
            proc = subprocess.Popen(
                [sys.executable, "-B", script, "--worker", "--tests-dir", str(tests_dir.resolve())],
                cwd=str(root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr_file,
                text=True,
                env=worker_env,
            )
            entry = (proc, stderr_file, home_ctx)
            with lock:
                if stop_event.is_set():
                    aborted = True
                else:
                    active_workers.add(entry)
                    aborted = False
        except BaseException:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        proc.kill()
                        proc.wait()
                    except OSError:
                        pass
            _cleanup_resources(stderr_file, home_ctx)
            raise
        if aborted:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait()
                except OSError:
                    pass
            _cleanup_resources(stderr_file, home_ctx)
            return None
        return entry

    def close_worker(entry) -> str:
        # Claim exclusive ownership under lock so close_worker runs at most once per worker.
        with lock:
            if entry not in active_workers:
                return ""
            active_workers.remove(entry)
        proc, stderr_file, home_ctx = entry
        err_text = ""
        try:
            for stream in (proc.stdin, proc.stdout):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except (OSError, ValueError):
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            try:
                stderr_file.seek(0)
                err_text = stderr_file.read()
            except (OSError, ValueError):
                err_text = ""
        finally:
            _cleanup_resources(stderr_file, home_ctx)
        return err_text

    def worker_loop() -> None:
        entry = spawn_worker()
        completed_on_proc = 0
        consecutive_startup_crashes = 0
        try:
            while entry is not None and not stop_event.is_set():
                try:
                    tid = work.get_nowait()
                except queue.Empty:
                    break
                proc = entry[0]
                t0 = time.monotonic()
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(json.dumps({"id": tid}) + "\n")
                    proc.stdin.flush()
                    reply = proc.stdout.readline()
                except (OSError, ValueError):
                    reply = ""

                if stop_event.is_set():
                    close_worker(entry)
                    entry = None
                    break

                if not reply:
                    err_text = close_worker(entry)
                    code = proc.returncode
                    tb = f"Worker subprocess exited unexpectedly (code {code}) while running {tid}\n"
                    if err_text.strip():
                        tb += f"--- worker stderr ---\n{err_text.strip()[-2000:]}\n"
                    with lock:
                        results.append({
                            "id": tid,
                            "status": "error",
                            "tests_run": 1,
                            "duration": round(time.monotonic() - t0, 4),
                            "skip_reason": "",
                            "failures": [],
                            "errors": [[tid, tb]],
                            "unexpected_successes": [],
                        })
                    if completed_on_proc == 0:
                        consecutive_startup_crashes += 1
                    else:
                        consecutive_startup_crashes = 0
                    entry = None
                    if consecutive_startup_crashes >= 2 or work.empty() or stop_event.is_set():
                        break
                    entry = spawn_worker()
                    completed_on_proc = 0
                    continue

                malformed = None
                try:
                    data = json.loads(reply)
                    if not isinstance(data, dict) or data.get("id") != tid:
                        got = data.get("id") if isinstance(data, dict) else type(data).__name__
                        malformed = f"Mismatched worker response id (expected {tid!r}, got {got!r})\n"
                except ValueError as exc:
                    malformed = f"Invalid JSON from worker: {exc}: {reply[:300]}\n"

                if malformed is not None:
                    err_text = close_worker(entry)
                    if err_text.strip():
                        malformed += f"--- worker stderr ---\n{err_text.strip()[-2000:]}\n"
                    with lock:
                        results.append({
                            "id": tid,
                            "status": "error",
                            "tests_run": 1,
                            "duration": round(time.monotonic() - t0, 4),
                            "skip_reason": "",
                            "failures": [],
                            "errors": [[tid, malformed]],
                            "unexpected_successes": [],
                        })
                    entry = None
                    if work.empty() or stop_event.is_set():
                        break
                    entry = spawn_worker()
                    completed_on_proc = 0
                    continue

                with lock:
                    results.append(data)
                completed_on_proc += 1
                consecutive_startup_crashes = 0
        finally:
            if entry is not None:
                close_worker(entry)

    threads = [threading.Thread(target=worker_loop, daemon=True) for _ in range(num_workers)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        stop_event.set()
        with lock:
            leftover = list(active_workers)
        for entry in leftover:
            try:
                entry[0].terminate()
            except OSError:
                pass
            close_worker(entry)

    # Drain any leftover items if every worker died on startup.
    while not work.empty():
        tid = work.get_nowait()
        results.append({
            "id": tid,
            "status": "error",
            "tests_run": 1,
            "duration": 0.0,
            "skip_reason": "",
            "failures": [],
            "errors": [[tid, "Worker pool aborted after repeated startup crashes\n"]],
            "unexpected_successes": [],
        })

    return results


def print_report(results: list[dict], load_errors: list[tuple[str, str]],
                 elapsed: float, show_timings: bool) -> int:
    errors: list[tuple[str, str]] = list(load_errors)
    failures: list[tuple[str, str]] = []
    unexpected: list[str] = []
    skipped = 0
    total_ran = len(load_errors)

    for r in results:
        has_outcome = bool(r["errors"] or r["failures"] or r["unexpected_successes"] or r["status"] == "skip")
        total_ran += max(int(r.get("tests_run", 0)), 1 if has_outcome else 0)
        errors.extend((d, tb) for d, tb in r["errors"])
        failures.extend((d, tb) for d, tb in r["failures"])
        unexpected.extend(r["unexpected_successes"])
        if r["status"] == "skip":
            skipped += 1

    for desc, tb in errors:
        print("=" * 70)
        print(f"ERROR: {desc}")
        print("-" * 70)
        print(tb.rstrip())
        print()

    for desc, tb in failures:
        print("=" * 70)
        print(f"FAIL: {desc}")
        print("-" * 70)
        print(tb.rstrip())
        print()

    for desc in unexpected:
        print("=" * 70)
        print(f"UNEXPECTED SUCCESS: {desc}")
        print()

    print("-" * 70)
    noun = "test" if total_ran == 1 else "tests"
    print(f"Ran {total_ran} {noun} in {elapsed:.3f}s")
    print()

    if show_timings and results:
        slowest = sorted(results, key=lambda r: r.get("duration", 0.0), reverse=True)[:5]
        parts = ", ".join(f"{r['id']} ({r.get('duration', 0.0):.2f}s)" for r in slowest)
        print(f"Slowest {len(slowest)} tests: {parts}")

    if total_ran == 0:
        print("FAILED (no tests ran)")
        return 1

    if failures or errors or unexpected:
        parts = []
        if failures:
            parts.append(f"failures={len(failures)}")
        if errors:
            parts.append(f"errors={len(errors)}")
        if unexpected:
            parts.append(f"unexpected successes={len(unexpected)}")
        if skipped:
            parts.append(f"skipped={skipped}")
        print(f"FAILED ({', '.join(parts)})")
        return 1

    if skipped:
        print(f"OK (skipped={skipped})")
    else:
        print("OK")
    return 0


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Parallel test runner for loome.")
    p.add_argument("--files", nargs="+", help="Explicit test files to run.")
    p.add_argument("--changed", nargs="?", const="", default=None, metavar="BASE",
                   help="Run tests mapped to git diff against BASE (default: origin/main or main).")
    esc_grp = p.add_mutually_exclusive_group()
    esc_grp.add_argument("--escalate", dest="escalate", action="store_true", default=None,
                         help="Force full-suite escalation on full_triggers or unmapped changes.")
    esc_grp.add_argument("--no-escalate", dest="escalate", action="store_false",
                         help="Defer full_triggers/unmapped changes to the batched full suite.")
    p.add_argument("--jobs", "-j", type=int, default=None, help="Number of parallel worker processes.")
    p.add_argument("--no-slot", dest="no_slot", action="store_true", default=False,
                   help="Bypass the global flock test-suite slot pool (same as LOOME_NO_TEST_SLOT=1).")
    p.add_argument("--dry-run", "--list", dest="dry_run", action="store_true",
                   help="Print selected test files and exit without running tests.")
    p.add_argument("--timings", action="store_true", help="Print the top 5 slowest tests.")
    p.add_argument("--root", type=Path, default=None, help="Repository root (default: parent of dev/).")
    p.add_argument("--tests-dir", type=Path, default=None, help="Tests directory (default: <root>/dev/tests).")
    p.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    root = (args.root or Path(__file__).resolve().parents[1]).resolve()
    tests_dir = (args.tests_dir or (root / "dev" / "tests")).resolve()

    if args.worker:
        return run_worker(tests_dir)

    if args.files and args.changed is not None:
        print("error: --files and --changed cannot be used together", file=sys.stderr)
        return 2

    if args.jobs is not None and args.jobs < 1:
        print("error: --jobs must be >= 1", file=sys.stderr)
        return 2

    selected_files: list[str] | None = None
    if args.changed is not None:
        sel = select_changed(root, tests_dir, args.changed or None, escalate=args.escalate)
        if sel["escalation"]:
            print(f"escalated to full suite: {sel['escalation']}")
        elif sel.get("deferred_unmapped"):
            print(f"deferred to batched full suite: {', '.join(sel['deferred_unmapped'])}")
        if args.dry_run:
            print(f"mode: {sel['mode']} (base={sel['base']}, changed={len(sel['changed'])})")
            for f in sel["files"]:
                print(f)
            return 0
        selected_files = None if sel["mode"] == "full" else sel["files"]
    elif args.files:
        selected_files = args.files
        if args.dry_run:
            print(f"mode: files ({len(selected_files)})")
            for f in selected_files:
                print(f)
            return 0
    elif args.dry_run:
        files = all_test_files(root, ["dev/tests/test_*.py"], tests_dir)
        print(f"mode: full ({len(files)})")
        for f in files:
            print(f)
        return 0

    def _run_with_lease(slot_active: bool, *, slot_bypassed: bool = False) -> int:
        jobs = args.jobs if args.jobs is not None else default_jobs(slotted=slot_active)
        t0 = time.monotonic()
        test_ids, load_errors = discover_tests(root, tests_dir, selected_files)
        results = run_parallel(
            root,
            tests_dir,
            test_ids,
            jobs,
            slot_held=slot_active,
            slot_bypassed=slot_bypassed,
        )
        elapsed = time.monotonic() - t0
        return print_report(results, load_errors, elapsed, show_timings=args.timings)

    if _test_tokens is None:
        return _run_with_lease(False)

    try:
        with _test_tokens.acquire_test_slot(
            bypass=args.no_slot,
            label="dev/run_tests.py",
            bypass_hint=f"pass --no-slot or set {_test_tokens.ENV_NO_SLOT}=1 to bypass",
        ) as lease:
            slot_active = lease.acquired or lease.reason == "reentrant"
            return _run_with_lease(slot_active, slot_bypassed=(lease.reason == "bypassed"))
    except _test_tokens.TestSlotError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
