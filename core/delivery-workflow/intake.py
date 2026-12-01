"""The intake queue: requests recorded before they become work (docs/intake.md).

Items are private `intake` records in the loome data store. Rules may only
auto-accept; declining, deferring, asking for information and marking duplicates
are human decisions. A bug is accepted only with a reproduction on record.
Python standard library only.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import re
import time
from pathlib import Path

from data import Data, DataError, label, numbers
import callbacks as callbacks_mod
import inputs as inputs_mod

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[1]

CORE_SOURCES = ("bot", "chat", "manual", "telemetry", "other")
BUCKETS = ("work", "telemetry")
DEFAULT_BUCKET = "work"
VIEWS = ("triage", "ready", "waiting", "snoozed", "telemetry", "archived")
KINDS = ("bug", "feature", "improvement", "chore")
CONDITIONS = ("source", "requester", "assignee", "kind", "project", "text_any")
PRIORITIES = ("P0", "P1", "P2", "P3")
IMMEDIATE_PRIORITIES = ("P0", "P1")
STATES = ("new", "needs_info", "accepted", "deferred", "declined", "duplicate", "linked", "done", "archived")
OPEN_STATES = ("new", "needs_info", "accepted", "deferred")
DECISIONS = {"accept": "accepted", "decline": "declined", "defer": "deferred",
             "duplicate": "duplicate", "needs_info": "needs_info"}
# Decisions allowed from each state. Accepted items may be re-accepted (new priority or
# auto_start) or deferred; declining or marking duplicate goes through deferred first.
DECIDABLE = {"new": set(DECISIONS), "deferred": set(DECISIONS), "needs_info": set(DECISIONS),
             "accepted": {"accept", "defer"}}
EDITABLE = OPEN_STATES
LINK_TARGETS = {
    "derived_from": ("intake", "iteration", "task", "decision"),
    "depends_on": ("intake", "iteration", "task"),
    "relates": ("intake", "iteration", "task", "decision"),
}
LINK_RELS = tuple(LINK_TARGETS)
RESOLVED_WORK_STATES = ("released", "done")
# Imported workspace items use `state` and `started`; loome uses `status` and `linked`.
LEGACY_STATE = {"started": "linked"}
RETRIES = 6


class IntakeError(Exception):
    def __init__(self, message: str, code: str = "invalid", extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.extra = extra or {}


def adapter_sources() -> tuple[str, ...]:
    """Sources added by adapters, from adapters/*/intake/channel.json."""
    found = []
    for path in sorted((LOOME_ROOT / "adapters").glob("*/intake/channel.json")):
        try:
            source = json.loads(path.read_text(encoding="utf-8")).get("source")
        except ValueError:
            continue
        if isinstance(source, str) and source and source not in found:
            found.append(source)
    return tuple(found)


def sources() -> tuple[str, ...]:
    return CORE_SOURCES + tuple(s for s in adapter_sources() if s not in CORE_SOURCES)


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def iso_time(value: str, flag: str, end_of_day: bool = False) -> str:
    """Parse ISO input. Tz-aware values normalize to UTC so machines in different timezones
    produce identical version hashes; naive dates keep local timezone (23:59:59 when end_of_day).
    """
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise IntakeError(f"{flag} is not an ISO time: {value!r}")
    if t.tzinfo is not None:
        return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    if end_of_day and len(value) == 10:
        t = t.replace(hour=23, minute=59, second=59)
    return t.astimezone().isoformat(timespec="seconds")


def _iso_epoch(value: str | None, default: float) -> float:
    if not value:
        return default
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.astimezone()
        return t.timestamp()
    except ValueError:
        return default


# -- rules -------------------------------------------------------------------

def load_rules(path: Path | None) -> dict | None:
    if not path:
        return None
    try:
        rules = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise IntakeError(f"cannot read rules {path}: {exc}")
    except ValueError as exc:
        raise IntakeError(f"rules {path} is not valid JSON: {exc}")
    if rules.get("schema_version") != 1:
        raise IntakeError(f"unsupported rules schema_version in {path}")
    for r in rules.get("rules", []):
        when = r.get("when")
        if "id" not in r or not isinstance(when, dict) or not when:
            raise IntakeError(f"rule needs an id and a non-empty when: {r!r}")
        for key, wanted in when.items():
            if key not in CONDITIONS:
                raise IntakeError(f"rule {r['id']}: unknown condition {key!r}")
            if not isinstance(wanted, list) or not wanted or not all(isinstance(w, str) and w for w in wanted):
                raise IntakeError(f"rule {r['id']}: condition {key!r} must be a non-empty list of strings")
        p = r.get("then", {}).get("priority")
        if p is not None and p not in PRIORITIES:
            raise IntakeError(f"rule {r['id']}: bad priority {p!r}")
    if rules.get("default_priority", "P2") not in PRIORITIES:
        raise IntakeError(f"bad default_priority {rules.get('default_priority')!r}")
    return rules


def rule_matches(rule: dict, item: dict, owner: str | None) -> bool:
    for key, wanted in rule["when"].items():
        if key == "text_any":
            text = f"{item.get('title', '')}\n{item.get('summary', '')}".lower()
            if not any(w.lower() in text for w in wanted):
                return False
            continue
        wanted = [owner if w == "$owner" else w for w in wanted]
        # `project` in a rule matches the item's repos (kept for rule-file compatibility).
        value = item.get("repos") if key == "project" else item.get(key)
        values = value if isinstance(value, list) else [value]
        if not any(v in wanted for v in values if v):
            return False
    return True


def apply_rules(item: dict, rules: dict | None, *, at: str | None = None) -> str | None:
    """Auto-accept a new item if a rule matches. Returns the matched rule id or None.

    A bug without a reproduction is not accepted: the match is kept as `rule_match`
    and applied when `repro` records one.
    """
    if not rules or item["status"] != "new":
        return None
    owner = rules.get("owner")
    for rule in rules.get("rules", []):
        if rule_matches(rule, item, owner):
            then = rule.get("then", {})
            priority = then.get("priority") or item.get("priority") or rules.get("default_priority", "P2")
            auto = bool(then.get("auto_start", False))
            if item.get("kind") == "bug" and not item.get("repro"):
                pending = {"rule": rule["id"], "priority": priority, "auto_start": auto}
                if item.get("rule_match") != pending:
                    item["rule_match"] = pending
                    item["history"].append({"at": at or now(), "by": f"rule:{rule['id']}", "state": "new",
                                            "reason": f"matched rule {rule['id']}; waiting for a reproduction"})
                return None
            item.pop("rule_match", None)
            transition(item, "accepted", f"rule:{rule['id']}", at=at, priority=priority, auto_start=auto,
                       reason=f"matched rule {rule['id']}")
            return rule["id"]
    return None


# -- item state ----------------------------------------------------------------

