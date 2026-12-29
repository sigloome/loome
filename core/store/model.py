"""Record model of the loome data store: kinds, IDs, aliases, versions, checks.

Tool-agnostic; Python standard library only.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

# kind -> (ID prefix, alias letter(s), private)
# `work_item` privacy is per-record via data["visibility"] ("private" | "shared");
# `feedback` and `note` are always private.
KINDS = {
    "decision": ("dec", "D", False),
    "work_item": ("wi", "WI", False),
    "feedback": ("fb", "FB", True),
    "release": ("rel", "R", False),
    "research": ("res", "RS", False),
    "testrun": ("tr", "TR", False),
    "check": ("ck", "CK", False),
    "note": ("note", "N", True),
}
PREFIX_KIND = {prefix: kind for kind, (prefix, _, _) in KINDS.items()}
PRIVATE_KINDS = frozenset(k for k, (_, _, private) in KINDS.items() if private)

WORK_ITEM_TYPES = ("epic", "feature", "bug", "improvement", "chore", "task")
DEFAULT_WORK_ITEM_TYPE = "feature"
WORK_ITEM_STATES = (
    "intake",
    "needs_info",
    "deferred",
    "ready",
    "in_progress",
    "verifying",
    "released",
    "done",
    "declined",
    "duplicate",
    "cancelled",
    "archived",
)
WORK_STATES = WORK_ITEM_STATES
PROMOTED_WORK_ITEM_STATES = frozenset(("ready", "in_progress", "verifying", "released", "done"))
WORK_ITEM_VISIBILITIES = ("private", "shared")
PRIVATE_DEFAULT_WORK_ITEM_STATES = frozenset(("intake", "needs_info", "deferred", "declined", "duplicate"))
WORK_ITEM_BUCKETS = ("work", "telemetry", "suggestion")
# Physical Space slug for private personal records (always visibility="private", loome-env only).
PERSONAL_SPACE = "personal"
NON_HUMAN_ACTOR_PREFIXES = ("system:", "agent:")
BRIEF_TEXT_FIELDS = ("decision", "statement", "status_text", "summary", "question", "body", "next_step")
# Private channel/raw provenance fields belong on a linked private `feedback` record (FB-)
# and are rejected on any `work_item` whose visibility is `"shared"`.
PRIVATE_ONLY_WORK_ITEM_FIELDS = (
    "channel_origin",
    "reports",
    "prep",
    "callbacks",
    "rule_match",
    "repro_attempt",
    "attachments",
)
STATES = {
    "work_item": WORK_ITEM_STATES,
    "decision": ("proposed", "decided", "rejected"),
    "check": ("draft", "active", "suspect", "retired"),
}
DEFAULT_STATE = {"work_item": "intake", "decision": "proposed", "check": "draft"}

# Decision labels (docs/decisions.md (loome decision records), "decision labels and the capture
# loop"). Both are optional, so records written before the labels existed stay valid.
# `type`: who has the final say. `scope`: where the decision is kept. `scope` (one label) is not
# `scopes` (the list of <repo>:<path glob> a decision binds).
DECISION_TYPES = ("product", "technical", "process")
DECISION_SCOPES = ("loome", "project", "person")
# Decision origin provenance (D-e1415c7f): optional so historical records stay valid.
# `user_override` (user rejected/replaced AI recommendation) and `user_authored`
# (user-originated decision) carry high signal; `ai_recommended` (user accepted AI default)
# is kept as a low-weight, foldable audit trail.
DECISION_ORIGINS = ("user_override", "user_authored", "ai_recommended")
DECISION_ORIGIN_WEIGHTS = {
    "user_override": 3,
    "user_authored": 2,
    None: 1,  # legacy/unlabeled records remain neutral and compatible
    "ai_recommended": 0,
}
UNTYPED = "none"  # `q --type none`: decisions not labelled yet


def decision_origin_weight(origin: str | None) -> int:
    """Return the recall/check priority weight for a `decision_origin` value."""
    return DECISION_ORIGIN_WEIGHTS.get(origin if origin in DECISION_ORIGINS else None, 1)
# Actor provenance for decisions (docs/design/sedimentation-and-handoff-layer.md §8.2):
# `human:<user_slug>`, `agent:<role>`, or `legacy:unattributed` for backfilled legacy records.
DECIDED_BY_PREFIXES = ("human", "agent", "legacy")
LEGACY_UNATTRIBUTED = "legacy:unattributed"
DECIDED_BY_RE = re.compile(r"^(?:(?:human|agent):[A-Za-z0-9][A-Za-z0-9._-]{0,63}|legacy:unattributed)$")
CHECK_KINDS = ("test", "guard", "rubric")
CHECK_LEVELS = ("must-fix", "suggestion")
CHECK_WHEN_CODES = ("P", "D", "R", "M", "V", "C", "S")

# Lifecycle stage (docs/decisions.md (loome decision records), "split decisions by stage"). Optional so older
# records stay valid (`q --stage none` lists them). Derived from or validated against branch refs
# in `repos` (<repo>:<branch>) and `scopes` (<repo>@<branch>:<path glob> or <repo>:<branch>).
STAGES = ("prototype", "dev", "online")
STAGE_ORDER = {s: i for i, s in enumerate(STAGES)}
UNSTAGED = "none"  # `q --stage none`: records without a stage yet

PROTOTYPE_BRANCH_PREFIX = "proto/"
ONLINE_BRANCHES = frozenset(("main", "master", "prod", "production"))
ONLINE_BRANCH_PREFIXES = ("release/",)
RELEASE_TAG_RE = re.compile(
    r"^v\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?(?:\+[0-9A-Za-z.-]+)?$"
)
EXPLICIT_SCOPE_BRANCH_PREFIXES = (
    "proto/", "feat/", "feature/", "feat-", "fix/", "bugfix/", "hotfix/", "release/",
)
GLOB_CHARS = frozenset("*?[")

REL_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


# Keys that name a record, printed before every other key and in this order.
LEAD_KEYS = ("number", "full_number", "alias")


def user_number(legacy) -> dict:
    """The user's own number for a record, from its `legacy` values (empty when it has none).

    `number` is what people call it (`D-258`, `IN-20261128-001`); `full_number` is there
    when the stored value is qualified (`1.1.2/D-258`), which is what resolves as a ref.
    """
    first = next((x for x in legacy or [] if isinstance(x, str) and x), None)
    if first is None:
        return {}
    short = first.rsplit("/", 1)[-1] or first
    return {"number": short, **({"full_number": first} if short != first else {})}


def lead(value):
    """`value` with every object's keys in print order: the names first (LEAD_KEYS), then
    the rest sorted. Readers take the first ID they see, so the user's number comes first."""
    if isinstance(value, dict):
        rank = {k: i for i, k in enumerate(LEAD_KEYS)}
        return {k: lead(value[k]) for k in sorted(value, key=lambda k: (rank.get(k, len(rank)), k))}
    if isinstance(value, list):
        return [lead(v) for v in value]
    return value


