"""Stage gates: which evidence each engineering phase needs (docs/stages.md).

The content checks are the workspace's (records.check_gate_contents) unchanged, plus
the bug evidence keys. Advancing a phase also maps it to the work-item status.
Python standard library only.
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
from pathlib import Path

# `prototype` comes first only for work that starts as a product prototype (docs/prototype-flow.md);
# other iterations start at `selected`.
PHASES = ("prototype", "selected", "prepared", "planned", "implementing", "verified",
          "mr_ready", "test_deployed", "accepted", "merged", "released", "completed")

UI_GATES = ("render",)
PRE_TEST_UI_GATES = ("render", "design_check", "proposals")
GATES = {
    # `selected` is only advanced into from `prototype` (other work starts there), so this is
    # the engineering handoff; `gate check --phase selected` asks for it on any file.
    "selected": ("handoff",),
    "prepared": ("readiness",),
    "planned": ("plan", "ui_basis"),
    "implementing": ("plan",),
    "verified": ("tests", "review") + UI_GATES,
    "mr_ready": ("tests", "review", "specs") + UI_GATES,
    "test_deployed": ("tests", "review", "specs") + PRE_TEST_UI_GATES + ("test_deploy",),
    "accepted": ("tests", "review", "specs") + PRE_TEST_UI_GATES + ("test_deploy", "human_acceptance"),
    "merged": ("tests", "review", "specs") + PRE_TEST_UI_GATES + ("test_deploy", "human_acceptance", "merge"),
    "released": ("tests", "review", "specs", "human_acceptance", "merge", "production"),
    "completed": ("tests", "review", "specs", "human_acceptance", "merge", "production",
                  "documents_delivered", "requirements_synced"),
}
# Extra evidence for bugs (decisions.md, "bug workflow decisions"): root cause and fix
# decision before work starts, a regression test before release, the reporter told before done.
BUG_GATES = {
    "planned": ("root_cause", "fix_decision"),
    "implementing": ("root_cause", "fix_decision"),
    **{p: ("root_cause", "fix_decision", "regression_test")
       for p in ("verified", "mr_ready", "test_deployed", "accepted", "merged", "released")},
    "completed": ("root_cause", "fix_decision", "regression_test", "reporter_notified"),
}
# Engineering phase -> work-item status (and the verifying sub-stage).
STATUS = {
    "prototype": ("draft", None), "selected": ("ready", None), "prepared": ("in_progress", None), "planned": ("in_progress", None),
    "implementing": ("in_progress", None), "verified": ("verifying", "testing"),
    "mr_ready": ("verifying", "testing"), "test_deployed": ("verifying", "testing"),
    "accepted": ("verifying", "awaiting_release"), "merged": ("verifying", "awaiting_release"),
    "released": ("released", None), "completed": ("done", None),
}
REVIEW_GATES = ("required", "auto")  # a person accepts, or loome does (`delivery.policies.review_gate`)
PRE_RELEASE_BLOCK_PHASES = ("released", "completed")
PRE_RELEASE_WARN_PHASES = ("merged",)
PRE_RELEASE_PHASES = PRE_RELEASE_WARN_PHASES + PRE_RELEASE_BLOCK_PHASES
TASK_CARD_FIELDS = ("ui_section", "design_ref", "acceptance")
COMPARE_WORDS = ("对照", "compare against")


class GateError(ValueError):
    def __init__(self, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def require(condition, message, code="gate"):
    if not condition:
        raise GateError(code, message)


def validate_review_gate_policy(policies: dict) -> dict:
    """Validate and return the normalized `delivery.policies.review_gate` policy object."""
    require(isinstance(policies, dict), "delivery.policies must be an object", "invalid")
    policy = policies.get("review_gate")
    if policy is None:
        policy = {"default": "auto" if policies.get("human_acceptance_before_merge") is False else "required"}
    where = "delivery.policies.review_gate"
    require(isinstance(policy, dict) and set(policy) <= {"default", "rules"} and policy.get("default") in REVIEW_GATES,
            f"{where} needs `default` (required or auto) and optional `rules`", "invalid")
    rules = policy.get("rules", [])
    require(isinstance(rules, list), f"{where}.rules must be a list", "invalid")
    for rule in rules:
        when = rule.get("when") if isinstance(rule, dict) else None
        ok_when = (
            isinstance(when, dict)
            and bool(when)
            and set(when) <= {"work_item", "iteration", "type"}
            and not ("work_item" in when and "iteration" in when)
        )
        require(ok_when and rule.get("gate") in REVIEW_GATES,
                f"{where} rule needs when.work_item (globs) and/or when.type (non-empty strings), and gate "
                f"(required or auto): {rule!r}", "invalid")
        for key in ("work_item", "iteration"):
            if key in when:
                globs = when[key]
                require(isinstance(globs, list) and globs and all(isinstance(g, str) and g for g in globs),
                        f"{where} rule needs when.{key} as a non-empty list of non-empty globs: {rule!r}", "invalid")
        if "type" in when:
            types = when["type"]
            require(isinstance(types, list) and types and all(isinstance(t, str) and t.strip() for t in types),
                    f"{where} rule needs when.type as a non-empty list of non-empty strings: {rule!r}", "invalid")
    return {"default": policy["default"], "rules": rules}


def _rule_matches(rule: dict, rec: dict) -> bool:
    """True when every condition key in `rule['when']` matches `rec`."""
    when = rule["when"]
    data = rec["data"]
    if "work_item" in when or "iteration" in when:
        gl = when.get("work_item") or when.get("iteration") or []
        names = [n for n in (rec.get("number"), rec.get("alias"), *(data.get("legacy") or [])) if n]
        if not any(fnmatch.fnmatchcase(n, g) for g in gl for n in names):
            return False
    if "type" in when:
        item_type = data.get("type")
        allowed = {t.strip().lower() for t in when["type"]}
        if not (isinstance(item_type, str) and item_type.strip().lower() in allowed):
            return False
    return True


def match_review_gate_detail(policy: dict, rec: dict) -> tuple[str, str, dict | None]:
    """Return `(gate, source, matched_rule)` for one work_item record.

    `source` is `own`, `rule`, or `default`; `matched_rule` is the rule dict when `source == 'rule'`.
    """
    data = rec["data"]
    own = data.get("review_gate")
    require(own is None or own in REVIEW_GATES, f"review_gate {own!r} must be required or auto", "invalid")
    if own is not None:
        return own, "own", None
    for r in policy["rules"]:
        if _rule_matches(r, rec):
            return r["gate"], "rule", r
    return policy["default"], "default", None


def match_review_gate_record(policy: dict, rec: dict) -> tuple[str, str]:
    """Return `(gate, source)` for one work_item record; `source` is `own`, `rule`, or `default`."""
    gate, source, _rule = match_review_gate_detail(policy, rec)
    return gate, source


def review_gate(policies: dict, work_items) -> str:
    """Who accepts work of these work_item records: `required` (a person) or `auto` (loome).

    Per work_item: its own `review_gate` field, else the first rule whose `when.work_item` (or legacy
    `when.iteration`) globs and/or `when.type` match, else `default`. One `required` is enough.
    No work_item, or no policy: `required`. `human_acceptance_before_merge` is the older key, read
    when `review_gate` is absent.
    """
    policy = validate_review_gate_policy(policies)
    modes = {match_review_gate_record(policy, rec)[0] for rec in work_items}
    return "auto" if modes == {"auto"} else "required"


def gates_for(phase: str, work_type: str | None = None, accept: str = "required") -> tuple[str, ...]:
    gates = GATES.get(phase, ())
    if accept == "auto":
        gates = tuple("agent_acceptance" if g == "human_acceptance" else g for g in gates)
    if work_type == "bug":
        gates = gates + tuple(g for g in BUG_GATES.get(phase, ()) if g not in gates)
    return gates


def check_gate_contents(phase: str, combined: dict, base_dir=None, work_type: str | None = None,
                        accept: str = "required", runs=None, branches=None, requirement_id=None,
                        notes: list | None = None, fresh: str = "strict", here=None) -> None:
    """Check gate evidence content; repository freshness is not checked here, except the test runs.

    `runs` (testing.RunLookup) resolves the run records the test gates cite, and without it they
    block. `branches` are the evidence file's branches, `notes` collects what a pass should show.
    `fresh="ancestor"` is for the commit hook only (see run_problems); everything else is strict.
    """
    require(phase in PHASES, f"Unknown phase {phase!r}", "invalid")
    gates = gates_for(phase, work_type, accept)
    for gate in gates:
        item = combined.get(gate, {})
        require(item.get("status") == "passed" and bool(item.get("evidence")), f"Missing evidence: {gate}")
        if gate in TEST_RUN_GATES:
            merge = combined.get("merge") if isinstance(combined.get("merge"), dict) else {}
            target = merge.get("target")
            landed = merge.get("commit")
            default, per = parse_roots(here)
            ctx = RunCtx(gate, item, runs, [b for b in (branches or []) if isinstance(b, str) and b], requirement_id,
                         notes, fresh, phase in LATE_PHASES,
                         [target] if isinstance(target, str) and target else list(DEFAULT_TARGETS),
                         default or Path.cwd(),
                         landed if isinstance(landed, str) and landed else None)
            ctx.roots = per
            ctx.merges = merge.get("repos") if isinstance(merge.get("repos"), dict) else {}
            check_test_runs(ctx, *evidence_repos(combined))
        if gate == "human_acceptance":
            require(item.get("person") and item.get("confirmed_at"), "Human acceptance must identify person and time")
        if gate == "agent_acceptance":
            require(item.get("verifier") and item.get("confirmed_at"),
                    "Agent acceptance must identify its verifier (not the implementing agent) and time")
        if gate == "handoff":
            check_handoff(item)
        if gate == "fix_decision":
            require(item.get("choice"), "fix_decision must name the chosen fix")
            candidates = item.get("candidates")
            if not item.get("skip_reason"):
                require(isinstance(candidates, list) and len(candidates) >= 2,
                        "fix_decision needs two or more candidates compared, or skip_reason when one fix is obvious")
                # Each candidate carries what the comparison found, not just its name.
                require(all(isinstance(c, dict) and c.get("name") and _has_result(c.get("result"))
                            for c in candidates),
                        "each fix_decision candidate needs a name and its benchmark result")
    check_ui_evidence(gates, combined, base_dir)


# -- test runs: the gates that prove tests ran need a record loome made, not a typed claim (docs/tests.md)

TEST_RUN_GATES = ("tests", "regression_test")
EXCEPTION_KINDS = ("no_registered_command", "remote_only")
LATE_PHASES = ("merged", "released", "completed")  # the feature branch may be gone: the merge target counts
DEFAULT_TARGETS = ("main", "master")
DELIVERY = Path(__file__).resolve().parent / "delivery.py"
AMEND_WAY_OUT = ("after an amend or rebase the commit is gone from the history: set the evidence phase back to "
                 "`implementing`, commit, then rerun the tests")


class RunCtx:
    """What judging a run needs: the lookup, the evidence's branches and requirement, how fresh, where we are."""

    def __init__(self, gate, item, runs, branches, requirement_id, notes, fresh, late, targets, here,
                 merge_commit=None, several=False):
        self.gate, self.item, self.runs, self.branches = gate, item, runs, branches
        self.requirement_id, self.notes, self.fresh = requirement_id, notes, fresh
        self.late, self.targets, self.here = late, targets, here
        self.merge_commit, self.several = merge_commit, several
        self.compared = True      # set by commit_problems: was the run compared with the current checkout?
        self.uncompared = []      # (alias, repo) of accepted runs that could not be
        self.roots, self.merges, self.repo = {}, {}, None
        self.base = (self.here, self.targets, self.merge_commit)

    def scope(self, repo) -> None:
        """Aim the judgement at one run's repository: its own checkout and, with several repositories, its own
        `merge.repos.<repo>` entry (commit, and target where it differs)."""
        self.repo = repo
        here, targets, commit = self.base
        self.here = self.roots.get(repo) or here
        if self.several:
            entry = self.merges.get(repo) if isinstance(self.merges.get(repo), dict) else {}
            target, commit = entry.get("target"), entry.get("commit")
            targets = [target] if isinstance(target, str) and target else targets
            commit = commit if isinstance(commit, str) and commit else None
        self.targets, self.merge_commit = targets, commit

    def hint(self, repo) -> str:
        repo = repo or getattr(self.runs, "default_repo", lambda: None)() or "<repo>"
        return (f"python3 -B {DELIVERY} test run --repo {repo} --full --for {self.requirement_id or '<requirement>'}")


