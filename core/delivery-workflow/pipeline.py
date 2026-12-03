"""Automatic feedback chain pipeline configuration and resolution.

Resolves `delivery.pipeline` from:
  preset -> project overrides (.loome/config/project.json)
         -> per-check overrides (capped at the `checks` stage's mode)
         -> person overrides (env repo environments/<env>.json; tighten only)

Design: docs/design/automatic-feedback-chain.md §3 and §4.3.
Python standard library only; names no host tool.
"""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
PRESETS_DIR = HERE / "config" / "pipeline-presets"

STAGES = (
    "signals",
    "grouping",
    "intake",
    "decisions",
    "checks",
    "review_selection",
    "merge_check",
    "regression",
    "report",
)

MODES = ("off", "observe", "suggest", "enforce")
MODE_RANK = {m: i for i, m in enumerate(MODES)}

# Highest valid mode per stage (design §3.1).
MAX_MODE_BY_STAGE = {
    "signals": "observe",
    "grouping": "observe",
    "intake": "suggest",
    "decisions": "suggest",
    "checks": "enforce",
    "review_selection": "enforce",
    "merge_check": "enforce",
    "regression": "suggest",
    "report": "suggest",
}

# Stages the person layer may tighten, with their personal ceiling (design §3.3).
PERSON_MAX_MODE = {
    "signals": "observe",
    "grouping": "observe",
    "regression": "suggest",
    "report": "suggest",
}

# Environments where session transcript/hook collection is never permitted (PV-6).
NO_SESSION_ENVS = ("bot", "cloud")

PROVIDERS = ("default", "external")
DEFAULT_PRESET = "minimal@1"
DEFAULT_THRESHOLDS = {"group_count": 3, "group_sessions": 2, "window_days": 14}
DEFAULT_HYGIENE = {"stale_telemetry_days": 30, "stale_work_days": 60, "needs_info_grace_days": 14}
DEFAULT_TRIGGER = {"min_interval_minutes": 30}
DEFAULT_DESTINATION = "origin"

PROJECT_KEYS = {"preset", "stages", "checks", "thresholds", "thresholds_by_kind", "hygiene", "trigger", "signals", "person_approval"}
SIGNAL_KINDS = (
    "tool_error", "permission", "nudge", "correction", "bot_failure",
    "test_failure", "flake", "review_finding", "decision_conflict",
)
PERSON_KEYS = {"stages", "sessions"}
STAGE_KEYS_BASE = {"mode", "provider", "since"}
STAGE_KEYS_REPORT = STAGE_KEYS_BASE | {"destination"}
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PRESET_ID_RE = re.compile(r"^([a-z][a-z0-9_-]*)@(\d+)$")


def _valid_iso_date(value) -> bool:
    if not isinstance(value, str) or not ISO_DATE_RE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def load_presets(presets_dir: Path | None = None) -> dict[str, dict]:
    """Load versioned preset data files from config/pipeline-presets/."""
    directory = presets_dir or PRESETS_DIR
    out: dict[str, dict] = {}
    if not directory.is_dir():
        return out
    for path in sorted(directory.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("id"), str):
            out[data["id"]] = data
    return out


def newer_preset(preset_id: str, presets: dict[str, dict]) -> dict | None:
    """Return the newest higher version of the same preset family and what changes, or None."""
    m = PRESET_ID_RE.match(preset_id or "")
    if not m or preset_id not in presets:
        return None
    family, ver = m.group(1), int(m.group(2))
    best_ver, best_id = ver, None
    for pid in presets:
        pm = PRESET_ID_RE.match(pid)
        if pm and pm.group(1) == family and int(pm.group(2)) > best_ver:
            best_ver, best_id = int(pm.group(2)), pid
    if best_id is None:
        return None
    cur_stages = presets[preset_id].get("stages") or {}
    new_stages = presets[best_id].get("stages") or {}
    changes = {}
    for stage in dict.fromkeys([*STAGES, *cur_stages, *new_stages]):
        old_mode = (cur_stages.get(stage) or {}).get("mode", "off")
        new_mode = (new_stages.get(stage) or {}).get("mode", "off")
        if old_mode != new_mode:
            changes[stage] = {"from": old_mode, "to": new_mode}
    return {"id": best_id, "changes": changes}