class ModelError(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def uuid7() -> uuid.UUID:
    """RFC 9562 UUIDv7: 48-bit Unix milliseconds, version 7, variant 10, random rest."""
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    rand_a = rand >> 68 & 0xFFF
    rand_b = rand & ((1 << 62) - 1)
    value = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | rand_a << 64 | 0b10 << 62 | rand_b
    return uuid.UUID(int=value)


KEY_NAMESPACE = uuid.UUID("7f3b8c1e-4d2a-4c9b-8e5a-1a6f9c2d3e4f")


def new_id(kind: str) -> str:
    return f"{KINDS[kind][0]}-{uuid7()}"


def deterministic_id(kind: str, key: str) -> str:
    """Derive a deterministic UUIDv5 record ID from (kind, key) so machines converge."""
    if kind not in KINDS:
        raise ModelError("invalid", f"unknown kind {kind!r}; known: {', '.join(KINDS)}")
    if not isinstance(key, str) or not key:
        raise ModelError("invalid", "deterministic key must be a non-empty string")
    return f"{KINDS[kind][0]}-{uuid.uuid5(KEY_NAMESPACE, kind + chr(0) + key)}"


def validate_id(kind: str, ident: str) -> str:
    """Verify an explicit record ID matches its kind and carries a canonical UUID."""
    if not isinstance(ident, str) or kind_of(ident) != kind:
        raise ModelError("invalid", f"id {ident!r} does not match kind {kind!r}")
    _, rest = ident.split("-", 1)
    try:
        parsed = uuid.UUID(rest)
    except ValueError as exc:
        raise ModelError("invalid", f"id {ident!r} must end with a canonical UUID") from exc
    if str(parsed) != rest:
        raise ModelError("invalid", f"id {ident!r} must use canonical lowercase hyphenated UUID form")
    return ident


def kind_of(ident: str) -> str | None:
    return PREFIX_KIND.get(ident.split("-", 1)[0]) if "-" in ident else None


def alias_of(ident: str) -> str:
    kind = kind_of(ident)
    if kind is None:
        raise ModelError("invalid", f"not a loome record ID: {ident}")
    return f"{KINDS[kind][1]}-{ident.replace('-', '')[-8:]}"


def is_private(kind_or_id: str, data: dict | None = None) -> bool:
    """Return True when a record is private (user-only, never exported to shared project repos).

    Accepts either a kind name (e.g. `"feedback"`, `"work_item"`) or a record ID (`"fb-..."`,
    `"wi-..."`). For `work_item`, privacy is governed by `data["visibility"]`: only `"shared"`
    is non-private; missing `data` or any other visibility fails closed as private.
    """
    kind = kind_or_id if kind_or_id in KINDS else kind_of(kind_or_id)
    if kind in PRIVATE_KINDS:
        return True
    if kind == "work_item":
        if not isinstance(data, dict):
            return True
        return data.get("visibility") != "shared"
    return False


def version_hash(ident: str, kind: str, parents: list[str], data: dict, rev: int) -> str:
    # device and time stay out of the hash, so identical edits on two machines converge.
    body = canonical({"id": ident, "kind": kind, "parents": sorted(parents), "data": data, "rev": rev})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


_CONTEXT: dict[str, dict] = {}
_REPO_LOCAL_GIT_VARS = ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_PREFIX")


def git_context() -> dict:
    """Where the writer is: `branch` (a detached HEAD gives `detached`) and `repo` (the name of the
    work tree's top directory) of the current directory, or {} outside a git repo. Like the device
    and the time, it is kept beside a version and stays out of its hash."""
    import subprocess  # noqa: PLC0415
    cwd = os.getcwd()
    if cwd not in _CONTEXT:
        env = {k: v for k, v in os.environ.items() if k not in _REPO_LOCAL_GIT_VARS}
        ctx: dict = {}
        try:
            top = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True,
                                 text=True, env=env, stdin=subprocess.DEVNULL, timeout=5)
            if top.returncode == 0 and top.stdout.strip():
                branch = subprocess.run(["git", "-C", cwd, "symbolic-ref", "-q", "--short", "HEAD"],
                                        capture_output=True, text=True, env=env, stdin=subprocess.DEVNULL,
                                        timeout=5).stdout.strip()
                ctx = {"branch": branch or "detached", "repo": os.path.basename(top.stdout.strip())}
        except (OSError, subprocess.SubprocessError):
            ctx = {}
        _CONTEXT[cwd] = ctx
    return _CONTEXT[cwd]