def parse_roots(values):
    """`--root` values: a plain checkout and/or `<repo>=<checkout>`; returns (plain or None, {repo: checkout})."""
    plain, per = None, {}
    for value in [values] if isinstance(values, (str, Path)) else values or []:
        name, sep, path = str(value).partition("=")
        if sep and name and "/" not in name:
            per[name] = Path(path).expanduser()
        else:
            plain = Path(str(value)).expanduser()
    return plain, per


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def branch_heads(root, branches) -> dict:
    """Branch name -> commit for the branches that exist in the checkout at `root`."""
    heads = {}
    for name in branches:
        proc = _git(root, "rev-parse", "--verify", "-q", f"refs/heads/{name}^{{commit}}")
        if proc.returncode == 0:
            heads[name] = proc.stdout.strip()
    return heads


def is_ancestor(root, commit, tip) -> bool:
    return commit == tip or _git(root, "merge-base", "--is-ancestor", commit, tip).returncode == 0


def _roots(root, *revs) -> set:
    proc = _git(root, "rev-list", "--max-parents=0", *revs)
    return set(proc.stdout.split()) if proc.returncode == 0 else set()


def _has(root, commit) -> bool:
    return _git(root, "cat-file", "-e", f"{commit}^{{commit}}").returncode == 0


def _same_repository(here, root, commit) -> bool:
    """Checkouts of one repository share a root commit of their history, or the current one has the run's
    commit (a clone, a worktree, a shallow clone, a history that later merged in a second root)."""
    return _has(here, commit) or bool(_roots(here, "--all") & _roots(root, commit))


