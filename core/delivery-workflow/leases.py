"""Advisory leases on scarce shared resources for concurrent local sessions.

Ported from a project's own lease tool, with its file format unchanged, so a project
that still runs its own copy can share the lease directory during migration
(docs/ports.md). Commands: `delivery.py lease acquire|renew|release|release-all|
preempt|check|status|migrate`.

Files in the lease dir: <resource>.json (current lease), <resource>.queue.jsonl
(waiters), history.jsonl (one line per acquire/release/renew/takeover/preempt).

Queue order: a holder re-queued by preemption first, then urgent before normal,
then FIFO by queued_at. No automatic promotion: `status` flags entries waiting
longer than STARVE_MIN with "waiting_too_long" for a human to decide.
Renew past max_hold_min is denied while others wait. Preempt needs an urgent
priority, --confirmed-by-user, a holder past PREEMPT_EXEMPT_MIN and a grace period.
Waiters must retry `acquire` at least every QUEUE_EXPIRE_MIN (30) minutes: an
entry not seen for that long is dropped, including the head, so a vanished
session never blocks the queue. A pending preempt request lapses after its
grace plus PREEMPT_REQUEST_EXTRA_MIN (10) minutes.
An expired lease is free for whoever is at the head of the queue, its former
holder included. Mutual exclusion uses fcntl.flock on <dir>/.lock, which the
kernel releases when a process dies.
`migrate --from <dir> [--confirmed-by-user]` copies live leases and queue entries from an old
store once (existing entries here win; refuses while an old lease is held unless confirmed).
Exit codes (via delivery.py): 0 ok, 3 busy/denied (held, queued, not permitted), 2 usage, 1 other.
`check <resource> [--holder H]` fails with "busy" when a live lease is held by someone
other than H (used before (re)starting a singleton service).
Time can be overridden with env LEASE_NOW (ISO 8601) for tests.
Python standard library only.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

PRIORITIES = ("urgent", "normal")  # highest first
PREEMPT_LEVELS = {"urgent"}
STARVE_MIN = 30
PREEMPT_EXEMPT_MIN = 10
PREEMPT_REQUEST_EXTRA_MIN = 10
QUEUE_EXPIRE_MIN = 30
LOCK_WAIT_S = 10.0
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class LeaseError(ValueError):
    """`code` is "busy" (held, queued or not permitted) or "invalid" (bad input or state)."""

    def __init__(self, message, code="invalid", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def busy(message, **extra) -> LeaseError:
    return LeaseError(message, "busy", **extra)


def invalid(message) -> LeaseError:
    return LeaseError(message, "invalid")


def now():
    raw = os.environ.get("LEASE_NOW")
    t = datetime.fromisoformat(raw) if raw else datetime.now()
    return t if t.tzinfo else t.astimezone()


def iso(t):
    return t.isoformat(timespec="seconds")


def parse(s):
    return datetime.fromisoformat(s)


class Lock:
    """Global mutex: exclusive flock on <dir>/.lock, released by the kernel on exit."""

    def __init__(self, d):
        self.path = d / ".lock"

    def __enter__(self):
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(self.fd)
                    raise invalid(f"could not take lock {self.path}")
                time.sleep(0.02)

    def __exit__(self, *exc):
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


class Store:
    def __init__(self, d):
        self.dir = d

    def _write(self, path, text):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(text)
        os.replace(tmp, path)

    def lease(self, r):
        p = self.dir / f"{r}.json"
        return json.loads(p.read_text()) if p.exists() else None

    def save_lease(self, r, lease):
        p = self.dir / f"{r}.json"
        if lease is None:
            p.unlink(missing_ok=True)
        else:
            self._write(p, json.dumps(lease, indent=2) + "\n")

    def queue(self, r, t):
        p = self.dir / f"{r}.queue.jsonl"
        if not p.exists():
            return []
        q = [json.loads(line) for line in p.read_text().splitlines() if line.strip()]
        return [e for e in q if t - parse(e["seen_at"]) <= timedelta(minutes=QUEUE_EXPIRE_MIN)]

    def save_queue(self, r, q):
        p = self.dir / f"{r}.queue.jsonl"
        if q:
            self._write(p, "".join(json.dumps(e) + "\n" for e in q))
        else:
            p.unlink(missing_ok=True)

    def history(self, event, r, **fields):
        with open(self.dir / "history.jsonl", "a") as f:
            f.write(json.dumps({"at": iso(now()), "event": event, "resource": r, **fields}) + "\n")

    def resources(self):
        names = {p.name[:-5] for p in self.dir.glob("*.json")}
        names |= {p.name[: -len(".queue.jsonl")] for p in self.dir.glob("*.queue.jsonl")}
        return sorted(n for n in names if NAME_RE.match(n))


def expires_at(lease):
    return parse(lease["renewed_at"]) + timedelta(minutes=lease["ttl_min"])


def is_expired(lease, t):
    return t > expires_at(lease)


def ordered(q, t):
    return sorted(q, key=lambda e: (not e.get("requeued"), PRIORITIES.index(e["priority"]),
                                    parse(e["queued_at"])))


def position(q, holder):
    return next(i + 1 for i, e in enumerate(q) if e["holder"] == holder)


def new_lease(r, a, t, **extra):
    return {"resource": r, "holder": a.holder, "task": a.task, "priority": a.priority,
            "reason": a.reason, "acquired_at": iso(t), "renewed_at": iso(t),
            "ttl_min": a.ttl, "max_hold_min": a.max_hold, "restore": a.restore, **extra}


def grant(s, r, a, t, lease, event="acquire", **extra):
    """Give the lease to a.holder, recording a takeover if an expired lease existed."""
    nl = new_lease(r, a, t, **extra)
    s.save_lease(r, nl)
    s.save_queue(r, [e for e in s.queue(r, t) if e["holder"] != a.holder])
    prev = {"previous_holder": lease["holder"]} if lease and lease["holder"] != a.holder else {}
    if prev and event == "acquire":
        event = "takeover"
    s.history(event, r, holder=a.holder, task=a.task, priority=a.priority, **prev)
    return {"action": event, "lease": nl, **prev}


def enqueue(s, r, a, t, lease):
    """Upsert the caller's queue entry; raise "busy" unless the lease is free and it is head."""
    q = s.queue(r, t)
    old = next((e for e in q if e["holder"] == a.holder), None)
    q = [e for e in q if e["holder"] != a.holder]
    entry = {"holder": a.holder, "task": a.task, "priority": a.priority, "reason": a.reason,
             "queued_at": old["queued_at"] if old else iso(t), "seen_at": iso(t)}
    if old and old.get("requeued"):
        entry["requeued"] = True
    q = ordered(q + [entry], t)
    s.save_queue(r, q)
    if lease and not is_expired(lease, t):
        raise busy("busy", lease=lease, queue_position=position(q, a.holder))
    if q[0]["holder"] != a.holder:
        raise busy("not your turn", head=q[0]["holder"], queue_position=position(q, a.holder))