def make_version(ident: str, kind: str, parents: list[str], parent_revs: list[int],
                 data: dict, device: str, context: bool = False) -> dict:
    """A new version. `context` adds the writer's git branch and repo: only for a record a user or
    agent command writes, never for versions loome makes itself (an auto-merge, a resolve)."""
    canonical(data)  # rejects NaN and non-JSON values early
    rev = 1 + max(parent_revs, default=0)
    return {"hash": version_hash(ident, kind, parents, data, rev), "id": ident, "kind": kind,
            "parents": sorted(parents), "rev": rev, "data": data, "device": device, "at": now(),
            **(git_context() if context else {})}


def branch_stage(branch: str) -> str:
    """Map a git branch or release tag name to its lifecycle stage."""
    if branch.startswith(PROTOTYPE_BRANCH_PREFIX) and len(branch) > len(PROTOTYPE_BRANCH_PREFIX):
        return "prototype"
    if (branch in ONLINE_BRANCHES or branch.startswith(ONLINE_BRANCH_PREFIXES)
            or RELEASE_TAG_RE.match(branch)):
        return "online"
    return "dev"


def parse_repo_ref(entry: str) -> tuple[str, str | None]:
    """Parse `<repo>` or `<repo>:<branch>` into `(repo, branch_or_none)`."""
    if not isinstance(entry, str):
        return "", None
    repo, sep, branch = entry.partition(":")
    if not sep:
        return repo.strip(), None
    return repo.strip(), (branch.strip() or None)