def _top(path):
    proc = _git(path, "rev-parse", "--show-toplevel")
    return Path(proc.stdout.strip()).resolve() if proc.returncode == 0 and proc.stdout.strip() else None


def _fresh(root, commit, tips, fresh) -> bool:
    if fresh == "ancestor":
        return any(is_ancestor(root, commit, h) for h in tips.values())
    return commit in tips.values()


def commit_problems(data, ctx, branches) -> list[str]:
    """Is the run's commit what the evidence claims: the branch tip (strict) or in its history (commit
    hook); from `merged` on, the commit that landed on the merge target, or tied to it? Judged in the run's
    own checkout, and compared with this checkout when that is another checkout of the same repository."""
    commit, root = data.get("commit"), data.get("root")
    ctx.compared = True
    if not commit:
        return ["the run names no commit"]
    here = _top(ctx.here) if ctx.here else None
    if not root or _top(root) is None:
        if here and _has(here, commit):
            root = here
        else:
            return [f"the run's checkout {root or '(none recorded)'} is gone, and this checkout does not have "
                    f"commit {commit[:12]}: rerun the tests"]
    if ctx.late:
        return _late_problems(root, here, commit, branches, ctx)
    tips = {b: h for b, h in branch_heads(root, branches).items() if h}
    problems = []
    if not (tips and _fresh(root, commit, tips, ctx.fresh)):
        problems.append(_stale(commit, tips, branches, ctx))
    if here and _top(root) != here:
        problems += _cross_problems(here, root, commit, branches, ctx)
    else:
        ctx.compared = here is not None
    return problems


def _cross_problems(here, root, commit, branches, ctx) -> list[str]:
    """Compare with the branch tips of the current checkout when it is another checkout of the same repository."""
    mine = branch_heads(here, branches)
    if not _same_repository(here, root, commit) or not mine:
        ctx.compared = False
        return []
    if _fresh(here, commit, mine, ctx.fresh):
        return []
    tip = ", ".join(f"{b} is at {h[:12]}" for b, h in mine.items())
    return [f"the run is on {commit[:12]} in another checkout of this repository, where {tip}; "
            f"rerun the tests in the current checkout (`{ctx.hint(ctx.repo)}`)"]


