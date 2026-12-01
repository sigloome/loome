"""Competing SEL-1..SEL-12 test-selection variants for Track B benchmarking.

Compares three policies for combining changed/mapped/scoped tests with
`smoke`, `risk:<tag>`, `last_failures`, `quarantine`, and `unmapped` handling:
  - S1_union_silent: unions smoke/risk/last_failures silently even when all changed
    sources are unmapped (risk: smoke masks missing test coverage, breaking SEL-12).
  - S2_strict_unmapped_error: raises empty_selection whenever ANY source is unmapped,
    even if risk/map/scopes already matched other changed sources (risk: false blocks).
  - S3_rubric_sel12_calibrated: full SEL-1..SEL-12 semantics — unions SEL-2/4/5/6,
    filters quarantine (SEL-8, always reported), reports risk_omitted (SEL-11), and
    raises empty_selection (SEL-12) when no direct change-covering test (changed, map,
    scopes, or risk:<tag>) matched while `unmapped` is non-empty (smoke/last_failures
    alone never mask missing mappings).
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

LOOME_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(LOOME_ROOT / "core" / "delivery-workflow"))
from testing import glob_re, matches  # noqa: E402


def _eval_base(scenario: dict) -> dict:
    """Common inputs shared by all three variants."""
    rc = scenario["config"]
    changed = list(scenario["changed"])
    test_files = list(scenario["test_files"])
    test_tags = scenario.get("test_tags", {})  # {path: {"smoke": bool, "risk": [tags], "aliases": [str]}}
    last_failures = set(scenario.get("last_failures", []))
    quarantine_globs = rc.get("quarantine") or []
    quarantined = sorted(tf for tf in test_files if matches(tf, quarantine_globs))
    quarantine = set(quarantined)
    risk_rules = rc.get("risk") or []
    scoped_items = scenario.get("scoped_items", [])  # [{"alias": ..., "scopes": [...]}]

    triggers = [p for p in changed if matches(p, rc.get("full_triggers"))]
    if triggers:
        return {
            "mode": "full",
            "full_reason": triggers,
            "files": [],
            "sel_reasons": {},
            "unmapped": [],
            "quarantined": quarantined,
            "risk_omitted": 0,
            "error": None,
        }

    test_set = set(test_files)
    ignore = rc.get("ignore") or []
    deleted = set(scenario.get("deleted", []))
    reasons: dict[str, list[str]] = {}
    sel_ids: dict[str, set[str]] = {}

    def add(path: str, sel_id: str, why: str) -> bool:
        if path in quarantine or path not in test_set:
            return False
        reasons.setdefault(path, []).append(why)
        sel_ids.setdefault(path, set()).add(sel_id)
        return True

    sources: list[str] = []
    for path in changed:
        if path in test_set:
            add(path, "SEL-2", "changed")
        elif path not in deleted and not matches(path, ignore):
            sources.append(path)

    unmapped: list[str] = []
    for path in sources:
        mapped = False
        for rule in rc.get("map", []):
            m = re.fullmatch(rule["from"], path)
            if not m:
                continue
            target = m.expand(rule["to"])
            if target in test_set and add(target, "SEL-2", f"maps from {path}"):
                mapped = True
        if not mapped:
            unmapped.append(path)

    # Item scopes (SEL-2)
    covered_by_scope: set[str] = set()
    for item in scoped_items:
        alias = item["alias"].upper()
        hit_paths = [p for p in sources if any(
            (s.split(":", 1)[1] in ("", "**") or glob_re(s.split(":", 1)[1]).match(p))
            for s in item.get("scopes", []) if ":" in s and s.split(":", 1)[0] == scenario["repo"]
        )]
        if not hit_paths:
            continue
        for tf in test_files:
            aliases = {a.upper() for a in test_tags.get(tf, {}).get("aliases", [])}
            if alias in aliases and add(tf, "SEL-2", f"names {alias}, whose scope has the change"):
                covered_by_scope.update(hit_paths)
    unmapped = [p for p in unmapped if p not in covered_by_scope]

    # Risk tags hit by changed sources (SEL-6)
    hit_risk_tags: set[str] = set()
    for path in sources:
        for rr in risk_rules:
            if glob_re(rr["glob"]).match(path):
                hit_risk_tags.update(rr.get("tags", []))

    direct_files = set(reasons)  # SEL-2 files before smoke/last_failures/risk

    risk_matched_files: set[str] = set()
    all_risk_files = {tf for tf in test_files if test_tags.get(tf, {}).get("risk") and tf not in quarantine}
    for tf in test_files:
        tf_risk = set(test_tags.get(tf, {}).get("risk", []))
        overlap = sorted(tf_risk & hit_risk_tags)
        if overlap and add(tf, "SEL-6", f"risk tag {', '.join(overlap)}"):
            risk_matched_files.add(tf)

    # Last failures (SEL-4)
    for tf in sorted(last_failures):
        if tf in test_set:
            add(tf, "SEL-4", "failed in last run")

    # Smoke set (SEL-5)
    for tf in test_files:
        if test_tags.get(tf, {}).get("smoke"):
            add(tf, "SEL-5", "smoke")

    quarantined_present = sorted(quarantine & test_set)
    selected_risk = {tf for tf in reasons if tf in all_risk_files}
    risk_omitted = len(all_risk_files - selected_risk)

    return {
        "mode": "diff",
        "files": sorted(reasons),
        "reasons": {k: reasons[k] for k in sorted(reasons)},
        "sel_reasons": {k: sorted(sel_ids[k]) for k in sorted(sel_ids)},
        "unmapped": unmapped,
        "quarantined": quarantined_present,
        "risk_omitted": risk_omitted,
        "direct_or_risk_count": len(direct_files | risk_matched_files),
        "error": None,
    }


def s1_union_silent(scenario: dict) -> dict:
    res = _eval_base(scenario)
    if res["mode"] == "full":
        return res
    if not res["files"]:
        res["error"] = "empty_selection"
    return res


def s2_strict_unmapped_error(scenario: dict) -> dict:
    res = _eval_base(scenario)
    if res["mode"] == "full":
        return res
    if not res["files"] or res["unmapped"]:
        res["error"] = "empty_selection"
    return res


def s3_rubric_sel12_calibrated(scenario: dict) -> dict:
    res = _eval_base(scenario)
    if res["mode"] == "full":
        return res
    # SEL-12: empty selection OR only smoke/last_failures selected while unmapped sources exist.
    if not res["files"] or (res["unmapped"] and res["direct_or_risk_count"] == 0):
        res["error"] = "empty_selection"
    return res


VARIANTS = {
    "S1_union_silent": s1_union_silent,
    "S2_strict_unmapped_error": s2_strict_unmapped_error,
    "S3_rubric_sel12_calibrated": s3_rubric_sel12_calibrated,
}