def parse_scope(entry: str) -> tuple[str, str | None, str]:
    """Parse `<repo>:<glob>` or `<repo>@<branch>:<glob>` into `(repo, branch_or_none, glob)`."""
    if not isinstance(entry, str):
        return "", None, ""
    lhs, sep, rhs = entry.partition(":")
    lhs = lhs.strip()
    if "@" in lhs:
        repo, branch = lhs.split("@", 1)
        repo = repo.strip()
        branch = branch.strip() or None
    else:
        repo, branch = lhs, None
    return repo, branch, (rhs.strip() if sep else "")


def match_branch_pattern(repo: str, branch: str, pattern: str) -> bool:
    """Match `branch` (in `repo`) against a `branch-glob` or `repo-glob:branch-glob` pattern."""
    if not isinstance(pattern, str) or not pattern or not isinstance(branch, str) or not branch:
        return False
    head, sep, tail = pattern.partition(":")
    if sep and not fnmatch.fnmatchcase(repo, head):
        return False
    return fnmatch.fnmatchcase(branch, tail if sep else head)


def is_branch_protected(
    repo: str,
    branch: str,
    delivery_cfg: dict | None = None,
    *,
    include_requirements: bool = False,
) -> bool:
    """Return True when `branch` in `repo` matches `delivery.branches.protect` (and optionally `requirements`)."""
    if not isinstance(branch, str) or not branch or not isinstance(delivery_cfg, dict):
        return False
    section = delivery_cfg.get("branches")
    if not isinstance(section, dict):
        return False
    protect = section.get("protect")
    patterns = [p for p in protect if isinstance(p, str) and p] if isinstance(protect, list) else []
    if include_requirements:
        reqs = section.get("requirements")
        if isinstance(reqs, dict):
            for ps in reqs.values():
                if isinstance(ps, list):
                    patterns.extend(p for p in ps if isinstance(p, str) and p)
    return any(match_branch_pattern(repo, branch, pat) for pat in patterns)


def _check_branch_pair(repo: str, branch: str, raw: str) -> None:
    if (not repo or not branch
            or any(c.isspace() for c in repo) or any(c.isspace() for c in branch)
            or branch.startswith("/") or branch.endswith("/") or "//" in branch):
        raise ModelError(
            "invalid",
            f"branch reference {raw!r} must have non-empty repo and well-formed branch without spaces or empty segments",
        )


def extract_branches(data: dict) -> list[tuple[str, str]]:
    """Return (repo, branch) pairs recorded in `repos` (<repo>:<branch>) or `scopes`."""
    found: list[tuple[str, str]] = []
    for entry in data.get("repos", []):
        if ":" in entry:
            repo, branch = entry.split(":", 1)
            _check_branch_pair(repo, branch, entry)
            found.append((repo, branch))
    for entry in data.get("scopes", []):
        lhs, _, rhs = entry.partition(":")
        if "@" in lhs:
            repo, branch = lhs.split("@", 1)
            _check_branch_pair(repo, branch, entry)
            found.append((repo, branch))
        elif (rhs and not any(c in GLOB_CHARS or c.isspace() for c in rhs)
              and (RELEASE_TAG_RE.match(rhs)
                   or ("." not in rhs and (rhs.startswith(EXPLICIT_SCOPE_BRANCH_PREFIXES)
                                           or rhs in ONLINE_BRANCHES or rhs in ("dev", "develop"))))):
            _check_branch_pair(lhs, rhs, entry)
            found.append((lhs, rhs))
    return found


def derive_stage(kind: str, data: dict) -> str | None:
    """Derive a record's stage from branch references in `repos`/`scopes`, top-level `branch`, or `release` kind."""
    branches = extract_branches(data)
    stages = {branch_stage(branch) for _, branch in branches}
    if kind in ("work_item", "decision"):
        top_branch = data.get("branch")
        if isinstance(top_branch, str) and top_branch.strip():
            tb = top_branch.strip()
            if not any(b == tb for _, b in branches):
                stages.add(branch_stage(tb))
    if len(stages) > 1:
        raise ModelError(
            "invalid",
            f"branches span multiple stages ({', '.join(sorted(stages))}); split into separate records",
        )
    inferred = next(iter(stages)) if stages else None
    if kind == "release":
        if inferred is not None and inferred != "online":
            raise ModelError("invalid", f"release records cannot reference {inferred!r} branches")
        return "online"
    return inferred