def _late_problems(root, here, commit, branches, ctx) -> list[str]:
    """After the merge: the run is on `merge.commit` (what landed on the target), on a later commit of the
    target that contains it, or, for a true merge commit, on its merged-in parent. A feature branch that
    still exists must be in the target."""
    targets = ", ".join(ctx.targets)
    if not ctx.merge_commit:
        if ctx.several:
            return [f"with several repositories `merged` needs merge.repos.<repo>.commit, the commit that landed "
                    f"on {targets} (and .target where it is not {targets}), for each repo; missing "
                    f"merge.repos.{ctx.repo}.commit (docs/stages.md)"]
        return [f"from `merged` on the evidence needs merge.commit, the commit that landed on {targets} "
                "(docs/stages.md)"]
    for repo in dict.fromkeys(r for r in (root, here) if r):
        proc = _git(repo, "rev-parse", "--verify", "-q", f"{ctx.merge_commit}^{{commit}}")
        if proc.returncode != 0 or not _has(repo, commit):
            continue
        landed = proc.stdout.strip()
        tips = list(branch_heads(repo, ctx.targets).values())
        if not any(is_ancestor(repo, landed, t) for t in tips):
            return [f"merge.commit {landed[:12]} is not in the history of {targets}"]
        goal = next(iter(branch_heads(repo, ctx.targets)), ctx.targets[0])
        problems = [f"branch {b} is at {h[:12]}, so it has commits that are not in {goal} (see them with "
                    f"`git log {goal}..{b}`). If that work has not landed, merge it first; if they are follow-up "
                    f"commits made after the merge, set the evidence phase back to `implementing`, commit, rerun the "
                    f"tests and advance again. If it landed by squash or rebase, this is a leftover local branch: "
                    f"rename it, which can be undone, with `git branch -m {b} merged/{b}`, then run the check again"
                    for b, h in branch_heads(repo, branches).items()
                    if not any(is_ancestor(repo, h, t) for t in tips)]
        parents = _git(repo, "rev-list", "--parents", "-n", "1", landed).stdout.split()[1:]
        tied = (commit == landed or commit in parents[1:]
                or (is_ancestor(repo, landed, commit) and any(is_ancestor(repo, commit, t) for t in tips)))
        if not tied:
            problems.append(f"the run is on {commit[:12]}, not on merge.commit {landed[:12]}, a later commit of "
                            f"{targets} that contains it, or (for a true merge) its merged-in parent; work after "
                            f"the run is untested: rerun the tests in a checkout of {targets} at merge.commit (a "
                            "follow-up commit after the merge: set the evidence phase back to `implementing`, "
                            "commit, rerun the tests, then advance again)")
        return problems
    return [f"merge.commit {ctx.merge_commit[:12]} is not in the run's checkout or this one: rerun the tests in "
            f"a checkout of {targets}"]


def _stale(commit, tips, branches, ctx) -> str:
    if not tips:
        return f"none of the evidence branches ({', '.join(branches)}) exists in the run's checkout"
    tip = ", ".join(f"{b} is at {h[:12]}" for b, h in tips.items())
    if ctx.fresh == "ancestor":
        return f"the run is on {commit[:12]}, which is not in the history of branch {tip} ({AMEND_WAY_OUT})"
    return f"the run is on {commit[:12]} but branch {tip}; rerun the tests on the current commit"


def run_problems(data, ctx, branches, remote: bool = False) -> list[str]:
    """Why a run record is not proof that the tests passed on the branch as it stands. Empty: valid.

    A `source: run` record is what `delivery.py test run` writes after executing the registered command.
    `remote` takes a `test record` (CI or another environment) instead, for the `remote_only` exception.
    `ctx.fresh` is "strict" (the commit is the branch tip: claiming or advancing a phase) or "ancestor" (the
    commit is in the branch's history: the commit hook, so committing after a run stays possible).
    """
    if not isinstance(data, dict):
        return ["no such run record"]
    problems = []
    if remote:
        if data.get("source") != "recorded":
            problems.append("not a recorded run (`test record --env ...`)")
        if not data.get("env"):
            problems.append("a recorded run needs --env, where it ran")
    elif data.get("source") != "run":
        problems.append("not run by loome (source "
                        f"{data.get('source')!r}): only `delivery.py test run` makes a record the gate accepts")
    if data.get("expect") == "fail":
        problems.append("a red run (expect fail) does not prove the tests pass")
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    if data.get("outcome") != "passed":
        problems.append(f"outcome {data.get('outcome')!r}, not passed")
    if not remote and data.get("exit_code") != 0:
        problems.append(f"exit code {data.get('exit_code')!r}, not 0")
    if (counts.get("total") or 0) - (counts.get("skipped") or 0) <= 0:
        problems.append("no test was executed (zero tests, or all skipped)" + (
            "" if counts else f"; the output gave no counts: check delivery.tests.{data.get('repo') or '<repo>'}.count"))
    if (counts.get("failed") or 0) + (counts.get("errors") or 0) > 0:
        problems.append("the run reports failures")
    if not remote:
        if data.get("dirty"):
            problems.append("the run was on uncommitted changes")
        if data.get("changed_during_run"):
            problems.append("HEAD or the tracked files changed while the tests ran")
        if not data.get("log"):
            problems.append("the run has no log")
    verifies = getattr(ctx.runs, "verifies", None)
    if not ctx.requirement_id:
        problems.append("the evidence has no requirement_id, so what the run verifies cannot be checked")
    elif verifies:
        verdict = verifies(data, ctx.requirement_id)
        if verdict is None:
            problems.append(f"the requirement {ctx.requirement_id} is not in the store, so what the run verifies "
                            "cannot be checked")
        elif not verdict:
            problems.append(f"the run verifies {', '.join(data.get('verifies') or []) or 'nothing'}, not this "
                            f"requirement ({ctx.requirement_id}) or an item under it")
    return problems + commit_problems(data, ctx, branches)