def load_person_layer(user_root: Path | None = None) -> tuple[dict | None, str | None, str | None, list[str]]:
    """Load person-layer `delivery.pipeline` from the user install.

    Returns (pipeline_dict_or_none, env_name, source_path_str, errors).
    Reads local/environment.json first (written by restore), falling back to
    user/environments/<env>.json when delivery.pipeline is not in environment.json.
    """
    errors: list[str] = []
    root = user_root if user_root is not None else (Path.home() / ".loome")
    env_file = root / "local" / "environment.json"
    env_data: dict = {}
    env_name: str | None = None
    if env_file.is_file():
        try:
            parsed = json.loads(env_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{env_file}: invalid JSON ({exc})")
            parsed = None
        if parsed is not None:
            if not isinstance(parsed, dict):
                errors.append(f"{env_file}: must be an object")
                return None, env_name, str(env_file), errors
            env_data = parsed
            if isinstance(parsed.get("env"), str):
                env_name = parsed["env"]

    if "delivery" in env_data and env_data["delivery"] is not None:
        delivery = env_data["delivery"]
        if not isinstance(delivery, dict):
            errors.append(f"{env_file}: delivery must be an object")
            return None, env_name, str(env_file), errors
        if "pipeline" in delivery:
            pipe = delivery["pipeline"]
            if isinstance(pipe, dict):
                return pipe, env_name, str(env_file), errors
            errors.append(f"{env_file}: delivery.pipeline must be an object")
            return None, env_name, str(env_file), errors

    # Fallback: read the landed person env file directly (e.g. edited before restore).
    target_env = env_name or "local"
    person_env = root / "user" / "environments" / f"{target_env}.json"
    if person_env.is_file():
        try:
            parsed = json.loads(person_env.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"{person_env}: invalid JSON ({exc})")
            return None, env_name, str(person_env), errors
        if not isinstance(parsed, dict):
            errors.append(f"{person_env}: must be an object")
            return None, env_name, str(person_env), errors
        delivery = parsed.get("delivery")
        if delivery is not None:
            if not isinstance(delivery, dict):
                errors.append(f"{person_env}: delivery must be an object")
                return None, env_name, str(person_env), errors
            if "pipeline" in delivery:
                pipe = delivery["pipeline"]
                if isinstance(pipe, dict):
                    return pipe, env_name or target_env, str(person_env), errors
                errors.append(f"{person_env}: delivery.pipeline must be an object")
                return None, env_name or target_env, str(person_env), errors
    return None, env_name, None, errors


def validate_person(person, env_name: str | None = None) -> list[str]:
    """Project-independent validation of a person-layer delivery.pipeline value."""
    errors: list[str] = []
    _validate_person_only(person, env_name, errors)
    return errors


def _validate_person_only(person, env_name: str | None, errors: list[str]) -> tuple[dict, bool, str]:
    """Validate person-layer pipeline config; return (valid_stage_modes, sessions_bool, sessions_source)."""
    valid_stages: dict[str, str] = {}
    sessions = False
    sessions_source = "default"
    if person is None:
        return valid_stages, sessions, sessions_source
    if not isinstance(person, dict):
        errors.append("person delivery.pipeline must be an object")
        return valid_stages, sessions, sessions_source
    if not person:
        return valid_stages, sessions, sessions_source

    unknown = sorted(set(person) - PERSON_KEYS)
    if unknown:
        errors.append(f"person delivery.pipeline: disallowed key(s) {', '.join(unknown)} "
                      f"(only {', '.join(sorted(PERSON_KEYS))} may be set in the person layer)")

    if "sessions" in person:
        val = person["sessions"]
        if not isinstance(val, bool):
            errors.append("person delivery.pipeline.sessions must be true or false")
        elif val and env_name in NO_SESSION_ENVS:
            errors.append(f"person delivery.pipeline.sessions cannot be true in {env_name!r} "
                          "environment (PV-6: bot and cloud never collect personal transcripts)")
            sessions = False
            sessions_source = f"environment:{env_name}"
        else:
            sessions = val
            sessions_source = "person"

    p_stages = person.get("stages")
    if p_stages is not None:
        if not isinstance(p_stages, dict):
            errors.append("person delivery.pipeline.stages must be an object")
        else:
            for stage, entry in sorted(p_stages.items()):
                if stage not in STAGES:
                    errors.append(f"person delivery.pipeline.stages: unknown stage {stage!r}")
                    continue
                if stage not in PERSON_MAX_MODE:
                    errors.append(f"person delivery.pipeline.stages.{stage}: person layer cannot "
                                  f"configure {stage!r} (only {', '.join(sorted(PERSON_MAX_MODE))} "
                                  "may be tightened personally)")
                    continue
                if not isinstance(entry, dict):
                    errors.append(f"person delivery.pipeline.stages.{stage} must be an object")
                    continue
                extra = sorted(set(entry) - {"mode"})
                if extra:
                    errors.append(f"person delivery.pipeline.stages.{stage}: person layer may "
                                  f"only set 'mode', not {', '.join(extra)}")
                if "mode" not in entry:
                    continue
                mode = entry["mode"]
                if not isinstance(mode, str) or mode not in MODES:
                    errors.append(f"person delivery.pipeline.stages.{stage}.mode: invalid mode "
                                  f"{mode!r} (valid: {', '.join(MODES)})")
                    continue
                if mode == "enforce":
                    errors.append(f"person delivery.pipeline.stages.{stage}.mode: person layer "
                                  "cannot set 'enforce'")
                    continue
                ceiling = PERSON_MAX_MODE[stage]
                if MODE_RANK[mode] > MODE_RANK[ceiling]:
                    errors.append(f"person delivery.pipeline.stages.{stage}.mode: {mode!r} "
                                  f"exceeds person ceiling {ceiling!r}")
                    continue
                valid_stages[stage] = mode
    return valid_stages, sessions, sessions_source


def resolve(
    project_pipeline: dict | None = None,
    person_pipeline: dict | None = None,
    *,
    env_name: str | None = None,
    presets_dir: Path | None = None,
) -> dict:
    """Resolve effective pipeline configuration with provenance, errors, and warnings."""
    presets = load_presets(presets_dir)
    errors: list[str] = []
    warnings: list[str] = []

    proj: dict = {}
    if project_pipeline is not None:
        if not isinstance(project_pipeline, dict):
            errors.append("delivery.pipeline must be an object")
        else:
            proj = project_pipeline

    if "sessions" in proj:
        errors.append("delivery.pipeline.sessions is person-layer only (set it in your env repo's "
                      "environments/<env>.json, not in project config)")
    unknown_proj = sorted(set(proj) - PROJECT_KEYS - {"sessions"})
    if unknown_proj:
        errors.append(f"delivery.pipeline: unknown key(s) {', '.join(unknown_proj)}")

    # 1. Preset layer.
    raw_preset = proj.get("preset")
    if raw_preset is None:
        preset_id = DEFAULT_PRESET
        preset_source = "default"
    elif isinstance(raw_preset, str) and raw_preset in presets:
        preset_id = raw_preset
        preset_source = "project"
    else:
        known = ", ".join(sorted(presets)) or "none"
        errors.append(f"delivery.pipeline.preset: unknown preset {raw_preset!r} (known: {known})")
        preset_id = DEFAULT_PRESET
        preset_source = "default (fallback)"

    preset_data = presets.get(preset_id) or {"stages": {}, "thresholds": DEFAULT_THRESHOLDS, "person_approval": True}
    preset_stages = preset_data.get("stages") or {}

    stages: dict[str, dict] = {}
    for stage in STAGES:
        pentry = preset_stages.get(stage) or {}
        mode = pentry.get("mode", "off")
        info: dict = {
            "mode": mode,
            "source": f"preset:{preset_id}",
            "provider": pentry.get("provider", "default"),
            "provider_source": f"preset:{preset_id}",
        }
        if stage == "report":
            info["destination"] = pentry.get("destination", DEFAULT_DESTINATION)
            info["destination_source"] = f"preset:{preset_id}"
        stages[stage] = info

    # 2. Project overrides.
    proj_stages = proj.get("stages")
    if proj_stages is not None:
        if not isinstance(proj_stages, dict):
            errors.append("delivery.pipeline.stages must be an object")
        else:
            for stage, entry in sorted(proj_stages.items()):
                if stage not in STAGES:
                    errors.append(f"delivery.pipeline.stages: unknown stage {stage!r}")
                    continue
                if not isinstance(entry, dict):
                    errors.append(f"delivery.pipeline.stages.{stage} must be an object")
                    continue
                allowed = STAGE_KEYS_REPORT if stage == "report" else STAGE_KEYS_BASE
                extra = sorted(set(entry) - allowed)
                if extra:
                    errors.append(f"delivery.pipeline.stages.{stage}: unknown key(s) {', '.join(extra)}")
                if "mode" in entry:
                    mode = entry["mode"]
                    if not isinstance(mode, str) or mode not in MODES:
                        errors.append(f"delivery.pipeline.stages.{stage}.mode: invalid mode "
                                      f"{mode!r} (valid: {', '.join(MODES)})")
                    elif MODE_RANK[mode] > MODE_RANK[MAX_MODE_BY_STAGE[stage]]:
                        errors.append(f"delivery.pipeline.stages.{stage}.mode: {mode!r} is not "
                                      f"valid for {stage!r} (max: {MAX_MODE_BY_STAGE[stage]!r})")
                    else:
                        stages[stage]["mode"] = mode
                        stages[stage]["source"] = "project"
                if "provider" in entry:
                    prov = entry["provider"]
                    if stage == "report" and prov == "external":
                        errors.append(
                            "delivery.pipeline.stages.report.provider: 'external' is not valid "
                            "for 'report' (use 'destination' to pick a tracker)"
                        )
                    elif not isinstance(prov, str) or prov not in PROVIDERS:
                        errors.append(f"delivery.pipeline.stages.{stage}.provider: must be one of "
                                      f"{', '.join(PROVIDERS)} (got {prov!r})")
                    else:
                        stages[stage]["provider"] = prov
                        stages[stage]["provider_source"] = "project"
                if "since" in entry:
                    since = entry["since"]
                    if not _valid_iso_date(since):
                        errors.append(f"delivery.pipeline.stages.{stage}.since: must be an ISO date "
                                      f"YYYY-MM-DD (got {since!r})")
                    else:
                        stages[stage]["since"] = since
                if stage == "report" and "destination" in entry:
                    dest = entry["destination"]
                    if not isinstance(dest, str) or not dest.strip():
                        errors.append("delivery.pipeline.stages.report.destination must be a non-empty string")
                    else:
                        stages[stage]["destination"] = dest.strip()
                        stages[stage]["destination_source"] = "project"

    # Cross-stage rule (§3.1): checks: enforce and review_selection: enforce require merge_check: enforce.
    if stages["merge_check"]["mode"] != "enforce":
        for dep in ("checks", "review_selection"):
            if stages[dep]["mode"] == "enforce":
                errors.append(
                    f"delivery.pipeline.stages.{dep}.mode is 'enforce', which requires "
                    f"merge_check to be 'enforce' (currently {stages['merge_check']['mode']!r})"
                )

    # Thresholds.
    thresholds = dict(preset_data.get("thresholds") or DEFAULT_THRESHOLDS)
    threshold_sources = {k: f"preset:{preset_id}" for k in DEFAULT_THRESHOLDS}
    proj_thresh = proj.get("thresholds")
    if proj_thresh is not None:
        if not isinstance(proj_thresh, dict):
            errors.append("delivery.pipeline.thresholds must be an object")
        else:
            extra = sorted(set(proj_thresh) - set(DEFAULT_THRESHOLDS))
            if extra:
                errors.append(f"delivery.pipeline.thresholds: unknown key(s) {', '.join(extra)}")
            for k in DEFAULT_THRESHOLDS:
                if k in proj_thresh:
                    v = proj_thresh[k]
                    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                        errors.append(f"delivery.pipeline.thresholds.{k} must be a positive integer")
                    else:
                        thresholds[k] = v
                        threshold_sources[k] = "project"

    # Per-kind threshold overrides (optional).
    thresholds_by_kind: dict[str, dict[str, int]] = {}
    proj_tbk = proj.get("thresholds_by_kind")
    if proj_tbk is not None:
        if not isinstance(proj_tbk, dict):
            errors.append("delivery.pipeline.thresholds_by_kind must be an object")
        else:
            for kind_name, cfg_map in sorted(proj_tbk.items()):
                if kind_name not in SIGNAL_KINDS:
                    errors.append(
                        f"delivery.pipeline.thresholds_by_kind: unknown signal kind {kind_name!r} "
                        f"(valid: {', '.join(SIGNAL_KINDS)})"
                    )
                    continue
                if not isinstance(cfg_map, dict):
                    errors.append(f"delivery.pipeline.thresholds_by_kind.{kind_name} must be an object")
                    continue
                extra = sorted(set(cfg_map) - set(DEFAULT_THRESHOLDS))
                if extra:
                    errors.append(
                        f"delivery.pipeline.thresholds_by_kind.{kind_name}: unknown key(s) {', '.join(extra)}"
                    )
                resolved_k: dict[str, int] = {}
                for k in DEFAULT_THRESHOLDS:
                    if k in cfg_map:
                        v = cfg_map[k]
                        if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                            errors.append(
                                f"delivery.pipeline.thresholds_by_kind.{kind_name}.{k} must be a positive integer"
                            )
                        else:
                            resolved_k[k] = v
                if resolved_k:
                    thresholds_by_kind[kind_name] = resolved_k

    # Hygiene settings (idle telemetry archive / stale work surfacing).
    hygiene = dict(DEFAULT_HYGIENE)
    hygiene_sources = {k: "default" for k in DEFAULT_HYGIENE}
    proj_hygiene = proj.get("hygiene")
    if proj_hygiene is not None:
        if not isinstance(proj_hygiene, dict):
            errors.append("delivery.pipeline.hygiene must be an object")
        else:
            extra = sorted(set(proj_hygiene) - set(DEFAULT_HYGIENE))
            if extra:
                errors.append(f"delivery.pipeline.hygiene: unknown key(s) {', '.join(extra)}")
            for k in DEFAULT_HYGIENE:
                if k in proj_hygiene:
                    v = proj_hygiene[k]
                    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                        errors.append(f"delivery.pipeline.hygiene.{k} must be a positive integer")
                    else:
                        hygiene[k] = v
                        hygiene_sources[k] = "project"

    # Completion trigger (core/hooks/feedback_trigger.py): minimum minutes between background reconciles.
    trigger = dict(DEFAULT_TRIGGER)
    trigger_sources = {k: "default" for k in DEFAULT_TRIGGER}
    proj_trigger = proj.get("trigger")
    if proj_trigger is not None:
        if not isinstance(proj_trigger, dict):
            errors.append("delivery.pipeline.trigger must be an object")
        else:
            extra = sorted(set(proj_trigger) - set(DEFAULT_TRIGGER))
            if extra:
                errors.append(f"delivery.pipeline.trigger: unknown key(s) {', '.join(extra)}")
            for k in DEFAULT_TRIGGER:
                if k in proj_trigger:
                    v = proj_trigger[k]
                    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
                        errors.append(f"delivery.pipeline.trigger.{k} must be a positive integer")
                    else:
                        trigger[k] = v
                        trigger_sources[k] = "project"

    # Which hosts' session transcripts feed the signals stage (default: follow the scheduling pools).
    signals_hosts: list[str] | None = None
    proj_signals = proj.get("signals")
    if proj_signals is not None:
        if not isinstance(proj_signals, dict):
            errors.append("delivery.pipeline.signals must be an object")
        else:
            extra = sorted(set(proj_signals) - {"hosts"})
            if extra:
                errors.append(f"delivery.pipeline.signals: unknown key(s) {', '.join(extra)}")
            hv = proj_signals.get("hosts")
            if hv is not None:
                if isinstance(hv, list) and all(isinstance(h, str) and h for h in hv):
                    signals_hosts = list(hv)
                else:
                    errors.append("delivery.pipeline.signals.hosts must be a list of host names")

    # person_approval (§4.3, Q3).
    person_approval = bool(preset_data.get("person_approval", True))
    pa_source = f"preset:{preset_id}" if "person_approval" in preset_data else "default"
    if "person_approval" in proj:
        val = proj["person_approval"]
        if not isinstance(val, bool):
            errors.append("delivery.pipeline.person_approval must be true or false")
        else:
            person_approval = val
            pa_source = "project"

    # 3. Per-check overrides (capped at the `checks` stage's mode, §3.3).
    checks_stage_mode = stages["checks"]["mode"]
    checks_out: dict[str, dict] = {}
    proj_checks = proj.get("checks")
    if proj_checks is not None:
        if not isinstance(proj_checks, dict):
            errors.append("delivery.pipeline.checks must be an object")
        else:
            for alias, entry in sorted(proj_checks.items()):
                if not isinstance(entry, dict):
                    errors.append(f"delivery.pipeline.checks.{alias} must be an object")
                    continue
                extra = sorted(set(entry) - {"mode"})
                if extra:
                    errors.append(f"delivery.pipeline.checks.{alias}: unknown key(s) {', '.join(extra)}")
                mode = entry.get("mode")
                if not isinstance(mode, str) or mode not in MODES:
                    errors.append(f"delivery.pipeline.checks.{alias}.mode: invalid mode {mode!r} "
                                  f"(valid: {', '.join(MODES)})")
                    continue
                if MODE_RANK[mode] > MODE_RANK[checks_stage_mode]:
                    eff = checks_stage_mode
                    warnings.append(
                        f"delivery.pipeline.checks.{alias}.mode ({mode}) exceeds checks stage "
                        f"({checks_stage_mode}); effective mode capped at {eff}"
                    )
                    src = f"project (capped by checks:{checks_stage_mode})"
                else:
                    eff = mode
                    src = "project"
                checks_out[alias] = {"mode": eff, "configured_mode": mode, "source": src}

    # 4. Person layer (tighten only, capped at suggest/observe per stage, §3.3).
    person_stages, sessions_val, sessions_src = _validate_person_only(
        person_pipeline, env_name, errors
    )
    for stage, pmode in sorted(person_stages.items()):
        cur_mode = stages[stage]["mode"]
        if MODE_RANK[pmode] < MODE_RANK[cur_mode]:
            errors.append(
                f"person delivery.pipeline.stages.{stage}.mode ({pmode}) cannot lower "
                f"project/preset mode ({cur_mode})"
            )
            continue
        if MODE_RANK[pmode] > MODE_RANK[cur_mode]:
            stages[stage]["mode"] = pmode
            stages[stage]["source"] = "person"

    # Effective sessions consent: project's signals mode is a ceiling, not a switch (§3.3).
    signals_active = stages["signals"]["mode"] != "off"
    sessions_effective = bool(sessions_val and signals_active and env_name not in NO_SESSION_ENVS)

    upgrade = newer_preset(preset_id, presets)
    summary_parts = [f"{s}={stages[s]['mode']}" for s in STAGES]

    return {
        "preset": {"id": preset_id, "source": preset_source, "newer": upgrade},
        "stages": stages,
        "checks": checks_out,
        "thresholds": {**thresholds, "sources": threshold_sources},
        "thresholds_by_kind": thresholds_by_kind,
        "hygiene": {**hygiene, "sources": hygiene_sources},
        "trigger": {**trigger, "sources": trigger_sources},
        "person_approval": {"value": person_approval, "source": pa_source},
        "sessions": {
            "value": sessions_val,
            "source": sessions_src,
            "effective": sessions_effective,
        },
        "signals_hosts": {"value": signals_hosts, "source": "project" if signals_hosts is not None else "default"},
        "env": env_name,
        "summary": f"pipeline ({preset_id}): " + ", ".join(summary_parts),
        "errors": errors,
        "warnings": warnings,
    }


def effective_signal_hosts(user_root: Path | None = None) -> dict:
    """Hosts of the enabled scheduling pools (the configured agents) plus load warnings.

    `effective` None means read every adapter: no pools configured, or all pools disabled (pausing
    scheduling must not stop feedback signals; the latter adds a warning).
    """
    import scheduling  # lazy: only callers that read transcripts need the pool config

    cfg = scheduling.load_config(user_root=user_root)
    warnings = [f"scheduling config: {e}" for e in cfg.get("_load_errors") or []]
    failed: list[str] = []
    scheduling.adapter_defaults(errors=failed)  # a quota package that fails to import loses its pool
    warnings.extend(failed)
    pools = cfg.get("pools")
    if not isinstance(pools, dict) or not pools:
        return {"effective": None, "source": "all adapters (no pools configured)", "warnings": warnings}
    hosts = sorted({p["host"] for p in pools.values()
                    if isinstance(p, dict) and p.get("enabled", True) is True
                    and isinstance(p.get("host"), str) and p["host"]})
    if not hosts:
        warnings.append("all scheduling pools are disabled; signals read every adapter's sessions")
        return {"effective": None, "source": "all adapters (all pools disabled)", "warnings": warnings}
    return {"effective": hosts, "source": "enabled scheduling pools", "warnings": warnings}


def resolve_signal_hosts(res: dict, user_root: Path | None = None) -> dict:
    """Fill `res["signals_hosts"]["effective"]` (override list, else the enabled pools); warnings join `res["warnings"]`."""
    sh = res["signals_hosts"]
    if sh["value"] is None:
        found = effective_signal_hosts(user_root)
        sh["effective"], sh["source"] = found["effective"], found["source"]
        res.setdefault("warnings", []).extend(found["warnings"])
    else:
        import scheduling

        sh["effective"] = list(sh["value"])
        known = {p.parent.parent.name for p in (scheduling.adapters_root()).glob("*/transcripts/transcripts.py")}
        res.setdefault("warnings", []).extend(
            f"delivery.pipeline.signals.hosts: no adapter reads sessions for {h!r}"
            for h in sh["effective"] if h not in known)
    return res


def status(conf, user_root: Path | None = None, presets_dir: Path | None = None) -> dict:
    """Resolve pipeline status for the loaded Config and the active user install's person layer."""
    proj_pipe = conf.delivery.get("pipeline")
    person_pipe, env_name, person_src, load_errors = load_person_layer(user_root)
    res = resolve(proj_pipe, person_pipe, env_name=env_name, presets_dir=presets_dir)
    if load_errors:
        res["errors"] = load_errors + res["errors"]
    res["config"] = str(conf.path) if conf.path else None
    res["person_config"] = person_src
    return res