def is_valid_decided_by(value) -> bool:
    """Return True if `value` matches `human:<slug>`, `agent:<role>`, or `legacy:unattributed`."""
    return isinstance(value, str) and bool(DECIDED_BY_RE.match(value))


def validate_decided_by(value) -> str:
    """Validate and return a structured `decided_by` value, or raise ModelError."""
    if not is_valid_decided_by(value):
        raise ModelError(
            "invalid",
            f"decision decided_by {value!r} must be 'human:<slug>', 'agent:<role>', or '{LEGACY_UNATTRIBUTED}'",
        )
    return value


def check_decided_by(data: dict) -> str | None:
    """Return an error message when a decided decision lacks a valid `decided_by`, else None."""
    if data.get("status") != "decided":
        if "decided_by" in data and data["decided_by"] is not None and not is_valid_decided_by(data["decided_by"]):
            return f"invalid decided_by {data['decided_by']!r}"
        return None
    actor = data.get("decided_by")
    if not actor:
        return "missing decided_by on decided decision"
    if not is_valid_decided_by(actor):
        return f"invalid decided_by {actor!r}"
    return None


def validate(
    kind: str,
    data: dict,
    *,
    require_decided_by: bool = False,
    allow_legacy_decided_by=None,
) -> dict:
    """Check and normalize a record's data; returns a new dict."""
    if kind not in KINDS:
        raise ModelError("invalid", f"unknown kind {kind!r}; known: {', '.join(KINDS)}")
    if not isinstance(data, dict):
        raise ModelError("invalid", "record data must be a JSON object")
    out = dict(data)
    title = out.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ModelError("invalid", "record needs a non-empty title")
    if kind in STATES:
        out.setdefault("status", DEFAULT_STATE[kind])
        if out["status"] not in STATES[kind]:
            raise ModelError("invalid", f"{kind} status must be one of {', '.join(STATES[kind])}")
    if kind == "work_item":
        wtype = out.get("type")
        if wtype is None:
            out["type"] = DEFAULT_WORK_ITEM_TYPE
        elif not isinstance(wtype, str) or wtype not in WORK_ITEM_TYPES:
            raise ModelError("invalid", f"work_item type must be one of {', '.join(WORK_ITEM_TYPES)}")
        if "bucket" in out:
            if out["bucket"] is None:
                del out["bucket"]
            elif not isinstance(out["bucket"], str) or out["bucket"] not in WORK_ITEM_BUCKETS:
                raise ModelError("invalid", f"work_item bucket must be one of {', '.join(WORK_ITEM_BUCKETS)}")
        for pkey in PRIVATE_ONLY_WORK_ITEM_FIELDS:
            if pkey in out and out[pkey] is None:
                del out[pkey]
        vis = out.get("visibility")
        is_personal = matches_project(out, PERSONAL_SPACE, allow_unscoped=False)
        if vis is None:
            has_private_fields = any(pkey in out for pkey in PRIVATE_ONLY_WORK_ITEM_FIELDS)
            if (is_personal
                    or out["status"] in PRIVATE_DEFAULT_WORK_ITEM_STATES
                    or out.get("bucket") in ("telemetry", "suggestion")
                    or has_private_fields):
                out["visibility"] = "private"
            else:
                out["visibility"] = "shared"
        elif not isinstance(vis, str) or vis not in WORK_ITEM_VISIBILITIES:
            raise ModelError("invalid", f"work_item visibility must be one of {', '.join(WORK_ITEM_VISIBILITIES)}")
        elif is_personal and vis != "private":
            raise ModelError(
                "invalid",
                "personal space work_item must have visibility='private' (synced only to loome-env)",
            )
        if out["visibility"] == "shared":
            forbidden = [pkey for pkey in PRIVATE_ONLY_WORK_ITEM_FIELDS if pkey in out]
            if forbidden:
                raise ModelError(
                    "invalid",
                    f"shared work_item cannot contain private-only field(s): {', '.join(forbidden)}; "
                    "move them to a linked private feedback record",
                )
    if kind == "check":
        ckind = out.get("kind")
        if not isinstance(ckind, str) or ckind not in CHECK_KINDS:
            raise ModelError("invalid", f"check kind must be one of {', '.join(CHECK_KINDS)}")
        stmt = out.get("statement")
        if not isinstance(stmt, str) or not stmt.strip():
            raise ModelError("invalid", "check needs a non-empty statement")
        out.setdefault("level", "must-fix")
        if not isinstance(out["level"], str) or out["level"] not in CHECK_LEVELS:
            raise ModelError("invalid", f"check level must be one of {', '.join(CHECK_LEVELS)}")
        df = out.get("derived_from")
        if isinstance(df, str):
            df = [df]
        if not isinstance(df, list) or not df or not all(isinstance(v, str) and v.strip() for v in df):
            raise ModelError("invalid", "check derived_from must be a non-empty list of strings")
        out["derived_from"] = [v.strip() for v in df]
        if "when" in out and out["when"] is not None:
            when = [out["when"]] if isinstance(out["when"], str) else out["when"]
            if (not isinstance(when, list)
                    or not all(isinstance(w, str) and w in CHECK_WHEN_CODES for w in when)):
                raise ModelError("invalid", f"check when entries must be in {', '.join(CHECK_WHEN_CODES)}")
            out["when"] = list(dict.fromkeys(when))
        if "source_rev" in out and out["source_rev"] is not None:
            sr = out["source_rev"]
            if not isinstance(sr, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in sr.items()):
                raise ModelError("invalid", "check source_rev must be an object mapping upstream IDs to revision hashes")
        if "source_links" in out and out["source_links"] is not None:
            sl = out["source_links"]
            if (not isinstance(sl, dict)
                    or not all(isinstance(k, str) and isinstance(v, list) and all(isinstance(x, str) for x in v)
                               for k, v in sl.items())):
                raise ModelError("invalid", "check source_links must map upstream IDs to lists of link signatures")
        if "counts" in out and out["counts"] is not None:
            counts = out["counts"]
            if not isinstance(counts, dict):
                raise ModelError("invalid", "check counts must be an object")
            for ckey in ("hit", "acted", "ignored"):
                if ckey in counts:
                    cval = counts[ckey]
                    if isinstance(cval, bool) or not isinstance(cval, int) or cval < 0:
                        raise ModelError("invalid", f"check counts.{ckey} must be a non-negative integer")
            for tkey in ("last_hit", "last_selected"):
                if tkey in counts and counts[tkey] is not None and not isinstance(counts[tkey], str):
                    raise ModelError("invalid", f"check counts.{tkey} must be a string or null")
        for skey in ("approved_by", "approval_words", "retired_reason"):
            if skey in out and out[skey] is not None and not isinstance(out[skey], str):
                raise ModelError("invalid", f"check {skey} must be a string")
    for key in ("projects", "scopes", "topics", "legacy", "repos"):
        if key in out:
            value = out[key]
            if isinstance(value, str):
                value = [value]
            if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
                raise ModelError("invalid", f"{key} must be a list of strings")
            out[key] = value
    if kind == "decision":
        for key, allowed in (("type", DECISION_TYPES), ("scope", DECISION_SCOPES), ("decision_origin", DECISION_ORIGINS)):
            if key in out and out[key] is None:
                del out[key]  # `--set type=null` clears a label
            elif key in out and (not isinstance(out[key], str) or out[key] not in allowed):
                raise ModelError("invalid", f"decision {key} must be one of {', '.join(allowed)}")
        if "decided_by" in out:
            if out["decided_by"] is None:
                del out["decided_by"]
            elif (
                allow_legacy_decided_by is not None
                and isinstance(out["decided_by"], str)
                and out["decided_by"] == allow_legacy_decided_by
            ):
                pass  # Preserve unchanged pre-existing legacy actor during non-decided_by updates/migrations.
            else:
                out["decided_by"] = validate_decided_by(out["decided_by"])
        if require_decided_by and out.get("status") == "decided" and "decided_by" not in out:
            raise ModelError(
                "invalid",
                f"decided decision requires decided_by ('human:<slug>', 'agent:<role>', or '{LEGACY_UNATTRIBUTED}')",
            )
        if "chosen" in out:
            if out["chosen"] is None:
                del out["chosen"]
            elif not isinstance(out["chosen"], str) or not out["chosen"].strip():
                raise ModelError("invalid", "decision chosen must be a non-empty string")
        if "candidates" in out:
            if out["candidates"] is None:
                del out["candidates"]
            else:
                cands = out["candidates"]
                if not isinstance(cands, list) or not cands:
                    raise ModelError("invalid", "decision candidates must be a non-empty list of objects")
                for c in cands:
                    if not isinstance(c, dict):
                        raise ModelError("invalid", "each decision candidate must be a JSON object")
                    name = c.get("name")
                    comp = c.get("comparison") or c.get("summary")
                    if not isinstance(name, str) or not name.strip():
                        raise ModelError("invalid", "each decision candidate needs a non-empty name")
                    if not isinstance(comp, str) or not comp.strip():
                        raise ModelError("invalid", f"decision candidate {name!r} needs a non-empty comparison")
    for scope in out.get("scopes", []):
        if ":" not in scope:
            raise ModelError("invalid", f"scope {scope!r} must be <repo>:<path glob>")
    explicit_stage = None
    if "stage" in out:
        if out["stage"] is None:
            del out["stage"]
        elif not isinstance(out["stage"], str) or out["stage"] not in STAGES:
            raise ModelError("invalid", f"stage must be one of {', '.join(STAGES)}")
        else:
            explicit_stage = out["stage"]
    derived_stage = derive_stage(kind, out)
    if explicit_stage is not None and derived_stage is not None and explicit_stage != derived_stage:
        raise ModelError(
            "invalid",
            f"stage {explicit_stage!r} conflicts with {derived_stage!r} derived from record branches/kind",
        )
    if explicit_stage is None and derived_stage is not None:
        out["stage"] = derived_stage
    if "parent" in out and out["parent"] is None:
        del out["parent"]
    parent = out.get("parent")
    if parent is not None:
        if kind != "work_item":
            raise ModelError("invalid", "only work_items have a parent")
        if not isinstance(parent, str) or kind_of(parent) != "work_item":
            raise ModelError("invalid", "work_item parent must be a work_item ID")
    return out