def evidence_repos(combined: dict) -> tuple[list[str], dict]:
    """(repo ids to test, {skipped id: reason}). The evidence names repositories as the keys of any item's
    `fingerprints` and of `specs.reports`; a report with a non-empty `not_applicable` reason skips its repo."""
    ids, skipped = set(), {}
    for item in combined.values():
        if isinstance(item, dict):
            for key in ("fingerprints", "reports"):
                if isinstance(item.get(key), dict):
                    ids |= {k for k in item[key] if isinstance(k, str) and k}
    reports = (combined.get("specs") or {}).get("reports") if isinstance(combined.get("specs"), dict) else None
    for name, rep in (reports.items() if isinstance(reports, dict) else ()):
        reason = rep.get("not_applicable") if isinstance(rep, dict) else None
        if isinstance(reason, str) and reason.strip():
            skipped[name] = reason.strip()
    return sorted(ids - set(skipped)), skipped


def required_pairs(repos, item_repo, branches) -> list[tuple]:
    """(repo, branch) pairs that each need a valid run or an exception. One repo (or none named): every listed
    branch of it. Several repos: each repo, and each listed branch in whichever repo holds it (the branch name
    cannot say which repo that is, so the same name in two repos is not told apart)."""
    if len(repos) >= 2:
        return [(r, None) for r in repos] + [(None, b) for b in branches]
    repo = repos[0] if repos else item_repo
    return [(repo, b) for b in branches] or [(repo, None)]


def check_test_runs(ctx, repos=(), skipped=None) -> None:
    """The `tests` and `regression_test` evidence must cite a valid loome run (`runs`: TR aliases) for every
    required (repo, branch) pair, or carry an `exception` for it (docs/stages.md)."""
    item, gate = ctx.item, ctx.gate
    named = item.get("repo") if isinstance(item.get("repo"), str) and item.get("repo") else None
    if not ctx.branches:
        raise GateError("gate", f"{gate}: the evidence needs `branches` (the branches the tests ran on) from "
                                "`verified` on; without them no run can be compared with the branch")
    pairs = required_pairs(list(repos), named, ctx.branches)
    several = ctx.several = len(repos) >= 2
    errors = []
    for repo, branch in pairs:
        err = _match(ctx, repo, branch, several)
        if err:
            where = " ".join(x for x in (f"repo {repo}" if several and repo else "",
                                         f"branch {branch}" if branch and (several or len(ctx.branches) > 1) else "") if x)
            errors.append(f"{where}: {err}" if where else err)
    if errors:
        multi = (f" [the evidence names {len(repos)} repositories ({', '.join(repos)}) in fingerprints or "
                 "specs.reports: each needs its own run, whose `repo` is that id, or its own exception with `repo`]"
                 if len(repos) >= 2 else "")
        raise GateError("gate", f"{gate}: " + " | ".join(dict.fromkeys(errors)) + multi)
    if ctx.uncompared and ctx.fresh == "strict" and not ctx.late:
        add = " ".join(f"--root {r}=<checkout>" for r in dict.fromkeys(r for _, r in ctx.uncompared))
        raise GateError("gate", f"{gate}: {', '.join(a for a, _ in ctx.uncompared)} could not be compared with any "
                                f"checkout of its repository (the gate ran outside it, or the checkout lacks the "
                                f"branch): run it from the repository or add {add}")
    if ctx.notes is not None:
        ctx.notes.extend(f"{gate} skipped {r}: not applicable ({why})" for r, why in (skipped or {}).items())


def _exception_for(ctx, repo, branch, multi):
    exc = ctx.item.get("exception")
    entries = exc if isinstance(exc, list) else [] if exc is None else [exc]
    if not multi:
        return entries[0] if entries else None
    for e in entries:
        if isinstance(e, dict) and ((repo and e.get("repo") == repo)
                                    or (branch and branch in (e.get("branches") or []))):
            return e
    return None


def _match(ctx, repo, branch, multi):
    """None when the pair is covered, else why not."""
    gate, runs = ctx.gate, ctx.runs
    bs = [branch] if branch else ctx.branches
    exc = _exception_for(ctx, repo, branch, multi)
    if exc is not None:
        return _exception_problem(ctx, exc, repo or (exc.get("repo") if isinstance(exc, dict) else None), bs, repo)
    aliases = ctx.item.get("runs")
    if not (isinstance(aliases, list) and aliases and all(isinstance(a, str) for a in aliases)):
        return (f"a hand-written 'passed' is not evidence. Run `{ctx.hint(repo)}` (or --item <ref> / --diff <base> "
                f"instead of --full) and list the TR alias in {gate}.runs. With no registered test command, or "
                "tests that run only elsewhere, add an `exception` (kind, reason, approved_by, approved_at; "
                "docs/stages.md)")
    if runs is None:
        return "the run records cannot be read, so no run can be accepted"
    found = []
    for alias in aliases:
        data = runs.get(alias)
        if repo and isinstance(data, dict) and data.get("repo") != repo:
            found.append(f"{alias}: is a run of repo {data.get('repo')!r}, not {repo!r}")
            continue
        ctx.scope(data.get("repo") if isinstance(data, dict) and data.get("repo") else repo)
        problems = run_problems(data, ctx, bs)
        if not problems:
            if not ctx.compared:
                ctx.uncompared.append((alias, ctx.repo or "<repo>"))
            return None
        found.append(f"{alias}: {'; '.join(problems)}")
    return f"no valid loome test run ({' | '.join(found)}). Run `{ctx.hint(repo)}`"


