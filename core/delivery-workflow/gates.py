"""Stage gates: which evidence each engineering phase needs (docs/stages.md).

The content checks are the workspace's (records.check_gate_contents) unchanged, plus
the bug evidence keys. Advancing a phase also maps it to the work-item status.
Python standard library only.
"""

from __future__ import annotations

import fnmatch
import json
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
TASK_CARD_FIELDS = ("ui_section", "design_ref", "acceptance")
COMPARE_WORDS = ("对照", "compare against")


class GateError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def require(condition, message, code="gate"):
    if not condition:
        raise GateError(code, message)


def review_gate(policies: dict, iterations) -> str:
    """Who accepts work of these iteration records: `required` (a person) or `auto` (loome).

    Per iteration: its own `review_gate` field, else the first rule whose `when.iteration` globs match
    its number, alias or requirement ids, else `default`. One `required` is enough. No iteration, or no
    policy: `required`. `human_acceptance_before_merge` is the older key, read when `review_gate` is absent.
    """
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
        globs = when.get("iteration") if isinstance(when, dict) and set(when) == {"iteration"} else None
        require(isinstance(globs, list) and globs and all(isinstance(g, str) and g for g in globs)
                and rule.get("gate") in REVIEW_GATES,
                f"{where} rule needs when.iteration (a list of globs) and gate (required or auto): {rule!r}", "invalid")
    modes = set()
    for rec in iterations:
        data = rec["data"]
        own = data.get("review_gate")
        require(own is None or own in REVIEW_GATES, f"review_gate {own!r} must be required or auto", "invalid")
        names = [n for n in (rec.get("number"), rec.get("alias"), *(data.get("legacy") or [])) if n]
        modes.add(own or next((r["gate"] for r in rules for g in r["when"]["iteration"]
                               if any(fnmatch.fnmatchcase(n, g) for n in names)), policy["default"]))
    return "auto" if modes == {"auto"} else "required"


def gates_for(phase: str, work_type: str | None = None, accept: str = "required") -> tuple[str, ...]:
    gates = GATES.get(phase, ())
    if accept == "auto":
        gates = tuple("agent_acceptance" if g == "human_acceptance" else g for g in gates)
    if work_type == "bug":
        gates = gates + tuple(g for g in BUG_GATES.get(phase, ()) if g not in gates)
    return gates


def check_gate_contents(phase: str, combined: dict, base_dir=None, work_type: str | None = None,
                        accept: str = "required") -> None:
    """Check gate evidence content; repository freshness is not checked here."""
    require(phase in PHASES, f"Unknown phase {phase!r}", "invalid")
    gates = gates_for(phase, work_type, accept)
    for gate in gates:
        item = combined.get(gate, {})
        require(item.get("status") == "passed" and bool(item.get("evidence")), f"Missing evidence: {gate}")
        if gate == "human_acceptance":
            require(item.get("person") and item.get("confirmed_at"), "Human acceptance must identify person and time")
        if gate == "agent_acceptance":
            require(item.get("verifier") and item.get("confirmed_at"),
                    "Agent acceptance must identify its verifier (not the implementing agent) and time")
        if gate == "handoff":
            check_handoff(item)
        if gate == "tests":
            require(isinstance(item.get("test_count"), int) and item["test_count"] > 0, "Zero tests is not passing")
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


def check(evidence_path, phase=None, work_type=None, resolve=None) -> tuple[bool, str, str]:
    """Return (ok, message, phase) for the gates of `phase` against an evidence file.

    The evidence file holds {"requirement_id", "phase", "kind", "branches", "evidence": {gate: item}}.
    `resolve(requirement_id)` gives the review gate (acceptance.resolver); it is asked only for a phase
    that needs acceptance, and without it a person accepts. `kind: "bug"` adds the bug gates. Relative paths resolve against the file's directory.
    """
    data = read_evidence(evidence_path)
    phase = phase or data.get("phase")
    if not phase:
        return False, 'No phase given and evidence file has no "phase"', ""
    work_type = work_type or data.get("kind")
    evidence, accept = data.get("evidence", {}), "required"
    try:
        # A person's acceptance is enough under either gate.
        if (resolve and "human_acceptance" in GATES.get(phase, ())
                and evidence.get("human_acceptance", {}).get("status") != "passed"):
            accept = resolve(data.get("requirement_id"))
        check_gate_contents(phase, evidence, base_dir=Path(evidence_path).parent, work_type=work_type, accept=accept)
    except GateError as exc:
        return False, f"BLOCK {phase}: {exc}", phase
    return True, f"PASS {phase}: {', '.join(gates_for(phase, work_type, accept)) or 'no gates'}", phase


def next_state(current: str, requested: str, rework_reason: str | None) -> None:
    """Allowed moves: one phase forward, or back to implementing with a reason."""
    require(current in PHASES and requested in PHASES, "Unknown phase", "invalid")
    if requested == "implementing" and PHASES.index(current) > PHASES.index("implementing"):
        require(rework_reason, "Going back to implementing needs --rework-reason", "usage")
        return
    require(PHASES.index(requested) == PHASES.index(current) + 1,
            f"Illegal phase transition {current} -> {requested}; phases advance one at a time", "state")