def cmd_acquire(s, a):
    r, t = a.resource, now()
    lease = s.lease(r)
    if lease and lease["holder"] == a.holder and not is_expired(lease, t):
        return renew(s, r, lease, t)
    enqueue(s, r, a, t, lease)
    return grant(s, r, a, t, lease)


def held(s, r, holder, force=False):
    lease = s.lease(r)
    if not lease:
        raise invalid(f"no lease on {r}")
    if lease["holder"] != holder and not force:
        raise busy("not holder", lease=lease)
    return lease


def renew(s, r, lease, t):
    over = t - parse(lease["acquired_at"]) > timedelta(minutes=lease["max_hold_min"])
    waiting = [e for e in s.queue(r, t) if e["holder"] != lease["holder"]]
    if over and waiting:
        raise busy("others waiting; release and re-queue", lease=lease, waiting=len(waiting))
    lease["renewed_at"] = iso(t)
    s.save_lease(r, lease)
    s.history("renew", r, holder=lease["holder"])
    return {"action": "renew", "lease": lease, "over_max_hold": over}


def cmd_renew(s, a):
    return renew(s, a.resource, held(s, a.resource, a.holder), now())


def cmd_release(s, a):
    r = a.resource
    lease = held(s, r, a.holder, a.force)
    s.save_lease(r, None)
    forced = lease["holder"] != a.holder
    s.history("release", r, holder=lease["holder"], by=a.holder, forced=forced)
    return {"action": "release", "released": lease, "restore": lease["restore"]}


