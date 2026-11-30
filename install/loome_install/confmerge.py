"""Merging loome's JSON config into a config repo that already has some (init, sync, migrate).

A config file (an env repo's `environments/<env>.json` or `connectors.json`, a project's
`.loome/config/permissions.json`) is compared item by item, never as text:

  - a list is a set of items (permission rules, hook groups, paths): items are added or
    removed one by one, so two machines' rules never conflict;
  - a connector (`servers.<name>`) is one item, replaced whole (the merge rule for connectors);
  - any other value (a posture key, a setting) is one item.

"mine" is what this machine has (its host settings, or what init brings), "theirs" is what the
repo holds, and "base" is what this machine last wrote there (kept by the caller; None the first
time). With a base this is a three-way merge, as git and chezmoi do it: a change on one side
wins, and only an item both sides changed differently is a conflict. Without one, items on one
side only are added (nothing is dropped) and differing values are conflicts.

A conflict is settled per item: "mine", "theirs" or "merge" (the stricter value for a posture
key, both sides' keys for an object with theirs winning a clash, else theirs). `replace`
makes the result exactly mine. Nothing is chosen silently: callers print `describe()` and pass
a strategy, or ask (`ask_tty`). Standard library only.
"""

from __future__ import annotations

import json
import sys

STRATEGIES = ("mine", "theirs", "merge")
META = ("generated_by", "description")  # loome's own bookkeeping, never a difference
_LIST = "[]"


