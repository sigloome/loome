"""`delivery.py branches push`: an ordinary push to a shared branch that the owner listed for it.

A raw `git push` asks for permission each time. This command is the narrow way around that question, for the
branches whose ordinary pushes the owner approved once (DP-8). The list is the owner's own setting, in
`~/.loome/config/loome.json`; it is empty by default, and then every push is refused:

  "push_branches": {"https://git.example.com/team/app.git": ["feature/shared", "test-web"]}

Keys are push URLs (a login in the URL and a final `.git` do not matter), values exact branch names: no patterns.
Everything below is checked on every call, also for a listed branch:
- main, master, the remote's default branch, and release or production branches are always refused;
- the branch already exists on the remote, and the remote's tip is in the pushed commit, so nothing is
  overwritten; new commits there are rebased onto and tested first. There is no force option;
- a `testrun` record shows tests run by loome, passed, on exactly the pushed commit with a clean tree; a run
  that failed on that commit counts until a named run of at least its scope passed after it.
The repository's own pre-push hook still runs. Push options and tags are not sent. Each push is logged in
`<state root>/branch-pushes.jsonl`. Standard library only.
"""

from __future__ import annotations

import datetime as dt
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

_STORE_DIR = Path(__file__).resolve().parent.parent / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

import branches
import personal_main
from branches import BranchesError

LOG = "branch-pushes.jsonl"
SETTING = "push_branches"
# A word of the branch name (split at / _ . -) that marks a main, release or production branch.
RELEASE_WORDS = {"main", "master", "prod", "production", "release", "hotfix"}


def is_release_branch(branch: str, *, repo_name: str = "", delivery_cfg: dict | None = None) -> bool:
    if delivery_cfg is not None and store_model.is_branch_protected(repo_name, branch, delivery_cfg):
        return True
    return (branches._is_main_like(branch)
            or bool(RELEASE_WORDS & set(re.split(r"[/_.\-]+", branch.casefold()))))


def normal_url(url: str) -> str:
    """A remote URL without login, trailing slash and `.git`, to compare with the owner's list."""
    url = re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1", url.strip(), flags=re.I)
    return url.rstrip("/").removesuffix(".git")


def listed_branches(url: str) -> list[str]:
    setting = personal_main._user_loome_config().get(SETTING)
    out: list[str] = []
    for key, names in (setting.items() if isinstance(setting, dict) else ()):
        if normal_url(key) == normal_url(url) and isinstance(names, list):
            out += [n for n in names if isinstance(n, str)]
    return out


def _git(repo: Path, *args: str, hooks: bool = False) -> subprocess.CompletedProcess:
    if not hooks:
        return branches.git(repo, *args)
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace",
                          stdin=subprocess.DEVNULL, env=branches._env())


def _need(proc: subprocess.CompletedProcess, what: str) -> str:
    if proc.returncode != 0:
        detail = re.sub(r"://[^/@\s]*@", "://", (proc.stderr or proc.stdout).strip())
        raise BranchesError(f"{what}: {detail[-600:]}")
    return proc.stdout


def _remote_url(repo: Path, remote: str) -> str:
    """The one URL this remote both reads from and pushes to."""
    push = _need(_git(repo, "remote", "get-url", "--push", "--all", "--", remote), "cannot read the remote").split()
    fetch = _need(_git(repo, "remote", "get-url", "--all", "--", remote), "cannot read the remote").split()
    if len(push) != 1 or len(fetch) != 1 or normal_url(push[0]) != normal_url(fetch[0]):
        raise BranchesError(f"remote {remote!r} must have one URL, the same for fetch and push", "refused")
    return push[0]


def _remote_tip(repo: Path, remote: str, branch: str) -> tuple[str, str | None]:
    """(tip of the branch on the remote, name of the remote's default branch)."""
    ref, tip, default = f"refs/heads/{branch}", None, None
    for line in _need(_git(repo, "ls-remote", "--symref", "--", remote, "HEAD", ref), "cannot read the remote").splitlines():
        left, _, name = line.partition("\t")
        if name == "HEAD" and left.startswith("ref: refs/heads/"):
            default = left.removeprefix("ref: refs/heads/")
        elif name == ref:
            tip = left
    if not tip:
        raise BranchesError(f"{branch!r} does not exist on {remote!r}; this command creates no branch", "refused")
    return tip, default


def run_problems(run: dict | None, head: str) -> list[str]:
    """Why a run record does not show that the tests passed on exactly `head`. Empty: it does."""
    if not isinstance(run, dict):
        return ["no such testrun record"]
    counts = run.get("counts") if isinstance(run.get("counts"), dict) else {}
    executed = (counts.get("total") or 0) - (counts.get("skipped") or 0)
    checks = (
        (run.get("source") == "run", "not run by `delivery.py test run`"),
        (run.get("expect") != "fail", "a red run (expect fail)"),
        (run.get("outcome") == "passed" and run.get("exit_code") == 0, f"outcome {run.get('outcome')!r}"),
        (executed > 0, "no test was executed"),
        (not (counts.get("failed") or counts.get("errors")), "the run reports failures"),
        (not run.get("dirty") and not run.get("changed_during_run"), "the run was not on a clean, unchanged commit"),
        (run.get("commit") == head, f"the run is on {str(run.get('commit'))[:12]}, not on {head[:12]}"),
    )
    return [why for ok, why in checks if not ok]