def cmd_release_all(s, a):
    t, released, dequeued = now(), [], []
    for r in s.resources():
        lease = s.lease(r)
        if lease and lease["holder"] == a.holder:
            s.save_lease(r, None)
            s.history("release", r, holder=a.holder, by=a.holder, forced=False)
            released.append({"resource": r, "restore": lease["restore"]})
        q = s.queue(r, t)
        if any(e["holder"] == a.holder for e in q):
            s.save_queue(r, [e for e in q if e["holder"] != a.holder])
            dequeued.append(r)
    return {"action": "release-all", "released": released, "dequeued": dequeued}


def cmd_preempt(s, a):
    r, t = a.resource, now()
    if not a.confirmed_by_user:
        raise busy("preempt requires --confirmed-by-user")
    lease = s.lease(r)
    if not lease or is_expired(lease, t):
        enqueue(s, r, a, t, lease)
        return grant(s, r, a, t, lease)  # nothing to preempt: a normal acquire/takeover
    if lease["holder"] == a.holder:
        raise invalid("already holder")
    if a.priority not in PREEMPT_LEVELS or \
            PRIORITIES.index(a.priority) >= PRIORITIES.index(lease["priority"]):
        raise busy("preempt not allowed", lease=lease, allowed_levels=sorted(PREEMPT_LEVELS))
    exempt_end = parse(lease["acquired_at"]) + timedelta(minutes=PREEMPT_EXEMPT_MIN)
    if t < exempt_end:
        raise busy("holder in exempt period", lease=lease, retry_at=iso(exempt_end))
    req = lease.get("preempt_requested")
    if req and t > parse(req["at"]) + timedelta(
            minutes=req["grace_min"] + PREEMPT_REQUEST_EXTRA_MIN):
        req = None  # lapsed request no longer blocks others
    if req and req["by"] != a.holder:
        raise busy("preempt already pending", lease=lease)
    if not req:
        lease["preempt_requested"] = {"by": a.holder, "at": iso(t), "grace_min": a.grace_min,
                                      "task": a.task, "reason": a.reason}
        s.save_lease(r, lease)
        s.history("preempt_requested", r, holder=lease["holder"], by=a.holder, reason=a.reason)
        raise busy("notify holder, retry after grace", lease=lease)
    ready = parse(req["at"]) + timedelta(minutes=req["grace_min"])
    if t < ready:
        raise busy("notify holder, retry after grace", lease=lease, retry_at=iso(ready))
    out = grant(s, r, a, t, lease, event="preempt", preempted_from=lease["holder"])
    # Re-queue the preempted holder at the head with its original task.
    q = [e for e in s.queue(r, t) if e["holder"] != lease["holder"]]
    q.append({"holder": lease["holder"], "task": lease["task"], "priority": lease["priority"],
              "reason": lease["reason"], "queued_at": iso(t), "seen_at": iso(t),
              "requeued": True})
    s.save_queue(r, ordered(q, t))
    return out


def held_by_other(lease, holder, t):
    """Return the live lease when someone other than `holder` holds it, else None."""
    if lease and not is_expired(lease, t) and lease["holder"] != holder:
        return lease
    return None


def cmd_check(s, a):
    other = held_by_other(s.lease(a.resource), a.holder, now())
    if other:
        raise busy(f"{a.resource} held by {other['holder']} ({other.get('task', '')})",
                   holder=other["holder"], task=other.get("task", ""))
    return {"resource": a.resource, "free_for": a.holder}


def cmd_held(s, a):
    """Pass only when `holder` holds a live lease (used before starting a singleton)."""
    lease = s.lease(a.resource)
    if lease and not is_expired(lease, now()) and lease["holder"] == a.holder and a.holder:
        return {"resource": a.resource, "held_by": a.holder}
    other = held_by_other(lease, a.holder, now())
    raise busy(f"{a.resource} is not held by {a.holder or '(no holder given)'}",
               **({"holder": other["holder"], "task": other.get("task", "")} if other else {}))