def _canon(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def flatten(data: dict | None, path: tuple = ()) -> dict:
    """{item key: value}. A key is a tuple path; a list item's key ends with ("[]", item)."""
    out: dict = {}
    for k, v in (data or {}).items():
        if not path and k in META:
            continue
        p = path + (k,)
        if path == ("servers",):
            out[p] = v  # one connector, replaced whole
        elif isinstance(v, dict) and v:
            out.update(flatten(v, p))
        elif isinstance(v, list):
            for item in v:
                out[p + (_LIST, _canon(item))] = item
        else:
            out[p] = v
    return out


def unflatten(items: dict, meta: dict | None = None) -> dict:
    """The JSON object for items (lists sorted, so the same items give the same bytes)."""
    out: dict = dict(meta or {})
    lists: dict = {}
    for key in sorted(items, key=lambda k: [str(x) for x in k]):
        if len(key) >= 2 and key[-2] == _LIST:
            lists.setdefault(key[:-2], []).append(items[key])
            continue
        node = out
        for part in key[:-1]:
            node = node.setdefault(part, {})
        node[key[-1]] = items[key]
    for key, values in lists.items():
        node = out
        for part in key[:-1]:
            node = node.setdefault(part, {})
        node[key[-1]] = sorted(values, key=_canon)
    return out


def label(key: tuple) -> str:
    if len(key) >= 2 and key[-2] == _LIST:
        item = json.loads(key[-1])
        shown = " ".join(item) if isinstance(item, list) and all(isinstance(w, str) for w in item) \
            else key[-1]
        return f"{'.'.join(key[:-2])}: {shown}"
    return ".".join(key)


class Plan:
    """What merging mine into theirs would do."""

    def __init__(self, theirs: dict | None, mine: dict | None, base: dict | None = None):
        self.theirs_meta = {k: (theirs or {})[k] for k in META if k in (theirs or {})}
        self.mine_meta = {k: (mine or {})[k] for k in META if k in (mine or {})}
        t, m = flatten(theirs), flatten(mine)
        b = flatten(base) if base is not None else None
        # A key that is an object on one side and a value or list on the other is one item.
        for p in sorted(_shape_clashes([t, m] + ([b] if b is not None else [])), key=len):
            for items, data in ((t, theirs), (m, mine)) + (((b, base),) if b is not None else ()):
                for k in [k for k in items if k[:len(p)] == p]:
                    del items[k]
                value = _get(data, p)
                if value is not _MISSING:
                    items[p] = value
        self.theirs, self.mine = t, m
        self.add: dict = {}       # items mine has and the repo should get
        self.drop: list = []      # items the repo has and this machine removed since base
        self.keep: list = []      # items only the repo has (another machine's): kept
        self.conflicts: dict = {}  # key -> (theirs, mine)
        for key in sorted(set(t) | set(m), key=lambda k: [str(x) for x in k]):
            tv, mv = t.get(key, _MISSING), m.get(key, _MISSING)
            bv = b.get(key, _MISSING) if b is not None else _MISSING
            if _same(tv, mv):
                continue
            if b is not None and _same(mv, bv):
                if tv is not _MISSING:
                    self.keep.append(key)  # only the repo changed it: theirs stands
                continue
            if b is not None and _same(tv, bv):
                if mv is _MISSING:
                    self.drop.append(key)  # removed here since this machine last wrote it
                else:
                    self.add[key] = mv  # changed or added only here
                continue
            if tv is _MISSING:
                self.add[key] = mv
            elif mv is _MISSING:
                self.keep.append(key)
            else:
                self.conflicts[key] = (tv, mv)

    def empty(self) -> bool:
        return not (self.add or self.drop or self.conflicts)

    def describe(self, replace: bool = False) -> list[str]:
        """The diff, one line per item: + added, - removed, ~ conflict (repo -> this machine)."""
        lines = [f"+ {label(k)}" + ("" if len(k) >= 2 and k[-2] == _LIST else f" = {_short(v)}")
                 for k, v in self.add.items()]
        gone = self.drop + (self.keep if replace else [])
        lines += [f"- {label(k)}" for k in gone]
        lines += [f"~ {label(k)}: repo {_short(t)}, this machine {_short(m)}"
                  for k, (t, m) in self.conflicts.items()]
        return lines

    def result(self, strategy: str | None = None, choose=None, replace: bool = False,
               keep_drops: bool = False) -> dict:
        """The merged object. `choose(key, theirs, mine)` returns a strategy per conflict; else
        `strategy` decides every one. Raises ValueError when a conflict is left undecided.
        `keep_drops` leaves the repo's items this machine removed (nobody decided yet)."""
        meta = self.theirs_meta or self.mine_meta
        if replace:
            return unflatten(self.mine, meta)
        items = {k: v for k, v in self.theirs.items() if keep_drops or k not in self.drop}
        items.update(self.add)
        for key, (tv, mv) in self.conflicts.items():
            how = choose(key, tv, mv) if choose else strategy
            if how not in STRATEGIES:
                raise ValueError(f"conflict at {label(key)}: choose mine, theirs or merge")
            items[key] = mv if how == "mine" else tv if how == "theirs" else merged(key, tv, mv)
        return unflatten(items, meta)


def _shape_clashes(sides: list) -> set:
    """Paths that are a leaf (or list) on one side and hold deeper keys on another."""
    def leaf(key: tuple) -> tuple:
        return key[:-2] if len(key) >= 2 and key[-2] == _LIST else key
    leaves = [{leaf(k) for k in side} for side in sides]
    out = set()
    for i, mine in enumerate(leaves):
        for j, other in enumerate(leaves):
            if i == j:
                continue
            for k in mine:
                for o in other:
                    if len(o) > len(k) and o[:len(k)] == k and k not in other:
                        out.add(k)
    return {k for k in out if not any(len(x) < len(k) and k[:len(x)] == x for x in out)}


def _get(data, path: tuple):
    node = data or {}
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


class _Missing:
    def __repr__(self):
        return "<missing>"


_MISSING = _Missing()


def _same(a, b) -> bool:
    return (a is _MISSING and b is _MISSING) or (
        a is not _MISSING and b is not _MISSING and _canon(a) == _canon(b))


def _short(value) -> str:
    text = _canon(value)
    return text if len(text) <= 80 else text[:77] + "..."


def merged(key: tuple, theirs, mine):
    """Both sides of one conflict: a posture key keeps the stricter value, objects get both
    sides' keys (theirs wins a clash), anything else keeps theirs."""
    if len(key) == 2 and key[0] == "posture":
        from . import posture  # noqa: PLC0415
        return posture.stricter(key[1], theirs, mine)
    if isinstance(theirs, dict) and isinstance(mine, dict):
        out = dict(mine)
        out.update(theirs)
        return out
    return theirs


def ask_tty(out=None):
    """A `choose` that asks on the terminal, or None when stdin is not one."""
    if not sys.stdin.isatty():
        return None
    out = out or sys.stdout

    def choose(key, theirs, mine) -> str:
        print(f"conflict at {label(key)}:\n  repo:         {_short(theirs)}\n"
              f"  this machine: {_short(mine)}", file=out)
        while True:
            print("keep [m]ine (this machine's), take [t]heirs (the repo's), or [b]oth (merge)? ",
                  end="", file=out, flush=True)
            answer = sys.stdin.readline().strip().lower()
            if not answer:
                raise ValueError(f"conflict at {label(key)} left undecided")
            pick = {"m": "mine", "t": "theirs", "b": "merge"}.get(answer[:1])
            if pick:
                return pick
    return choose