def _exception_problem(ctx, exc, repo, bs, only_repo):
    gate, runs = ctx.gate, ctx.runs
    if not (isinstance(exc, dict) and exc.get("kind") in EXCEPTION_KINDS
            and all(isinstance(exc.get(k), str) and exc[k].strip() for k in ("reason", "approved_by", "approved_at"))):
        return (f"{gate}.exception needs kind ({' or '.join(EXCEPTION_KINDS)}), reason, approved_by (the person "
                "who agreed) and approved_at")
    if exc["kind"] == "no_registered_command":
        if not (isinstance(repo, str) and repo):
            return f"{gate}.exception no_registered_command needs {gate}.repo"
        state = runs.registered(repo) if runs is not None else None
        if state is None:
            return (f"{gate}.exception no_registered_command cannot be accepted: the project config was not read "
                    f"here, or delivery.tests is not an object, or delivery.tests.{repo} is unusable, so it is not "
                    f"known that {repo} has no test command (run the gate in the project, or pass --config)")
        if state:
            return (f"delivery.tests.{repo} has a registered command, so the tests must run: `{ctx.hint(repo)}`")
    else:
        aliases = ctx.item.get("runs") if isinstance(ctx.item.get("runs"), list) else []
        if not aliases:
            return (f"{gate}.exception remote_only needs {gate}.runs: a recorded run "
                    "(`delivery.py test record --env ... --commit <HEAD>`) of the current commit")
        if runs is None:
            return "the run records cannot be read, so no run can be accepted"
        found = []
        for alias in aliases:
            data = runs.get(alias)
            if only_repo and isinstance(data, dict) and data.get("repo") != only_repo:
                found.append(f"{alias}: is a run of repo {data.get('repo')!r}, not {only_repo!r}")
                continue
            problems = run_problems(data, ctx, bs, remote=True)
            if not problems:
                if not ctx.compared:
                    ctx.uncompared.append((alias, ctx.repo or "<repo>"))
                break
            found.append(f"{alias}: {'; '.join(problems)}")
        else:
            return f"no valid recorded run ({' | '.join(found)})"
    if ctx.notes is not None:
        note = (f"{gate} exception {exc['kind']}{' of ' + repo if repo else ''}: {exc['reason'].strip()} "
                f"(approved by {exc['approved_by']}, {exc['approved_at']})")
        if note not in ctx.notes:
            ctx.notes.append(note)
    return None


def _has_result(value) -> bool:
    """A benchmark result: a number (0 counts), or non-empty text, list or object."""
    if isinstance(value, bool):
        return False
    return isinstance(value, (int, float)) or (isinstance(value, (str, list, dict)) and bool(value))


def _has_pages(ui_basis):
    return bool(ui_basis.get("pages"))


def check_ui_evidence(gates, combined, base_dir=None):
    """Validate UI evidence content and cross-check it against ui_basis.

    Relative proposal paths resolve against base_dir; without base_dir they must be absolute.
    """
    ui_basis = combined.get("ui_basis", {})
    has_pages = _has_pages(ui_basis)
    if "ui_basis" in gates:
        require(ui_basis.get("pages") or ui_basis.get("no_ui_reason"),
                "ui_basis must list page design bases or give no_ui_reason")
        require(not (has_pages and ui_basis.get("no_ui_reason")), "ui_basis cannot list pages and claim no UI")
        if has_pages:
            pages = ui_basis["pages"]
            values = pages.values() if isinstance(pages, dict) else pages
            require(all(isinstance(v, str) and v.strip() for v in values),
                    "ui_basis.pages entries must name a design or PRD node")
            cards = [c for c in ui_basis.get("task_cards", []) if c.get("frontend")]
            require(cards, "ui_basis with pages needs frontend task_cards")
            for card in cards:
                for field in TASK_CARD_FIELDS:
                    require(card.get(field), f"Task card {card.get('task', '?')} missing {field}")
                acceptance = card["acceptance"]
                require(isinstance(acceptance, str) and any(w in acceptance.lower() for w in COMPARE_WORDS),
                        f"Task card {card.get('task', '?')} acceptance must say 'compare against <node>' (or 对照 <node>)")
    for gate in ("render", "design_check", "proposals"):
        if gate in gates and has_pages:
            require(not combined.get(gate, {}).get("no_ui_reason"), f"{gate} cannot claim no UI when ui_basis lists pages")
    if "render" in gates:
        item = combined.get("render", {})
        require(item.get("no_ui_reason") or (isinstance(item.get("case_count"), int) and item["case_count"] > 0),
                "Render evidence needs case_count>0 or no_ui_reason")
    if "design_check" in gates:
        item = combined.get("design_check", {})
        require(item.get("no_ui_reason") or (item.get("complete") is True and item.get("unresolved_omissions") == 0),
                "Design comparison must be complete with zero unresolved omissions")
    if "proposals" in gates:
        item = combined.get("proposals", {})
        if not item.get("no_ui_reason"):
            require(item.get("path"), "Proposals evidence needs the proposal table path")
            path = Path(item["path"])
            if not path.is_absolute():
                require(base_dir is not None, "proposals.path must be absolute when not checked from an evidence file")
                path = Path(base_dir) / path
            require(path.is_file(), f"Proposal table not found: {item['path']}")


PROTOTYPE_BRANCH_PREFIX = "proto/"


def check_handoff(item: dict) -> None:
    """The prototype handoff (docs/prototype-flow.md): the prototype branch, the acceptance
    cases that bind engineering, and no product decision left open. `delivery.py gate advance`
    also counts open product decisions in the store; this checks the evidence as written."""
    branch = item.get("prototype_branch")
    require(isinstance(branch, str) and branch.startswith(PROTOTYPE_BRANCH_PREFIX)
            and len(branch) > len(PROTOTYPE_BRANCH_PREFIX),
            f"handoff.prototype_branch must be a {PROTOTYPE_BRANCH_PREFIX}<name> branch")
    cases = item.get("acceptance_cases")
    require(isinstance(cases, int) and not isinstance(cases, bool) and cases > 0,
            "handoff.acceptance_cases must count the acceptance cases (more than 0)")
    require(item.get("open_product_decisions") == 0,
            "handoff.open_product_decisions must be 0: settle or reject every open product decision first")