def validate_rel(rel: str) -> None:
    if not REL_RE.match(rel):
        raise ModelError("invalid", f"link relation {rel!r} must be lower_snake_case")


# -- cross-layer pure helpers (Space/project, repo ref, actor/source, brief projection) --

def parse_repo_ref(entry: str) -> tuple[str, str | None]:
    """Split `<repo>:<branch>` into `(repo, branch)`; returns `(entry, None)` if unbranched."""
    if not isinstance(entry, str):
        return "", None
    raw = entry.strip()
    if ":" not in raw:
        return raw, None
    repo, branch = raw.split(":", 1)
    return repo.strip(), branch.strip() or None


def matches_project(data: dict | None, project: str | None, *, allow_unscoped: bool = False) -> bool:
    """Return True when `data` belongs to `project` (Space).

    Checks both scalar `project` and list `projects`. When `allow_unscoped=True`,
    records carrying neither `project` nor non-empty `projects` also match.
    """
    if not project:
        return True
    if not isinstance(data, dict):
        return allow_unscoped
    rec_project = data.get("project")
    rec_projects = data.get("projects")
    if isinstance(rec_projects, str):
        has_projects = bool(rec_projects)
        in_projects = rec_projects == project
    elif isinstance(rec_projects, (list, tuple, set)):
        has_projects = bool(rec_projects)
        in_projects = project in rec_projects
    else:
        has_projects = False
        in_projects = False
    if rec_project == project or in_projects:
        return True
    if allow_unscoped and rec_project is None and not has_projects:
        return True
    return False