def transition(item: dict, state: str, by: str, *, at: str | None = None, **fields) -> None:
    entry = {"at": at or now(), "by": by, "state": state}
    # Clear the old state's fields first, so values given for the new state survive.
    if item["status"] in ("deferred", "needs_info") and state != item["status"]:
        item.pop("revisit_at", None)
    if item["status"] == "needs_info" and state != "needs_info":
        item.pop("waiting_on", None)
    for k, v in fields.items():
        if v is not None:
            entry[k] = v
            if k not in ("reason", "cleared_trigger"):
                item[k] = v
    item["status"] = state
    item["updated_at"] = entry["at"]
    if state == "linked":
        item["linked_at"] = entry["at"]
    elif state == "done":
        item["done_at"] = entry["at"]
    elif state == "archived":
        item["archived_at"] = entry["at"]
    elif state != "new":
        item["decided_at"] = entry["at"]
    item["history"].append(entry)


def normalize(rec: dict) -> tuple[dict, int]:
    """Record view -> (item data with status and history, rev). Maps imported fields."""
    item = dict(rec["data"])
    state = item.pop("state", None)
    item["status"] = LEGACY_STATE.get(item.get("status") or state, item.get("status") or state or "new")
    if "history" not in item:
        item["history"] = list(item.pop("intake_history", []))
    else:
        item.pop("intake_history", None)
    raw_bucket = item.get("bucket")
    if raw_bucket not in BUCKETS:
        item["bucket"] = "telemetry" if item.get("source") == "telemetry" else DEFAULT_BUCKET
    item.setdefault("work_items", [])
    item.setdefault("repos", [])
    item.setdefault("links", [])
    item.setdefault("reports", [])
    item.setdefault("callbacks", [])
    item["_id"], item["_alias"] = rec["id"], rec["alias"]
    item["_numbers"] = numbers(rec)
    return item, rec["rev"]


def portable(path: Path, root: Path | None) -> str:
    """Paths kept in shared records: relative to the repo root when inside it, else `~/…`."""
    p = Path(path).resolve()
    for base, prefix in ((root, ""), (Path.home(), "~/")):
        if base:
            try:
                return prefix + str(p.relative_to(Path(base).resolve()))
            except ValueError:
                pass
    return str(p)


def stored(item: dict) -> dict:
    return {k: v for k, v in item.items() if not k.startswith("_")}


def ident(item: dict) -> dict:
    """The keys that name an item in an output: the user's number first, when it has one."""
    return {**item.get("_numbers", {}), "id": item["_id"], "alias": item["_alias"]}


def brief(item: dict) -> dict:
    out = {**ident(item), "status": item["status"], "bucket": item.get("bucket") or DEFAULT_BUCKET}
    for key in ("priority", "auto_start", "source", "ref", "kind", "title", "requester", "assignee",
                "received_at", "due", "revisit_at", "waiting_on", "trigger", "blocked_by",
                "work_items", "rule_match", "done_at", "result", "fixed_in",
                "archived_at", "archived_reason"):
        if item.get(key) not in (None, [], ""):
            out[key] = item[key]
    if item.get("reports"):
        out["report_count"] = len(item["reports"])
    if item.get("channel_origin"):
        out["has_channel_origin"] = True
    if (item["status"] in ("deferred", "needs_info") and item.get("revisit_at")
            and _iso_epoch(item["revisit_at"], float("inf")) <= _iso_epoch(now(), float("-inf"))):
        out["overdue"] = True
    return out


def ref_summary(rec: dict) -> dict:
    """Compact target/source view for relationship lists in show/next/blocked_by."""
    if "error" in rec:
        return {"id": rec.get("ref"), "status": "missing"}
    data = rec.get("data", {})
    st = data.get("status")
    if rec.get("kind") == "intake":
        st = LEGACY_STATE.get(st or data.get("state"), st or data.get("state") or "new")
    out = {**numbers(rec), "id": rec["id"], "alias": rec["alias"], "kind": rec["kind"]}
    if data.get("title"):
        out["title"] = data["title"]
    if st:
        out["status"] = st
    return out


def parse_json_arg(raw, flag: str):
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        raise IntakeError(f"{flag} must be JSON", "usage")
    text = raw.strip()
    if text.startswith("@"):
        try:
            text = Path(text[1:]).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            raise IntakeError(f"cannot read {flag} file: {exc}", "usage")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise IntakeError(f"{flag} is not valid JSON: {exc}", "usage")


def _parse_iso_dt(value: str | None) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=dt.timezone.utc)


def _last_activity_dt(item: dict) -> dt.datetime | None:
    candidates = [item.get("updated_at"), item.get("received_at"), item.get("created_at")]
    for entry in item.get("seen") or []:
        if isinstance(entry, dict) and entry.get("at"):
            candidates.append(entry["at"])
    parsed = [t for t in (_parse_iso_dt(c) for c in candidates) if t is not None]
    return max(parsed) if parsed else None


