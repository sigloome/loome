"""fingerprint: what exactly this environment runs, as one JSON document.

    loome.py fingerprint [--repo CLONE ...]

Reports the loome commit the user install came from, the resolved install
(managed files, config, the person layer), loome's pointers in every host file,
and per clone its HEAD, project config and rendered connectors. Each benchmark
arm records it, so two runs can be compared.

Two hashes per host file:
  loome_sha256  only loome's own entries in it (pointers, connectors), with
                machine paths replaced by placeholders ({loome}, ~, {repo}, ...),
                so the same inputs give the same value in any fake HOME;
  sha256        the whole file as it is now (hosts rewrite their state files, so
                this one changes between runs and is informational).
`digest` covers everything except the whole-file hashes and the paths.
Values are never read out: connector entries hold secret names only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import doctor, ledger, permissions, pointers, projectcfg, restore, retention
from .common import (
    CONFIG_NAME,
    LEDGER_NAME,
    LOOME_DIRNAME,
    USER_NAME,
    LoomeError,
    Scope,
    git,
    home,
    repo_root,
    sha256_bytes,
    sha256_file,
    user_scope,
)


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha(obj) -> str:
    return sha256_bytes(_canon(obj).encode("utf-8"))


def _placeholders(user: Scope, clone: Path | None = None) -> list[tuple[str, str]]:
    pairs = [(str(user.root), "{loome}"), (str(home()), "~")]
    # Host home variables (e.g. a tool's config dir) come from the adapters' dir_env.
    for var in pointers.dir_env_vars(user.root, user):
        if os.environ.get(var):
            pairs.append((str(Path(os.environ[var]).expanduser().resolve()), "{" + var + "}"))
    if clone is not None:
        pairs.append((str(clone), "{repo}"))
    return sorted(pairs, key=lambda p: -len(p[0]))


def _normal(obj, pairs):
    text = _canon(obj)
    for real, token in pairs:
        text = text.replace(json.dumps(real)[1:-1], token)
    return json.loads(text)


def _tree_digest(base: Path) -> str | None:
    if not base.is_dir():
        return None
    items = []
    for path in sorted(base.rglob("*")):
        rel = path.relative_to(base)
        if ".git" in rel.parts or path.is_dir():
            continue
        items.append([rel.as_posix(), "link:" + os.readlink(path) if path.is_symlink()
                      else sha256_file(path)])
    return _sha(items)


def _host_files(scope: Scope, records: list[dict], pairs) -> dict:
    by_file: dict[str, list] = {}
    for rec in records:
        where = str(Path(rec["path"]).parent) if rec["kind"] == "symlink" else rec.get("file", "")
        if rec["kind"] == "git-config":
            where = ".git/config"
        by_file.setdefault(where, []).append(rec)
    out = {}
    for where, recs in sorted(by_file.items()):
        path = scope.host / where
        entry = {"loome_sha256": _sha(sorted(_canon(_normal(r, pairs)) for r in recs)),
                 "entries": len(recs)}
        if path.is_file():
            entry["sha256"] = sha256_file(path)
        out[_normal(where, pairs) if os.path.isabs(where) else where] = entry
    return out


def _install(scope: Scope, pairs) -> dict:
    led = ledger.load(scope)
    if led is None:
        raise LoomeError(f"no install at {scope.root} (no {LEDGER_NAME})")
    files = sorted([p, e.get("sha256"), e.get("owner")] for p, e in led["files"].items())
    # Hashed with machine paths replaced: restore writes absolute launcher paths there.
    config = {p.name: _sha(_normal(p.read_text(encoding="utf-8"), pairs))
              for p in sorted((scope.root / CONFIG_NAME).glob("*")) if p.is_file()}
    problems, _warnings = doctor.diagnose(scope)
    return {"scope": scope.kind, "source": led.get("source"), "files_sha256": _sha(files),
            "config": config, "person_layer_sha256": _tree_digest(scope.root / USER_NAME),
            "doctor_problems": len(problems)}


def collect(clones: list[Path]) -> dict:
    user = user_scope()
    pairs = _placeholders(user)
    found = pointers.discover(user, [user.root])
    doc = {"loome": None, "install": _install(user, pairs),
           "host_files": _host_files(user, found, pairs), "repos": []}
    doc["loome"] = doc["install"]["source"]
    override = restore.retention_override(user.root, user)
    for clone in clones:
        root = repo_root(clone)
        cpairs = _placeholders(user, root)
        head = git(root, "rev-parse", "HEAD", check=False)
        cfg = projectcfg.project_config(root, user.root, mapped=False)
        entry = {"path": str(root),
                 "head": head.stdout.strip() if head.returncode == 0 else None,
                 "project_config_sha256": _tree_digest(
                     cfg.config_dir if cfg else root / LOOME_DIRNAME / CONFIG_NAME),
                 "retention": retention.project_modes(root, override)}
        records = pointers.connector_records(Scope("repo", root, user.root), [user.root])
        # The project's permission rules restore rendered into clone-local files.
        records += pointers.clone_permissions(user.root, pointers.clone_scope(user, root),
                                              permissions.empty())[1]
        if (root / LOOME_DIRNAME / LEDGER_NAME).is_file():
            rscope = Scope("repo", root, root / LOOME_DIRNAME)
            entry["repo_install"] = _install(rscope, cpairs)
            records += pointers.discover(rscope, [rscope.root])
        entry["host_files"] = _host_files(Scope("repo", root, user.root), records, cpairs)
        # Whether the hosts load the clone's files at all (machine-layer trust).
        entry["trust"] = {pkg: mod.trust_record(str(root))
                          for pkg, mod in pointers.adapter_modules(user.root, user)
                          if mod is not None and hasattr(mod, "trust_record")}
        doc["repos"].append(entry)
    stable = {"loome": doc["loome"],
              "install": {k: v for k, v in doc["install"].items() if k != "doctor_problems"},
              "host_files": {k: v["loome_sha256"] for k, v in doc["host_files"].items()},
              "repos": [{"head": r["head"], "project_config_sha256": r["project_config_sha256"],
                         "retention": r["retention"],
                         "repo_install": (r.get("repo_install") or {}).get("files_sha256"),
                         "trust": r["trust"],
                         "host_files": {k: v["loome_sha256"] for k, v in r["host_files"].items()}}
                        for r in doc["repos"]]}
    # The order of --repo arguments does not matter.
    stable["repos"].sort(key=_canon)
    doc["digest"] = _sha(stable)
    return doc


def run(clones: list[Path], out) -> int:
    doc = collect(clones)
    out.write(json.dumps(doc, indent=2, ensure_ascii=False, sort_keys=True) + "\n")
    return 0