def read_evidence(path) -> dict:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise GateError("invalid", f"cannot read evidence {p}: {exc}")
    except ValueError as exc:
        raise GateError("invalid", f"evidence {p} is not valid JSON: {exc}")
    require(isinstance(data, dict), f"evidence {p} must be a JSON object", "invalid")
    return data


def check(evidence_path, phase=None, work_type=None, resolve=None, runs=None,
          fresh: str = "strict", here=None) -> tuple[bool, str, str]:
    """Return (ok, message, phase) for the gates of `phase` against an evidence file.

    The evidence file holds {"requirement_id", "phase", "kind", "branches", "evidence": {gate: item}}.
    `resolve(requirement_id)` gives the review gate (acceptance.resolver); it is asked only for a phase
    that needs acceptance, and without it a person accepts. `kind: "bug"` adds the bug gates. Relative paths resolve against the file's directory.
    `runs` (testing.RunLookup) reads the test run records the `tests` gate cites; by default the current store and config.
    """
    data = read_evidence(evidence_path)
    phase = phase or data.get("phase")
    if not phase:
        return False, 'No phase given and evidence file has no "phase"', ""
    work_type = work_type or data.get("kind")
    evidence, accept, notes = data.get("evidence", {}), "required", []
    try:
        if runs is None and any(g in TEST_RUN_GATES for g in gates_for(phase, work_type)):
            import testing  # only when a test gate applies: it reads the store and the project config
            runs = testing.RunLookup.open(cwd=parse_roots(here)[0])
        # A person's acceptance is enough under either gate.
        if (resolve and "human_acceptance" in GATES.get(phase, ())
                and evidence.get("human_acceptance", {}).get("status") != "passed"):
            accept = resolve(data.get("requirement_id"))
        check_gate_contents(phase, evidence, base_dir=Path(evidence_path).parent, work_type=work_type, accept=accept,
                            runs=runs, branches=data.get("branches"), requirement_id=data.get("requirement_id"),
                            notes=notes, fresh=fresh, here=here)
    except GateError as exc:
        return False, f"BLOCK {phase}: {exc}", phase
    shown = ", ".join(gates_for(phase, work_type, accept)) or "no gates"
    return True, f"PASS {phase}: {shown}" + "".join(f" [{n}]" for n in notes), phase


def next_state(current: str, requested: str, rework_reason: str | None) -> None:
    """Allowed moves: one phase forward, or back to implementing with a reason."""
    require(current in PHASES and requested in PHASES, "Unknown phase", "invalid")
    if requested == "implementing" and PHASES.index(current) > PHASES.index("implementing"):
        require(rework_reason, "Going back to implementing needs --rework-reason", "usage")
        return
    require(PHASES.index(requested) == PHASES.index(current) + 1,
            f"Illegal phase transition {current} -> {requested}; phases advance one at a time", "state")


def _pre_release_label(item: dict) -> str:
    return item.get("full_number") or item.get("number") or item.get("alias") or item.get("id") or "?"


def _format_pre_release_item(item: dict) -> str:
    base = f"{_pre_release_label(item)} ({item.get('status', '?')}): {item.get('title') or ''}".rstrip()
    trigger = item.get("trigger")
    return f"{base} [trigger: {trigger}]" if trigger else base


def check_pre_release(phase: str, pre_release: dict | None) -> tuple[str | None, list[str]]:
    """Evaluate pre-release and completion-blocker gates for `phase` against `collect_pre_release_items` output.

    Returns `(block_message_or_None, warn_lines)`:
    - `released`: open `blocks_release` (hard) items block; open `warns_release` (soft) and
      open `blocks_completion` items emit warnings without blocking.
    - `completed`: open `blocks_release` (hard) AND open `blocks_completion` items block;
      open `warns_release` (soft) items emit warnings without blocking.
    - `merged`: neither blocks, but BOTH open hard and open soft items emit prominent warnings so the
      agent sees them before merging.
    - Any open item whose mode is still unconfirmed (`confirmed == False`) also emits a warning.
    """
    if not pre_release or phase not in PRE_RELEASE_PHASES:
        return None, []
    open_hard = pre_release.get("open_hard") or []
    open_soft = pre_release.get("open_soft") or []
    open_completion = pre_release.get("open_completion") or []
    unconfirmed = pre_release.get("unconfirmed") or []
    warns: list[str] = []
    block_parts: list[str] = []

    if phase in PRE_RELEASE_BLOCK_PHASES:
        if open_hard:
            details = "; ".join(_format_pre_release_item(i) for i in open_hard)
            block_parts.append(f"open hard pre-release blocker(s) (blocks_release): {details}")
        if phase == "completed" and open_completion:
            details = "; ".join(_format_pre_release_item(i) for i in open_completion)
            block_parts.append(f"open post-release completion blocker(s) (blocks_completion): {details}")
        elif phase == "released":
            for item in open_completion:
                warns.append(
                    f"WARN completion blocker (blocks_completion — will block completed): "
                    f"{_format_pre_release_item(item)}"
                )
        for item in open_soft:
            warns.append(f"WARN pre-release (soft/warns_release): {_format_pre_release_item(item)}")
    elif phase in PRE_RELEASE_WARN_PHASES:
        for item in open_hard:
            warns.append(f"WARN pre-release (hard/blocks_release — will block release): {_format_pre_release_item(item)}")
        for item in open_soft:
            warns.append(f"WARN pre-release (soft/warns_release): {_format_pre_release_item(item)}")

    wi_info = pre_release.get("work_item") or pre_release.get("iteration")
    wi_info = wi_info if isinstance(wi_info, dict) else {}
    wi_ref = _pre_release_label(wi_info) if wi_info else "<work_item>"
    for item in unconfirmed:
        item_ref = _pre_release_label(item)
        warns.append(
            f"WARN pre-release mode unconfirmed for {item_ref} "
            f"(currently {item.get('mode')}/{item.get('rel')}): confirm hard vs soft via "
            f"`delivery.py work-item link {item_ref} blocks_release|warns_release {wi_ref}`"
        )
    return ("; ".join(block_parts) if block_parts else None), warns