def is_non_human_actor(actor: str | None) -> bool:
    """Return True for explicit non-human actor prefixes (`system:` or `agent:`)."""
    if not isinstance(actor, str):
        return False
    low = actor.strip().lower()
    return any(low.startswith(prefix) and len(low) > len(prefix) for prefix in NON_HUMAN_ACTOR_PREFIXES)


def normalize_actor(actor: str | None, aliases: dict[str, str] | None = None) -> str | None:
    """Normalize a human or non-human actor identifier using an optional alias table.

    Non-human identifiers keep their `system:` / `agent:` prefix (lowercased prefix).
    Human usernames are mapped through `aliases` (case-insensitive key match, cycle-safe).
    """
    if not isinstance(actor, str):
        return None
    cleaned = actor.strip()
    if not cleaned:
        return None
    low = cleaned.lower()
    for prefix in NON_HUMAN_ACTOR_PREFIXES:
        if low.startswith(prefix):
            rest = cleaned[len(prefix):].strip()
            return f"{prefix}{rest}" if rest else None
    if aliases:
        lookup = {
            str(k).strip().lower(): str(v).strip()
            for k, v in aliases.items()
            if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
        }
        seen: set[str] = set()
        cur = cleaned
        while cur.lower() in lookup and cur.lower() not in seen:
            seen.add(cur.lower())
            cur = lookup[cur.lower()]
        return cur
    return cleaned