def unanswered_failures(records: list[dict], named: list[dict], head: str) -> list[str]:
    """Runs that failed on `head` itself (a run on uncommitted changes says nothing about it), also recorded ones,
    and that no named run of the same or the full scope passed after."""
    def covers(run: dict, failed: dict) -> bool:
        same = run.get("mode") == failed.get("mode") and set(failed.get("files") or []) <= set(run.get("files") or [])
        return (run.get("repo") == failed.get("repo") and (run.get("mode") == "full" or same)
                and str(run.get("at")) >= str(failed.get("at")))
    return [f"{rec.get('alias')} ({d.get('mode')}) {d.get('outcome')}" for rec in records
            if (d := rec.get("data") or {}).get("commit") == head and not d.get("dirty")
            and d.get("expect") != "fail" and d.get("outcome") != "passed"
            and not any(covers(run, d) for run in named)]


def push(sr: Path, runs: Any, *, repo_arg: str | None, branch: str, remote: str = "origin",
         run_refs: list[str] | None = None, dry_run: bool = False,
         delivery_cfg: dict | None = None) -> tuple[dict, list[str]]:
    """Push HEAD of the checkout to `branch` on `remote`, or refuse with the reason."""
    repo = personal_main.resolve_repo(repo_arg)
    remote = personal_main._validate_remote(remote)
    branch = branch.removeprefix("refs/heads/")
    if branch.startswith(("-", "+")) or _git(repo, "check-ref-format", f"refs/heads/{branch}").returncode != 0:
        raise BranchesError(f"invalid branch name {branch!r}", "usage")
    repo_name = personal_main._canonical_repo_name(repo)
    if is_release_branch(branch, repo_name=repo_name, delivery_cfg=delivery_cfg):
        raise BranchesError(f"{branch!r} is a main, release or protected branch; it is never pushed this way", "refused")
    url = _remote_url(repo, remote)
    if branch not in listed_branches(url):
        raise BranchesError(
            f"the owner has not listed {branch!r} of {normal_url(url)} for ordinary pushes. Only the owner edits "
            f"{SETTING!r} in ~/.loome/config/loome.json; otherwise use a plain `git push`, which asks them", "refused")

    tip, default = _remote_tip(repo, remote, branch)
    if default is None:
        raise BranchesError(f"{remote!r} does not say which branch is its default, so it cannot be ruled out", "refused")
    if branch == default:
        raise BranchesError(f"{branch!r} is the default branch of {remote!r}; it is never pushed this way", "refused")
    head = _need(_git(repo, "rev-parse", "--verify", "HEAD^{commit}"), "cannot read HEAD").strip()
    out = {"repo": str(repo), "url": normal_url(url), "branch": branch, "old": tip, "new": head}
    if tip == head:
        return {**out, "pushed": False, "verdict": "up_to_date"}, []
    _need(_git(repo, "fetch", "--no-tags", "--", remote, f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"), "fetch failed")
    if not branches._contains(repo, head, tip):
        raise BranchesError(
            f"{remote}/{branch} has commits that HEAD does not contain: rebase onto it, resolve any conflicts, rerun the tests, then push again",
            "behind", old=tip, new=head,
            next_command=f"git -C {shlex.quote(str(repo))} rebase {shlex.quote(f'{remote}/{branch}')}")
    refs = list(dict.fromkeys(run_refs or []))
    if not refs:
        raise BranchesError("name the passing test run of this commit with --run <testrun alias>", "untested", new=head)
    named = {ref: runs.get(ref) for ref in refs}
    problems = {ref: found for ref, run in named.items() if (found := run_problems(run, head))}
    if not problems and (failed := unanswered_failures(runs.db.q(kind="testrun"), list(named.values()), head)):
        problems = {"failed on this commit": failed}
    if problems:
        raise BranchesError("a named test run does not show that this commit passed", "untested", new=head, problems=problems)
    out["tests"] = {ref: {k: run.get(k) for k in ("mode", "counts")} for ref, run in named.items()}
    out["commits"] = _need(_git(repo, "log", "--format=%h %an %s", f"{tip}..{head}"), "git log failed").splitlines()
    if dry_run:
        return {**out, "pushed": False, "verdict": "would_push"}, []

    # An empty push.pushOption clears options from any config file: one could start or merge something remotely.
    _need(_git(repo, "-c", "push.pushOption=", "push", "--no-follow-tags", "--recurse-submodules=no", "--porcelain",
               "--", remote, f"{head}:refs/heads/{branch}", hooks=True), "the push was rejected; nothing was forced")
    warnings = []
    try:
        branches._append(sr / LOG, {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), **out,
                                    "commits": len(out["commits"]), "runs": refs})
    except OSError as exc:
        warnings.append(f"pushed, but the push log could not be written: {exc}")
    return {**out, "pushed": True, "verdict": "pushed"}, warnings