def evaluate_release_checks_gate(evidence_path: str, phase: str, *,
                                 checks_path: str | None = None,
                                 db=None) -> tuple[list[str], list[str]]:
    """Evaluate declarative `release-checks.json` (if present) for `released` or `completed`.

    When no `release-checks.json` exists and `--checks` was not passed, returns `([], [])`
    so existing flows remain unchanged. When `--checks` is passed explicitly, the manifest must exist.
    """
    if phase not in PRE_RELEASE_BLOCK_PHASES:
        return [], []
    import release_checks as rc_mod  # noqa: PLC0415 - lazy import keeps gates.py lightweight

    mpath = rc_mod.resolve_manifest_path(evidence_path, checks_path)
    manifest = rc_mod.load_manifest(mpath, required=checks_path is not None)
    if manifest is None:
        return [], []
    evidence_data = read_evidence(evidence_path)
    blocks, warns = rc_mod.evaluate_checks(phase, manifest, evidence_data, db=db)
    if blocks:
        full_block = f"BLOCK {phase}: open release check(s): " + "; ".join(blocks)
        extra = {"release_checks": {"path": str(mpath), "blocked": blocks},
                 **({"warnings": warns} if warns else {})}
        raise GateError("gate", full_block, extra=extra)
    return blocks, warns


def valid_work_item_ref(val) -> str | None:
    """Return stripped non-empty, non-leading-dash string reference, or None if invalid."""
    if isinstance(val, str):
        cleaned = val.strip()
        if cleaned and not cleaned.startswith("-"):
            return cleaned
    return None


def evaluate_pre_release_gate(db, evidence_path: str, phase: str, *,
                              work_item: str | None = None,
                              iteration: str | None = None) -> tuple[dict | None, list[str]]:
    """Resolve the target work_item and evaluate pre-release gates for `gate check` / `check_gate.py`.

    - Explicit `--work-item` is strictly validated (exit 2 on invalid syntax/non-work_item, exit 1 if missing/ambiguous).
    - Fallback `evidence["requirement_id"]` is strictly guarded against non-strings and leading `-` so it never
      crashes with `TypeError` or `DataError("usage")`, and NEVER silently fails open on `ambiguous` during
      `released`/`completed`.
    """
    target_arg = work_item if work_item is not None else iteration
    if target_arg is not None:
        explicit_ref = valid_work_item_ref(target_arg)
        if explicit_ref is None:
            raise GateError("usage", f"invalid --work-item reference: {target_arg!r}")
    else:
        explicit_ref = None

    if phase not in PRE_RELEASE_PHASES:
        return None, []

    import data as data_mod  # noqa: PLC0415 - lazy import keeps gates.py lightweight outside pre-release phases
    import work_items as work_items_mod  # noqa: PLC0415

    if explicit_ref is not None:
        try:
            it = db.get(explicit_ref)
        except data_mod.DataError as exc:
            if exc.code == "ambiguous":
                raise GateError(
                    "ambiguous",
                    f"BLOCK {phase}: --work-item {explicit_ref!r} is ambiguous; pass an exact work item number, alias or ID",
                ) from exc
            if exc.code == "not_found":
                raise GateError("gate", f"BLOCK {phase}: --work-item {explicit_ref!r} not found") from exc
            if exc.code in ("uninitialized", "usage"):
                raise GateError(
                    "gate",
                    f"BLOCK {phase}: data store is not available for --work-item {explicit_ref!r} ({exc})",
                ) from exc
            raise
        if it.get("kind") != "work_item":
            raise GateError("usage", f"--work-item {explicit_ref!r} is a {it.get('kind')}, not a work_item")
    else:
        rid = read_evidence(evidence_path).get("requirement_id")
        if rid is None or (isinstance(rid, str) and not rid.strip()):
            return None, []
        ref = valid_work_item_ref(rid)
        if ref is None:
            if phase in PRE_RELEASE_BLOCK_PHASES:
                raise GateError(
                    "invalid",
                    f"BLOCK {phase}: evidence requirement_id {rid!r} is invalid for pre-release gate lookup; "
                    f"fix requirement_id or pass --work-item <ref>",
                )
            return None, [
                f"WARN pre-release: skipped pre-release lookup because evidence requirement_id {rid!r} is invalid; "
                f"pass --work-item <ref> to check pre-release items"
            ]
        try:
            it = db.get(ref)
        except data_mod.DataError as exc:
            if exc.code in ("uninitialized", "not_found", "usage"):
                return None, []
            if exc.code == "ambiguous":
                if phase in PRE_RELEASE_BLOCK_PHASES:
                    raise GateError(
                        "ambiguous",
                        f"BLOCK {phase}: requirement_id {ref!r} is ambiguous and cannot verify pre-release gates; "
                        f"pass --work-item <ref> to disambiguate",
                    ) from exc
                return None, [
                    f"WARN pre-release: requirement_id {ref!r} is ambiguous; "
                    f"pass --work-item <ref> to check pre-release items"
                ]
            raise
        if it.get("kind") != "work_item":
            return None, []

    pre = work_items_mod.collect_pre_release_items(db, it)
    block_msg, pre_warns = check_pre_release(phase, pre)
    if block_msg:
        full_block = f"BLOCK {phase}: {block_msg}"
        extra = {"pre_release": pre, **({"warnings": pre_warns} if pre_warns else {})}
        raise GateError("gate", full_block, extra=extra)
    return pre, pre_warns