def cmd_migrate(s, a):
    """Copy live leases and queue entries from an old store directory (`--from`) once.

    Entries already in this store win; expired leases and queue entries are skipped; re-running
    adds nothing. Refuses (busy, exit 3) while any old lease is live unless confirmed.
    """
    src_dir = Path(a.from_dir).expanduser()
    if not src_dir.is_dir():
        raise invalid(f"no such lease directory: {src_dir}")
    if src_dir.resolve() == s.dir.resolve():
        raise invalid("--from is this store's own directory")
    with Lock(src_dir):  # the old tool uses the same <dir>/.lock, so no half-written old entry is read
        return _migrate(s, Store(src_dir), src_dir, a)


def _migrate(s, old, src_dir, a):
    t = now()

    def mine(r):
        """This store's live lease on r, or None."""
        ls = s.lease(r)
        return ls if ls and not is_expired(ls, t) else None

    def same(r, lease):
        ours = s.lease(r)
        return bool(ours) and (ours["holder"], ours["acquired_at"]) == (lease["holder"], lease["acquired_at"])

    live = {r: ls for r in old.resources() if (ls := old.lease(r)) and not is_expired(ls, t)}
    # Already migrated (same holder and acquired_at here) is not "still held": re-runs go through.
    held = [{"resource": r, "holder": ls["holder"]} for r, ls in live.items() if not same(r, ls)]
    if held and not a.confirmed_by_user:
        raise busy("old store still holds live leases; stop their holders or pass --confirmed-by-user",
                   held=held)
    copied, skipped = {"leases": [], "queue": []}, []
    for r in old.resources():
        lease = old.lease(r)
        if lease and is_expired(lease, t):
            skipped.append({"resource": r, "kind": "lease", "reason": "expired"})
        elif lease and mine(r):
            skipped.append({"resource": r, "kind": "lease", "reason": "exists"})
        elif lease:  # none here, or only an expired one: the live old lease is copied
            s.save_lease(r, lease)
            s.history("migrate", r, holder=lease["holder"], source=str(src_dir))
            copied["leases"].append({"resource": r, "holder": lease["holder"]})
        queue = s.queue(r, t)
        have = {e["holder"] for e in queue}
        owner = (mine(r) or {}).get("holder")
        new = []
        for e in old.queue(r, t):
            if e["holder"] in have or e["holder"] == owner:
                skipped.append({"resource": r, "kind": "queue", "holder": e["holder"],
                                "reason": "exists" if e["holder"] in have else "holds the lease"})
            else:
                new.append(e)
                copied["queue"].append({"resource": r, "holder": e["holder"]})
        if new:
            s.save_queue(r, ordered(queue + new, t))
            s.history("migrate_queue", r, holders=[e["holder"] for e in new], source=str(src_dir))
    return {"action": "migrate", "from": str(src_dir), "to": str(s.dir), "copied": copied, "skipped": skipped}


def cmd_status(s, a):
    t = now()
    out = []
    for r in [a.resource] if a.resource else s.resources():
        lease = s.lease(r)
        if lease:
            lease = {**lease, "expired": is_expired(lease, t), "expires_at": iso(expires_at(lease))}
        q = [{**e, "waiting_too_long": t - parse(e["queued_at"]) > timedelta(minutes=STARVE_MIN)}
             for e in ordered(s.queue(r, t), t)]
        out.append({"resource": r, "lease": lease, "queue": q})
    return {"now": iso(t), "resources": out}


COMMANDS = {"acquire": cmd_acquire, "renew": cmd_renew, "release": cmd_release,
            "release-all": cmd_release_all, "preempt": cmd_preempt, "check": cmd_check,
            "held": cmd_held, "status": cmd_status, "migrate": cmd_migrate}
# Commands that only read: they create no lease directory, and with none there is nothing held.
READ_ONLY = {"check", "held", "status"}


def resource_name(value: str) -> str:
    if not NAME_RE.match(value):
        raise invalid(f"invalid resource name: {value!r} (lower case letters, digits, . _ -)")
    return value


def run(lease_dir: Path, command: str, a) -> dict:
    """Run one lease command under the directory lock; `a` carries the command's fields."""
    if getattr(a, "resource", None):
        resource_name(a.resource)
    if command in READ_ONLY and not lease_dir.is_dir():
        return COMMANDS[command](Store(lease_dir), a)  # no files to read: nothing is held
    lease_dir.mkdir(parents=True, exist_ok=True)
    with Lock(lease_dir):
        return COMMANDS[command](Store(lease_dir), a)