def normalize_source(source: str | None) -> str | None:
    """Normalize a work-item `source` string to canonical lowercase hyphenated form."""
    if not isinstance(source, str):
        return None
    cleaned = source.strip().lower()
    if not cleaned:
        return None
    if cleaned == "self_proposed":
        return "self-proposed"
    return cleaned


def _brief_name_from(item: dict, *, include_id: bool = False) -> dict:
    """Identity keys for a brief projection.

    Store lookup briefs omit `alias` when `number` is present (so callers cannot report
    the alias in place of the number). `include_id=True` also includes `id` and `alias`
    for workflow views that key mutations by ID.
    """
    if "_numbers" in item and isinstance(item["_numbers"], dict):
        nums = item["_numbers"]
        named = {k: nums[k] for k in ("number", "full_number") if nums.get(k)}
        alias = item.get("_alias")
        rid = item.get("_id")
    else:
        named = {k: item[k] for k in ("number", "full_number") if item.get(k)}
        alias = item.get("alias")
        rid = item.get("id")
    if include_id:
        out: dict = {}
        if rid:
            out["id"] = rid
        if alias:
            out["alias"] = alias
        out.update(named)
        return out
    return named or ({"alias": alias} if alias else ({"id": rid} if rid else {}))


def _clip_text(value, clip: int) -> str:
    text = value if isinstance(value, str) else canonical(value)
    if not clip:
        return text
    text = " ".join(text.split())
    return text if len(text) <= clip else text[:clip] + "…"


def work_item_projection(
    item: dict,
    *,
    view: str = "compact",
    clip: int = 0,
    include_id: bool | None = None,
) -> dict:
    """Shared canonical projection for `ops.brief`, `work_items.brief`, and `landscape._work_item_brief`.

    Accepts either a store record envelope (`{"id", "alias", "rev", "kind", "data": {...}}`)
    or a normalized `work_items` dict (`{"_id", "_alias", "_numbers", "status", ...}`).
    """
    is_store_rec = "data" in item and isinstance(item.get("data"), dict)
    data = item["data"] if is_store_rec else item
    kind = item.get("kind") or ("work_item" if not is_store_rec else None)
    use_id = (not is_store_rec) if include_id is None else include_id
    out: dict = {
        **_brief_name_from(item, include_id=use_id),
        "rev": item.get("rev"),
        "status": data.get("status"),
        "type": data.get("type") if kind in ("decision", "work_item") else None,
        "visibility": data.get("visibility") if kind == "work_item" else None,
        "bucket": data.get("bucket") if kind == "work_item" else None,
        "scope": data.get("scope") if kind == "decision" else None,
        "decision_origin": data.get("decision_origin") if kind == "decision" else None,
        "project": data.get("project"),
        "parent": data.get("parent") if kind == "work_item" else None,
        "lane": data.get("lane") if kind == "work_item" else None,
        "stage": data.get("stage"),
        "phase": data.get("phase") if kind == "work_item" else None,
        "priority": data.get("priority"),
        "auto_start": data.get("auto_start") if kind == "work_item" else None,
        "repos": data.get("repos"),
        "date": data.get("date") or data.get("decided_at"),
        "title": _clip_text(data.get("title") or "", clip),
    }
    if view == "lookup":
        out["text"] = next((_clip_text(data[k], clip) for k in BRIEF_TEXT_FIELDS if data.get(k)), "")
        out["revised_by"] = [_brief_name_from(r) for r in item.get("revised_by", [])]
        out["superseded_by"] = [_brief_name_from(r) for r in item.get("superseded_by", [])]
        out["promoted_by"] = [_brief_name_from(r) for r in item.get("promoted_by", [])]
        out["conflicts"] = item.get("conflicts")
        out["branch_versions"] = item.get("branch_versions")
    return {k: v for k, v in out.items() if v not in (None, "", [])}