def parse_trigger(value: str | None) -> str | None:
    """Validate an explicit --trigger value: None stays None, whitespace-only fails."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise IntakeError("--trigger must be non-empty", "usage")
    return cleaned


def is_ready(item: dict, blockers: list[dict]) -> bool:
    if item["status"] != "accepted":
        return False
    if item.get("trigger"):
        return False
    if item.get("kind") == "bug" and not item.get("repro"):
        return False
    return not blockers


def sort_key(item: dict):
    # Same priority: earlier due first (items without due last), then earlier received.
    return (
        item.get("priority") or "P9",
        _iso_epoch(item.get("due"), float("inf")),
        _iso_epoch(item.get("received_at"), float("-inf")),
    )


class Intake:
    def __init__(self, data: Data, project: str | None, rules: dict | None):
        self.data, self.project, self.rules = data, project, rules

    # -- reads
    def all(self) -> list[dict]:
        try:
            recs = self.data.q(kind="intake")
        except DataError as exc:
            if exc.code == "uninitialized":
                return []
            raise
        items = [normalize(r)[0] for r in recs]
        if self.project:
            items = [i for i in items if i.get("project") in (None, self.project)]
        return items

    def load(self, ref: str) -> tuple[dict, int]:
        rec = self.data.get(ref)
        if rec["kind"] != "intake":
            raise IntakeError(f"{ref} is a {rec['kind']}, not an intake item")
        return normalize(rec)

    def save(self, item: dict, rev: int) -> None:
        self.data.update(item["_id"], stored(item), expect_rev=rev, replace=True)

    def mutate(self, ref: str, fn):
        """Read, change and write with --expect-rev; retry when someone wrote in between."""
        for attempt in range(RETRIES):
            item, rev = self.load(ref)
            result = fn(item)
            if result is None or result.pop("_unchanged", False):
                return result
            try:
                self.save(item, rev)
                return result
            except DataError as exc:
                if exc.exit_code != 3 or attempt == RETRIES - 1:
                    raise
                time.sleep(random.uniform(0.02, 0.1) * (attempt + 1))
        return None

    # -- relationships & readiness
    def _validate_target(self, rel: str, ref: str, src_id: str | None = None) -> dict:
        if rel not in LINK_TARGETS:
            raise IntakeError(f"unknown link relation {rel!r}; use: {', '.join(LINK_RELS)}", "usage")
        target = self.data.get(ref)
        if src_id and target["id"] == src_id:
            raise IntakeError(f"an item cannot {rel} itself", "usage")
        if target["kind"] not in LINK_TARGETS[rel]:
            allowed = ", ".join(LINK_TARGETS[rel])
            raise IntakeError(f"{rel} target {ref!r} is a {target['kind']}; allowed: {allowed}", "usage")
        return target

    def _has_dep_path(self, start_id: str, goal_id: str) -> bool:
        """True if `start_id` already reaches `goal_id` along outgoing `depends_on` edges."""
        seen, frontier = set(), [start_id]
        while frontier:
            cur = frontier.pop()
            if cur == goal_id:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            try:
                rec = self.data.get(cur)
            except DataError as exc:
                if exc.code == "not_found":
                    continue
                raise
            if rec.get("kind") != "intake":
                continue
            for edge in rec.get("links", {}).get("out", []):
                if edge["rel"] == "depends_on" and edge["dst"] not in seen:
                    frontier.append(edge["dst"])
        return False

    def _fetch_map(self, refs: list[str]) -> dict[str, dict]:
        unique = list(dict.fromkeys(r for r in refs if r))
        if not unique:
            return {}
        recs = self.data.get_many(unique)
        out = {}
        for ref, rec in zip(unique, recs):
            out[ref] = rec
            if rec.get("id"):
                out[rec["id"]] = rec
        return out

    def _blocker_for(self, dst_id: str, targets: dict[str, dict], iterations: dict[str, dict]) -> dict | None:
        rec = targets.get(dst_id)
        if not rec or "error" in rec:
            return {"id": dst_id, "status": "missing"}
        kind = rec["kind"]
        summary = ref_summary(rec)
        if kind in ("iteration", "task"):
            st = rec.get("data", {}).get("status") or "draft"
            return None if st in RESOLVED_WORK_STATES else {**summary, "status": st}
        if kind == "intake":
            norm, _ = normalize(rec)
            st = norm["status"]
            if st == "done":
                return None
            if st == "linked":
                it_ids = list(dict.fromkeys(
                    list(norm.get("work_items", []))
                    + [e["dst"] for e in rec.get("links", {}).get("out", []) if e["rel"] == "led_to"]
                ))
                if it_ids and all(
                    (it := iterations.get(i)) and "error" not in it
                    and it.get("data", {}).get("status") in RESOLVED_WORK_STATES
                    for i in it_ids
                ):
                    return None
                return {**summary, "status": "linked"}
            return {**summary, "status": st}
        return {**summary, "status": "unresolved"}

    def _blockers_from(self, rec_map: dict[str, dict], items: list[dict],
                       targets: dict[str, dict]) -> dict[str, list[dict]]:
        """Resolve `depends_on` targets in `targets` into per-item `blocked_by` lists."""
        linked_it_ids = []
        for rec in targets.values():
            if "error" not in rec and rec.get("kind") == "intake":
                norm, _ = normalize(rec)
                if norm["status"] == "linked":
                    linked_it_ids.extend(norm.get("work_items", []))
                    linked_it_ids.extend(
                        e["dst"] for e in rec.get("links", {}).get("out", []) if e["rel"] == "led_to"
                    )
        iterations = self._fetch_map(linked_it_ids)
        blockers: dict[str, list[dict]] = {}
        for item in items:
            rec = rec_map.get(item["_id"], {})
            out_deps = [e["dst"] for e in rec.get("links", {}).get("out", []) if e["rel"] == "depends_on"]
            unresolved = []
            for dst_id in out_deps:
                b = self._blocker_for(dst_id, targets, iterations)
                if b is not None:
                    unresolved.append(b)
            blockers[item["_id"]] = unresolved
        return blockers

    def _enrich_links(self, items: list[dict]) -> tuple[dict[str, dict], dict[str, list[dict]]]:
        """Batch-load link graphs and compute unresolved `blocked_by` lists for `items`."""
        if not items:
            return {}, {}
        rec_map = self._fetch_map([i["_id"] for i in items])
        dep_ids = [
            e["dst"]
            for rec in rec_map.values()
            if "error" not in rec
            for e in rec.get("links", {}).get("out", [])
            if e["rel"] == "depends_on"
        ]
        targets = self._fetch_map(dep_ids)
        return rec_map, self._blockers_from(rec_map, items, targets)

    # -- commands
    def add(self, a) -> dict:
        if a.source not in sources():
            raise IntakeError(f"unknown source {a.source!r}; known: {', '.join(sources())}", "usage")
        raw_bucket = getattr(a, "bucket", None)
        if raw_bucket is not None and raw_bucket not in BUCKETS:
            raise IntakeError(f"unknown bucket {raw_bucket!r}; expected: {', '.join(BUCKETS)}", "usage")
        bucket = raw_bucket or ("telemetry" if a.source == "telemetry" else DEFAULT_BUCKET)
        raw_origin = parse_json_arg(getattr(a, "channel_origin", None), "--channel-origin")
        try:
            channel_origin = inputs_mod.validate_channel_origin(raw_origin) if raw_origin is not None else None
        except inputs_mod.InputLedgerError as exc:
            raise IntakeError(str(exc), "usage") from exc
        raw_cbs = getattr(a, "callback", None) or []
        callbacks_list: list[dict] = []
        for raw_cb in raw_cbs:
            parsed_cb = parse_json_arg(raw_cb, "--callback")
            try:
                callbacks_list.append(callbacks_mod.validate_callback(parsed_cb))
            except callbacks_mod.CallbackError as exc:
                raise IntakeError(str(exc), "usage") from exc
        input_id = getattr(a, "input_id", None)
        if input_id is not None and (not isinstance(input_id, str) or not input_id.strip()):
            raise IntakeError("--input-id must be non-empty", "usage")
        input_id = input_id.strip() if isinstance(input_id, str) else None

        received = iso_time(a.received_at, "--received-at") if a.received_at else None
        due = iso_time(a.due, "--due", end_of_day=True) if a.due else None
        trigger = parse_trigger(getattr(a, "trigger", None))
        subject_version = getattr(a, "subject_version", None)
        self.data.ensure()
        derived_targets = list({
            t["id"]: t for r in (getattr(a, "derived_from", None) or [])
            for t in (self._validate_target("derived_from", r),)
        }.values())
        dep_targets = list({
            t["id"]: t for r in (getattr(a, "depends_on", None) or [])
            for t in (self._validate_target("depends_on", r),)
        }.values())
        for item in self.all():
            if item.get("source") == a.source and item.get("ref") == a.ref:
                return self._seen(item["_id"], a.summary, subject_version=subject_version,
                                  event_at=received, by=a.by)
        # Align initial timestamps to external received_at when provided so two machines
        # collecting the same external item independently produce identical version hashes.
        ts = received or now()
        item = {
            "title": a.title, "summary": a.summary or "", "project": self.project, "source": a.source,
            "bucket": bucket, "ref": a.ref, "requester": a.requester, "assignee": a.assignee,
            "kind": a.kind, "repos": a.repo or [], "priority": a.priority, "links": a.link or [],
            "received_at": ts, "created_at": ts, "due": due, "trigger": trigger,
            "updated_at": ts, "status": "new", "auto_start": False, "work_items": [],
            "reports": [], "callbacks": callbacks_list,
            "history": [{"at": ts, "by": a.by, "state": "new"}],
        }
        if channel_origin is not None:
            item["channel_origin"] = channel_origin
        if input_id is not None:
            item["input_ids"] = [input_id]
        if isinstance(subject_version, str) and subject_version.strip():
            sv = subject_version.strip()
            item["subject_version"] = sv
            item["seen_versions"] = [sv]
        matched = apply_rules(item, self.rules, at=received)
        # Shared deterministic key: JSON array is injective and safe as a POSIX CLI argument.
        det_key = json.dumps([self.project or "", a.source, a.ref], ensure_ascii=False, separators=(",", ":"))
        op = "intake-add-" + hashlib.sha256(det_key.encode("utf-8")).hexdigest()[:32]
        clean = {k: v for k, v in item.items() if v is not None}
        try:
            out = self.data.add("intake", clean, op_id=op, key=det_key)
        except DataError as exc:
            if exc.code != "conflict":
                raise
            found = [i for i in self.all() if i.get("source") == a.source and i.get("ref") == a.ref]
            if not found:
                raise
            return self._seen(found[0]["_id"], a.summary, subject_version=subject_version,
                              event_at=received, by=a.by)
        rec = out["record"]
        if out.get("replayed"):
            return self._seen(rec["id"], a.summary, subject_version=subject_version,
                              event_at=received, by=a.by)
        for t in derived_targets:
            self.data.link(rec["id"], "derived_from", t["id"])
        for t in dep_targets:
            self.data.link(rec["id"], "depends_on", t["id"])
        res = {**numbers(rec), "id": rec["id"], "alias": rec["alias"],
               "status": rec["data"]["status"], "bucket": rec["data"].get("bucket", bucket), "rule": matched,
               **({"rule_match": rec["data"]["rule_match"]} if rec["data"].get("rule_match") else {})}
        if derived_targets:
            res["derived_from"] = [ref_summary(t) for t in derived_targets]
        if dep_targets:
            res["depends_on"] = [ref_summary(t) for t in dep_targets]
        return res

    def _linked_work_done(self, item: dict) -> bool:
        """True when a linked intake item has no open work items remaining."""
        work_items = item.get("work_items") or []
        if not work_items:
            return True
        for wi in work_items:
            try:
                rec = self.data.get(wi)
            except DataError as exc:
                if exc.code == "not_found":
                    continue
                raise
            if rec["data"].get("status") not in ("done", "released", "cancelled"):
                return False
        return True

    @staticmethod
    def _semver_tuple(ver: str) -> tuple[int, ...] | None:
        m = re.fullmatch(r"v?(\d+(?:\.\d+)*)", ver.strip(), re.I)
        if not m:
            return None
        return tuple(int(part) for part in m.group(1).split("."))

    @classmethod
    def _is_newer_version(cls, incoming: str, fixed_in: str, prior_versions: set[str]) -> bool:
        inc, fix = incoming.strip(), fixed_in.strip()
        if not inc or not fix or inc == fix:
            return False
        t_inc, t_fix = cls._semver_tuple(inc), cls._semver_tuple(fix)
        if t_inc is not None and t_fix is not None:
            # Pad shorter tuple with zeros so v1.0 < v1.0.1 and v1.0 == v1.0.0.
            n = max(len(t_inc), len(t_fix))
            return t_inc + (0,) * (n - len(t_inc)) > t_fix + (0,) * (n - len(t_fix))
        # Opaque version (commit hash / fingerprint): reject versions already seen before fixed_in.
        return inc not in prior_versions

    @staticmethod
    def _is_older_time(event_at: str | None, fixed_at: str | None) -> bool:
        if not event_at or not fixed_at:
            return False
        try:
            e_dt = dt.datetime.fromisoformat(event_at.replace("Z", "+00:00"))
            f_dt = dt.datetime.fromisoformat(fixed_at.replace("Z", "+00:00"))
        except ValueError:
            return False
        if e_dt.tzinfo is None:
            e_dt = e_dt.replace(tzinfo=dt.timezone.utc)
        if f_dt.tzinfo is None:
            f_dt = f_dt.replace(tzinfo=dt.timezone.utc)
        return e_dt <= f_dt

    def _seen(self, item_id: str, note: str | None, *, subject_version: str | None = None,
              event_at: str | None = None, by: str = "agent") -> dict:
        def fn(item):
            ts = now()
            sv = subject_version.strip() if isinstance(subject_version, str) and subject_version.strip() else None
            entry = {"at": ts}
            if note:
                entry["note"] = note
            if sv:
                entry["subject_version"] = sv
            prior_versions = set(item.get("seen_versions") or [])
            if item.get("subject_version"):
                prior_versions.add(item["subject_version"])
            item.setdefault("seen", []).append(entry)
            item["updated_at"] = ts

            fixed_in = item.get("fixed_in")
            fixed_at = item.get("fixed_in_at")
            can_regress = (
                item["status"] not in OPEN_STATES
                and isinstance(fixed_in, str) and bool(fixed_in.strip())
                and sv is not None
                and self._is_newer_version(sv, fixed_in, prior_versions)
                and not self._is_older_time(event_at, fixed_at)
                and (item["status"] != "linked" or self._linked_work_done(item))
            )
            if sv and sv not in prior_versions:
                item.setdefault("seen_versions", []).append(sv)
            if can_regress:
                prev = item["status"]
                item["status"] = "new"
                item["auto_start"] = False
                item["regressed_from"] = fixed_in
                # Clear fixed_in/fixed_in_at so a subsequent close without a new fixed_in won't loop.
                for key in ("decided_at", "duplicate_of", "rule_match", "fixed_in", "fixed_in_at",
                            "archived_at", "archived_reason"):
                    item.pop(key, None)
                item["history"].append({
                    "at": ts,
                    "by": by,
                    "state": "new",
                    "event": "regressed",
                    "from": prev,
                    "fixed_in": fixed_in,
                    "subject_version": sv,
                    "reason": f"regressed in {sv} after fix in {fixed_in}",
                })
                return {**ident(item), "status": "new", "duplicate_ref": True, "regressed": True,
                        "fixed_in": fixed_in, "subject_version": sv}
            # Archived telemetry without fixed_in reopens if a strictly newer event recurs.
            archived_at = item.get("archived_at")
            can_reopen_archived = (
                item["status"] == "archived"
                and item.get("source") == "telemetry"
                and not (isinstance(fixed_in, str) and fixed_in.strip())
                and (event_at is not None and not self._is_older_time(event_at, archived_at))
            )
            if can_reopen_archived:
                item["status"] = "new"
                item["auto_start"] = False
                for key in ("archived_at", "archived_reason", "decided_at"):
                    item.pop(key, None)
                item["history"].append({
                    "at": ts,
                    "by": by,
                    "state": "new",
                    "event": "reopened_from_archive",
                    "from": "archived",
                    "reason": f"recurred at {event_at} after archive",
                })
                return {**ident(item), "status": "new", "duplicate_ref": True, "reopened": True}
            return {**ident(item), "status": item["status"], "duplicate_ref": True}
        return self.mutate(item_id, fn)

    def list(self, statuses, assignees, ready: bool = False, auto_start: bool = False,
             repos: list[str] | None = None, *, bucket: str | None = None,
             view: str | None = None, sources_filter: list[str] | None = None) -> list[dict]:
        if view is not None and view not in VIEWS:
            raise IntakeError(f"unknown view {view!r}; expected: {', '.join(VIEWS)}", "usage")
        if bucket is not None and bucket not in (*BUCKETS, "all"):
            raise IntakeError(f"unknown bucket {bucket!r}; expected: {', '.join(BUCKETS)}, all", "usage")

        effective_ready = ready
        if view == "triage":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["new", "deferred", "needs_info"]
        elif view == "ready":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["accepted"]
            effective_ready = True
        elif view == "waiting":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or ["needs_info"]
        elif view == "snoozed":
            eff_bucket = bucket or DEFAULT_BUCKET
            states = statuses or list(OPEN_STATES)
        elif view == "telemetry":
            eff_bucket = bucket or "telemetry"
            states = statuses or list(OPEN_STATES)
        elif view == "archived":
            eff_bucket = bucket or "all"
            states = statuses or ["archived"]
        else:
            if bucket is not None:
                eff_bucket = bucket
            elif sources_filter and all(s == "telemetry" for s in sources_filter):
                eff_bucket = "telemetry"
            elif sources_filter:
                eff_bucket = "all"
            else:
                eff_bucket = DEFAULT_BUCKET
            states = statuses or (["accepted"] if ready else list(OPEN_STATES))

        items = [
            i for i in self.all()
            if i["status"] in states
            and (eff_bucket == "all" or i.get("bucket") == eff_bucket)
            and (not sources_filter or i.get("source") in sources_filter)
            and (not assignees or i.get("assignee") in assignees)
            and (not auto_start or i.get("auto_start") is True)
            and (not repos or any(r in i.get("repos", []) for r in repos))
        ]
        _, blockers = self._enrich_links(items)
        now_iso = now()
        out = []
        for item in sorted(items, key=sort_key):
            b = blockers.get(item["_id"], [])
            if effective_ready and not is_ready(item, b):
                continue
            is_overdue = bool(
                item["status"] in ("deferred", "needs_info")
                and item.get("revisit_at")
                and _iso_epoch(item["revisit_at"], float("inf")) <= _iso_epoch(now_iso, float("-inf"))
            )
            if view == "triage":
                if item["status"] in ("deferred", "needs_info") and not is_overdue:
                    continue
                if item.get("trigger") or b:
                    continue
            elif view == "snoozed":
                is_snoozed = (
                    (item["status"] == "deferred" and not is_overdue)
                    or bool(item.get("trigger"))
                    or bool(b)
                )
                if not is_snoozed:
                    continue
            view_item = dict(item, blocked_by=b) if b else item
            out.append(brief(view_item))
        return out

    def next(self, assignees: list[str] | None = None, repos: list[str] | None = None) -> dict | None:
        """Top ready auto-start item in priority/due/received order, or None."""
        items = [
            i for i in self.all()
            if i["status"] == "accepted"
            and i.get("auto_start") is True
            and (not assignees or i.get("assignee") in assignees)
            and (not repos or any(r in i.get("repos", []) for r in repos))
        ]
        rec_map, blockers = self._enrich_links(items)
        for item in sorted(items, key=sort_key):
            if not is_ready(item, blockers.get(item["_id"], [])):
                continue
            out = brief(item)
            out["mode"] = "immediate" if item.get("priority") in IMMEDIATE_PRIORITIES else "when_idle"
            if item.get("repos"):
                out["repos"] = item["repos"]
            if item.get("summary"):
                out["summary"] = item["summary"]
            rec = rec_map.get(item["_id"], {})
            derived_ids = [e["dst"] for e in rec.get("links", {}).get("out", []) if e["rel"] == "derived_from"]
            if derived_ids:
                targets = self._fetch_map(derived_ids)
                out["derived_from"] = [ref_summary(targets[d]) for d in derived_ids if d in targets]
            return out
        return None

    def show(self, ref: str) -> dict:
        rec = self.data.get(ref)
        if rec["kind"] != "intake":
            raise IntakeError(f"{ref} is a {rec['kind']}, not an intake item")
        item, rev = normalize(rec)
        out_edges = rec.get("links", {}).get("out", [])
        in_edges = rec.get("links", {}).get("in", [])
        rel_ids = list(dict.fromkeys(
            [e["dst"] for e in out_edges if e["rel"] in LINK_RELS]
            + [e["src"] for e in in_edges if e["rel"] in ("derived_from", "depends_on")]
        ))
        related = self._fetch_map(rel_ids)
        res = {**stored(item), **ident(item), "rev": rev}
        for rel_name in LINK_RELS:
            ids = [e["dst"] for e in out_edges if e["rel"] == rel_name]
            if ids:
                res[rel_name] = [ref_summary(related[i]) for i in ids if i in related]
        for rel_name, key in (("derived_from", "derived"), ("depends_on", "dependents")):
            ids = [e["src"] for e in in_edges if e["rel"] == rel_name]
            if ids:
                res[key] = [ref_summary(related[i]) for i in ids if i in related]
        dep_targets = {e["dst"]: related[e["dst"]] for e in out_edges if e["rel"] == "depends_on" and e["dst"] in related}
        b = self._blockers_from({item["_id"]: rec}, [item], dep_targets).get(item["_id"], [])
        if b:
            res["blocked_by"] = b
        if item["status"] == "accepted":
            res["ready"] = is_ready(item, b)
        return res

    def decide(self, a) -> dict:
        if a.decision == "accept" and not a.priority:
            raise IntakeError("accept needs --priority", "usage")
        if a.decision == "duplicate" and not a.duplicate_of:
            raise IntakeError("duplicate needs --duplicate-of", "usage")
        if a.duplicate_of and a.decision != "duplicate":
            raise IntakeError("--duplicate-of only goes with --decision duplicate", "usage")
        if a.decision in ("decline", "defer", "duplicate") and not a.reason:
            raise IntakeError(f"{a.decision} needs --reason", "usage")
        if a.decision == "needs_info" and not a.waiting_on:
            raise IntakeError("needs_info needs --waiting-on (who has to answer)", "usage")
        if a.waiting_on and a.decision != "needs_info":
            raise IntakeError("--waiting-on only goes with --decision needs_info", "usage")
        if a.revisit_at and a.decision not in ("defer", "needs_info"):
            raise IntakeError("--revisit-at only goes with --decision defer or needs_info", "usage")
        if a.repro and a.decision != "accept":
            raise IntakeError("--repro only goes with --decision accept (or use `intake repro`)", "usage")
        trigger = parse_trigger(getattr(a, "trigger", None))
        clear_trigger = bool(getattr(a, "clear_trigger", False))
        if trigger and a.decision != "defer":
            raise IntakeError("--trigger only goes with --decision defer (or use `intake edit --trigger`)", "usage")
        if clear_trigger and a.decision != "accept":
            raise IntakeError("--clear-trigger only goes with --decision accept (or use `intake edit --clear-trigger`)",
                              "usage")
        due = iso_time(a.due, "--due", end_of_day=True) if a.due else None
        revisit = iso_time(a.revisit_at, "--revisit-at") if a.revisit_at else None
        target = None
        if a.duplicate_of:
            target = self.data.get(a.duplicate_of)

        def fn(item):
            if a.decision not in DECIDABLE.get(item["status"], ()):
                raise IntakeError(f"{label(ident(item))} is {item['status']}; cannot {a.decision}", "state")
            if target and target["id"] == item["_id"]:
                raise IntakeError("an item cannot duplicate itself", "usage")
            if a.decision == "accept" and item.get("kind") == "bug" and not (a.repro or item.get("repro")):
                raise IntakeError("a bug is accepted only with a reproduction: pass --repro, or record it "
                                  "with `intake repro` (docs/bug-workflow.md)", "gate")
            if a.repro:
                item["repro"] = {"evidence": a.repro, "by": a.by, "at": now()}
            raw_fixed = getattr(a, "fixed_in", None)
            if raw_fixed is not None and not str(raw_fixed).strip():
                raise IntakeError("--fixed-in must be non-empty", "usage")
            fixed_in = str(raw_fixed).strip() if raw_fixed is not None else None
            fields = {"priority": a.priority, "reason": a.reason, "due": due, "revisit_at": revisit,
                      "waiting_on": a.waiting_on, "trigger": trigger,
                      "duplicate_of": target["id"] if target else None}
            if fixed_in:
                fields["fixed_in"] = fixed_in
                item["fixed_in_at"] = now()
            if a.decision == "accept":
                # Re-accepting to change priority keeps an earlier auto_start unless given again.
                keep = item["status"] == "accepted" and item.get("auto_start", False)
                fields["auto_start"] = bool(a.auto_start) or keep
                item.pop("rule_match", None)
                if clear_trigger and "trigger" in item:
                    item.pop("trigger", None)
                    fields["cleared_trigger"] = True
            transition(item, DECISIONS[a.decision], a.by, **fields)
            return {**ident(item), "status": item["status"]}

        out = self.mutate(a.id, fn)
        if target:
            self._merge_into(out["id"], target, a.by)
        return out

    def _merge_into(self, dup_id: str, target: dict, by: str) -> None:
        """The kept side gets the duplicate's source, reports, channel_origin and links; work items get a link."""
        dup, _ = self.load(dup_id)
        if target["kind"] == "intake":
            def fn(item):
                ts = now()
                entry = {"intake": dup_id, "source": dup.get("source"), "ref": dup.get("ref"),
                         "links": dup.get("links", []), "at": ts, "by": by}
                if any(m.get("intake") == dup_id for m in item.get("merged", [])):
                    return {"_unchanged": True}
                item.setdefault("merged", []).append(entry)
                for url in dup.get("links", []):
                    if url not in item["links"]:
                        item["links"].append(url)
                reports = item.setdefault("reports", [])
                seen_keys = {(r.get("source"), r.get("ref")) for r in reports if r.get("ref")}
                # Preserve duplicate's own origin/reporter for downstream multi-reporter callbacks.
                if dup.get("channel_origin") or dup.get("requester"):
                    dkey = (dup.get("source"), dup.get("ref"))
                    if dkey not in seen_keys:
                        rep = {
                            "report_id": "rep-" + hashlib.sha256(f"{dup_id}".encode()).hexdigest()[:10],
                            "source": dup.get("source"),
                            "ref": dup.get("ref"),
                            "requester": dup.get("requester"),
                            "channel_origin": dup.get("channel_origin"),
                            "received_at": dup.get("received_at") or ts,
                            "attached_at": ts,
                            "attached_by": by,
                            "from_duplicate": dup_id,
                        }
                        reports.append({k: v for k, v in rep.items() if v is not None})
                        seen_keys.add(dkey)
                for r in dup.get("reports") or []:
                    rkey = (r.get("source"), r.get("ref"))
                    if r.get("ref") and rkey in seen_keys:
                        continue
                    reports.append(dict(r))
                    if r.get("ref"):
                        seen_keys.add(rkey)
                return {}
            self.mutate(target["id"], fn)
        self.data.link(dup_id, "duplicate_of", target["id"])

    def edit(self, a) -> dict:
        """Change descriptive fields; priority, decisions and work items stay. --review reopens."""
        due = iso_time(a.due, "--due", end_of_day=True) if a.due else None
        trigger = parse_trigger(getattr(a, "trigger", None))
        clear_trigger = bool(getattr(a, "clear_trigger", False))
        if trigger and clear_trigger:
            raise IntakeError("cannot combine --trigger and --clear-trigger", "usage")
        raw_fixed = getattr(a, "fixed_in", None)
        if raw_fixed is not None and not str(raw_fixed).strip():
            raise IntakeError("--fixed-in must be non-empty", "usage")
        fixed_in = str(raw_fixed).strip() if raw_fixed is not None else None
        if not any((a.title, a.kind, a.repo, due, a.assignee, a.note, trigger, clear_trigger, fixed_in)):
            raise IntakeError("edit needs at least one of --title, --kind, --repo, --due, --assignee, --note, "
                              "--trigger, --clear-trigger or --fixed-in", "usage")

        def fn(item):
            only_fixed_in = bool(fixed_in) and not any(
                (a.title, a.kind, a.repo, due, a.assignee, a.note, trigger, clear_trigger, a.review)
            )
            if item["status"] not in EDITABLE and not only_fixed_in:
                raise IntakeError(f"{label(ident(item))} is {item['status']}; only new, needs_info, accepted or "
                                  "deferred items can be edited", "state")
            ref = a.source_ref or "manual"
            changed = []
            for field, value in (("title", a.title), ("kind", a.kind), ("repos", a.repo), ("due", due),
                                 ("assignee", a.assignee), ("trigger", trigger), ("fixed_in", fixed_in)):
                if value and item.get(field) != value:
                    item[field] = value
                    if field == "fixed_in":
                        item["fixed_in_at"] = now()
                    changed.append(field)
            if clear_trigger and "trigger" in item:
                item.pop("trigger", None)
                changed.append("trigger")
            if a.note:
                stamp = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
                item["summary"] = f"{item.get('summary') or ''}\n\nAdded ({stamp}, {ref}): {a.note}".lstrip("\n")
                changed.append("summary")
            if not changed:
                return {**ident(item), "status": item["status"], "edited": [],
                        "_unchanged": True}
            ts = now()
            item["updated_at"] = ts
            entry = {"at": ts, "by": a.by, "edit": changed, "ref": ref}
            if a.review and item["status"] in ("accepted", "deferred", "needs_info"):
                # A decided item that changed goes back to the owner: priority stays as a suggestion only.
                entry.update(state="new", reason="reopened after edit", **{"from": item["status"]})
                item.update(status="new", auto_start=False)
                # The earlier decision no longer applies; history keeps it.
                for key in ("revisit_at", "decided_at", "duplicate_of", "waiting_on", "rule_match"):
                    item.pop(key, None)
            item["history"].append(entry)
            return {**ident(item), "status": item["status"], "edited": changed}

        out = self.mutate(a.id, fn)
        out.pop("_unchanged", None)
        return out

    def complete(self, a) -> dict:
        """Finish a small accepted item directly as `done` without creating an iteration."""
        result = (a.result or "").strip()
        if not result:
            raise IntakeError("complete needs a non-empty --result", "usage")

        def fn(item):
            if item["status"] != "accepted":
                raise IntakeError(f"{label(ident(item))} is {item['status']}; only accepted items can be completed",
                                  "state")
            if item.get("kind") == "bug":
                raise IntakeError("a bug follows the bug workflow and must start an iteration, not complete directly",
                                  "gate")
            transition(item, "done", a.by, result=result)
            return {**ident(item), "status": "done", "done_at": item["done_at"], "result": result}

        return self.mutate(a.id, fn)

    def link(self, a, remove: bool = False) -> dict:
        """Add or remove a typed relationship from an intake item (intake is always the source)."""
        src, _ = self.load(a.id)
        target = self._validate_target(a.rel, a.target, src_id=src["_id"])
        if not remove and a.rel == "depends_on" and target["kind"] == "intake":
            if self._has_dep_path(target["id"], src["_id"]):
                raise IntakeError(f"dependency cycle: {label(target)} already depends on {label(ident(src))}",
                                  "invalid")
        res = self.data.unlink(src["_id"], a.rel, target["id"]) if remove else self.data.link(
            src["_id"], a.rel, target["id"]
        )
        return {**ident(src), "rel": a.rel, "target": ref_summary(target), "changed": res["changed"]}

    def repro(self, a) -> dict:
        """Record a reproduction (a script, a failing test, the environment); re-apply rules."""
        def fn(item):
            if item["status"] not in OPEN_STATES:
                raise IntakeError(f"{label(ident(item))} is {item['status']}; it is no longer open", "state")
            ts = now()
            item["repro"] = {"evidence": a.evidence, "by": a.by, "at": ts}
            item["history"].append({"at": ts, "by": a.by, "state": item["status"], "repro": a.evidence})
            item["updated_at"] = ts
            rule = None
            if item["status"] == "new":
                pending = item.get("rule_match")
                rule = apply_rules(item, self.rules)
                if rule is None and pending and not self.rules:
                    # No rules file given now: apply the match recorded earlier.
                    item.pop("rule_match", None)
                    transition(item, "accepted", f"rule:{pending['rule']}", priority=pending["priority"],
                               auto_start=pending["auto_start"], reason=f"matched rule {pending['rule']}")
                    rule = pending["rule"]
            return {**ident(item), "status": item["status"], "rule": rule}
        return self.mutate(a.id, fn)

    def start(self, a, workdir_root: Path | None, root: Path | None = None) -> dict:
        """Lead an accepted item to an iteration: a new one (--key) or an existing one (--iteration)."""
        if bool(a.iteration) == bool(a.key):
            raise IntakeError("start needs exactly one of --iteration <ref> or --key <requirement id>", "usage")
        item, _ = self.load(a.id)
        if item["status"] not in ("accepted", "linked"):
            raise IntakeError(f"{label(ident(item))} is {item['status']}; only accepted items can start", "state")
        if item.get("kind") == "bug" and not item.get("repro"):
            raise IntakeError("a bug starts only with a reproduction on record", "gate")
        ts = now()
        accepted = next((h for h in reversed(item["history"]) if h.get("state") == "accepted"), {})
        # The iteration is shared; the requester, their words, refs and links stay on the
        # private intake item, reachable through the led_to link.
        origin = {"intake": item["_id"], "source": item.get("source"),
                  "due": item.get("due"), "priority": item.get("priority"),
                  "accepted_by": accepted.get("by"), "accepted_at": accepted.get("at"),
                  "accept_reason": accepted.get("reason"), "started_at": ts, "started_by": a.by}
        origin = {k: v for k, v in origin.items() if v not in (None, [], "")}
        if a.key:
            if "/" in a.key or a.key.startswith(".") or not a.key.strip():
                raise IntakeError(f"bad requirement id {a.key!r}", "usage")
            existing = self.data.q(kind="iteration", text=None)
            clash = [r for r in existing if a.key in r["data"].get("legacy", [])]
            resumed = [r for r in clash if item["_id"] in r["data"].get("sources", [])]
            if resumed and item["status"] == "accepted":
                # An earlier start created the iteration but stopped before linking: finish it.
                clash = []
            if clash:
                raise IntakeError(f"an iteration already uses {a.key!r} ({label(clash[0])}); "
                                  f"use --iteration {label(clash[0])}", "state")
            workdir = (workdir_root / a.key) if workdir_root else None
            data = {"title": a.title or item["title"], "project": self.project, "status": a.status,
                    "phase": "selected", "work_type": item.get("kind") or "feature", "legacy": [a.key],
                    "sources": [item["_id"]], "origin": origin, "repos": item.get("repos", [])}
            if workdir:
                data["workdir"] = portable(workdir, root)
            if a.external_ref:
                data["external_refs"] = a.external_ref
            if resumed and not clash:
                it = resumed[0]
            else:
                it = self.data.add("iteration", {k: v for k, v in data.items() if v not in (None, [])})["record"]
            if workdir:
                workdir.mkdir(parents=True, exist_ok=True)
        else:
            it = self.data.get(a.iteration)
            if it["kind"] != "iteration":
                raise IntakeError(f"{a.iteration} is a {it['kind']}, not an iteration", "usage")
            for attempt in range(RETRIES):
                cur = self.data.get(it["id"])
                sources = list(cur["data"].get("sources", []))
                if item["_id"] in sources:
                    break
                try:
                    self.data.update(it["id"], {"sources": sources + [item["_id"]]}, expect_rev=cur["rev"])
                    break
                except DataError as exc:
                    if exc.exit_code != 3 or attempt == RETRIES - 1:
                        raise
        self.data.link(item["_id"], "led_to", it["id"])

        def fn(cur):
            if it["id"] in cur["work_items"] and cur["status"] == "linked":
                return {"_unchanged": True}
            if it["id"] not in cur["work_items"]:
                cur["work_items"].append(it["id"])
            transition(cur, "linked", a.by, reason=f"led to {label(it)}")
            return {}
        self.mutate(item["_id"], fn)
        return {**ident(item), "status": "linked",
                "iteration": {**numbers(it), "id": it["id"], "alias": it["alias"],
                              "workdir": str(workdir) if a.key and workdir else it["data"].get("workdir")}}

    def attach_report(self, ref: str, *, source: str, report_ref: str,
                      input_id: str | None = None, requester: str | None = None,
                      display_name: str | None = None, channel_origin=None,
                      received_at: str | None = None, note: str | None = None,
                      by: str = "agent") -> dict:
        """Attach an N:1 user report to an open or linked intake item (idempotent)."""
        if source not in sources():
            raise IntakeError(f"unknown source {source!r}; known: {', '.join(sources())}", "usage")
        if not isinstance(report_ref, str) or not report_ref.strip():
            raise IntakeError("--ref must be non-empty", "usage")
        report_ref = report_ref.strip()
        raw_origin = parse_json_arg(channel_origin, "--channel-origin")
        try:
            origin = inputs_mod.validate_channel_origin(raw_origin) if raw_origin is not None else None
        except inputs_mod.InputLedgerError as exc:
            raise IntakeError(str(exc), "usage") from exc
        recv = iso_time(received_at, "--received-at") if received_at else None

        def fn(item):
            if item["status"] not in (*OPEN_STATES, "linked"):
                raise IntakeError(
                    f"{label(ident(item))} is {item['status']}; cannot attach report to closed item",
                    "state",
                )
            reports = item.setdefault("reports", [])
            for existing in reports:
                if (existing.get("source") == source and existing.get("ref") == report_ref) or (
                    input_id and existing.get("input_id") == input_id
                ):
                    return {
                        **ident(item),
                        "report_id": existing.get("report_id"),
                        "report_count": len(reports),
                        "duplicate_report": True,
                        "_unchanged": True,
                    }
            ts = now()
            rid = "rep-" + hashlib.sha256(f"{item['_id']}\0{source}\0{report_ref}".encode()).hexdigest()[:10]
            rep = {
                "report_id": rid,
                "input_id": input_id,
                "source": source,
                "ref": report_ref,
                "requester": requester,
                "display_name": display_name,
                "channel_origin": origin,
                "received_at": recv or ts,
                "note": note,
                "attached_at": ts,
                "attached_by": by,
            }
            reports.append({k: v for k, v in rep.items() if v is not None})
            if input_id:
                iids = item.setdefault("input_ids", [])
                if input_id not in iids:
                    iids.append(input_id)
            item["updated_at"] = ts
            item["history"].append({
                "at": ts, "by": by, "event": "report_attached",
                "report_id": rid, "source": source, "ref": report_ref,
            })
            return {**ident(item), "report_id": rid, "report_count": len(reports), "duplicate_report": False}

        out = self.mutate(ref, fn)
        out.pop("_unchanged", None)
        return out

    def archive(self, ref: str, *, by: str, reason: str, now_dt: dt.datetime | None = None) -> dict:
        """Archive an open intake item into `archived` (reversible by newer recurrence)."""
        cleaned_reason = (reason or "").strip()
        if not cleaned_reason:
            raise IntakeError("archive needs a non-empty --reason", "usage")

        def fn(item):
            if item["status"] not in OPEN_STATES:
                raise IntakeError(
                    f"{label(ident(item))} is {item['status']}; only open items can be archived",
                    "state",
                )
            transition(item, "archived", by, archived_reason=cleaned_reason, reason=cleaned_reason)
            if now_dt is not None:
                ts_override = now_dt.astimezone().isoformat(timespec="seconds")
                item["archived_at"] = ts_override
                item["updated_at"] = ts_override
                item["history"][-1]["at"] = ts_override
            return {
                **ident(item),
                "status": "archived",
                "bucket": item.get("bucket"),
                "archived_at": item["archived_at"],
                "archived_reason": cleaned_reason,
            }

        return self.mutate(ref, fn)

    def archive_stale(self, *, bucket: str = "telemetry", days: int = 30, by: str = "reconcile",
                      dry_run: bool = False, include_work: bool = False, confirm: bool = False,
                      now_dt: dt.datetime | None = None) -> dict:
        """Archive idle `new` items older than `days`. Never archives `work` without include_work+confirm."""
        if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
            raise IntakeError("--days must be a positive integer", "usage")
        if bucket not in (*BUCKETS, "all"):
            raise IntakeError(f"unknown bucket {bucket!r}; expected: {', '.join(BUCKETS)}, all", "usage")
        touches_work = bucket in ("work", "all") or include_work
        if touches_work and not (include_work and confirm):
            raise IntakeError(
                "archiving work items requires both --include-work and --confirm",
                "confirm_required",
            )
        cur = (now_dt or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
        cutoff = cur - dt.timedelta(days=days)
        candidates: list[dict] = []
        for item in self.all():
            if item["status"] != "new":
                continue
            ib = item.get("bucket") or DEFAULT_BUCKET
            if bucket != "all" and ib != bucket:
                continue
            if ib == "work" and not (include_work and confirm):
                continue
            last_dt = _last_activity_dt(item)
            if last_dt is not None and last_dt <= cutoff:
                candidates.append(item)

        archived: list[dict] = []
        for item in sorted(candidates, key=sort_key):
            reason = f"idle {item.get('bucket') or DEFAULT_BUCKET} item for >{days}d"
            if dry_run:
                archived.append({
                    **ident(item),
                    "bucket": item.get("bucket"),
                    "title": item.get("title"),
                    "ref": item.get("ref"),
                    "updated_at": item.get("updated_at"),
                })
            else:
                archived.append(self.archive(item["_id"], by=by, reason=reason, now_dt=now_dt))
        return {
            "dry_run": dry_run,
            "bucket": bucket,
            "days": days,
            "count": len(archived),
            "archived": archived,
        }

    def add_callback(self, ref: str, callback_spec, *, by: str = "agent") -> dict:
        """Attach or replace a declarative callback on an intake item."""
        parsed = parse_json_arg(callback_spec, "--callback")
        try:
            cb = callbacks_mod.validate_callback(parsed)
        except callbacks_mod.CallbackError as exc:
            raise IntakeError(str(exc), "usage") from exc

        def fn(item):
            cbs = item.setdefault("callbacks", [])
            replaced = False
            for idx, existing in enumerate(cbs):
                if existing.get("id") == cb["id"]:
                    cbs[idx] = cb
                    replaced = True
                    break
            if not replaced:
                cbs.append(cb)
            ts = now()
            item["updated_at"] = ts
            item["history"].append({
                "at": ts, "by": by, "event": "callback_added", "callback_id": cb["id"],
            })
            return {**ident(item), "callback": cb, "replaced": replaced, "callback_count": len(cbs)}

        return self.mutate(ref, fn)

    def apply_all(self) -> list[dict]:
        if not self.rules:
            raise IntakeError("apply-rules needs a rules file (config paths.intake_rules or --rules)", "usage")
        changed = []
        for item in self.all():
            if item["status"] != "new":
                continue

            def fn(cur):
                before = json.dumps(stored(cur), sort_keys=True, ensure_ascii=False)
                rid = apply_rules(cur, self.rules)
                if json.dumps(stored(cur), sort_keys=True, ensure_ascii=False) == before:
                    return {"_unchanged": True}
                return {**ident(cur), "rule": rid, "priority": cur.get("priority"),
                        "status": cur["status"]}
            out = self.mutate(item["_id"], fn)
            if out and out.get("rule"):
                changed.append(out)
        return changed
