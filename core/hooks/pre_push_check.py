#!/usr/bin/env python3
"""Repo-level git pre-push merge check (docs/design/automatic-feedback-chain.md §8).

Invoked by `adapters/git/hooks/pre-push` with `<remote> <url>` on argv and
`<local_ref> <local_sha> <remote_ref> <remote_sha>` lines on stdin.

Only runs when the resolved `merge_check` pipeline stage is `enforce` and the
push targets a main branch (main, master, or <remote>/HEAD / origin/HEAD). Exits 0 otherwise.
Python standard library only; names no host tool.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
INSTALL_ROOT = HERE.parents[1]
WORKFLOW = INSTALL_ROOT / "core" / "delivery-workflow"
ZERO_SHA = "0" * 40


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def main_branches(root: Path, remote: str | None = None) -> set[str]:
    names = {"main", "master"}
    remotes = [r for r in (remote, "origin") if r]
    for r in dict.fromkeys(remotes):
        prefix = f"refs/remotes/{r}/"
        sym = _git(root, "symbolic-ref", "-q", f"{prefix}HEAD")
        if sym.startswith(prefix) and len(sym) > len(prefix):
            names.add(sym[len(prefix):])
    return names


def _primary_repo_root(repo_root: Path) -> Path:
    """Resolve the primary clone root for a linked git worktree, or return `repo_root`."""
    common = _git(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common:
        cp = Path(common).resolve()
        if cp.name == ".git" and cp.parent.is_dir():
            return cp.parent
    return repo_root


def _legacy_ok(install: Path, exc: Exception) -> bool:
    """Whether the legacy `.loome/config/` lookup may stand in for a resolver that failed: only on a
    machine without a central place; with one recorded, say so and read no (possibly stale) copy."""
    try:
        recorded = bool(json.loads((install / "local" / "environment.json").read_text(
            encoding="utf-8")).get("central_dir"))
    except Exception:  # noqa: BLE001
        recorded = False
    if recorded:
        print(f"loome: cannot resolve the project config ({exc}); a central place is recorded, so "
              "no local copy is used", file=sys.stderr)
    return not recorded


def _legacy_lookup(repo_root: Path, primary_root: Path, install_root: Path):
    """The pre-resolver lookup: the checkout's own `.loome/config/`, then the mapped project's."""
    for cand_root in dict.fromkeys((repo_root, primary_root)):
        cand = cand_root / ".loome" / "config" / "project.json"
        if not cand.is_symlink() and cand.is_file():
            return cand_root, cand
    try:
        from loome_install import repos  # noqa: PLC0415
        for cand_root in dict.fromkeys((repo_root, primary_root)):
            mapped = repos.project_for(install_root, cand_root)
            if mapped is not None:
                cand = mapped / ".loome" / "config" / "project.json"
                if not cand.is_symlink() and cand.is_file():
                    return mapped, cand
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _central_env_root(repo_root: Path, install_root: Path) -> Path:
    """The project root for a LOOME_PROJECT_CONFIG that names a central config: the resolver's root
    for the checkout being pushed, which is the checkout itself (never the central worktree)."""
    inst_dir = str(install_root / "install")
    sys.path.insert(0, inst_dir)
    try:
        from loome_install import projectcfg  # noqa: PLC0415
        found = projectcfg.project_config(repo_root, install_root)
        return found.project_root if found is not None else repo_root
    except Exception:  # noqa: BLE001
        return repo_root
    finally:
        if sys.path and sys.path[0] == inst_dir:
            sys.path.pop(0)


def resolve_project_and_repo(target: Path, install_root: Path = INSTALL_ROOT) -> tuple[Path | None, Path | None, str]:
    """Return (project_root, project_config_path, logical_repo_name)."""
    top_str = _git(target, "rev-parse", "--show-toplevel")
    repo_root = Path(top_str).resolve() if top_str else target.resolve()
    primary_root = _primary_repo_root(repo_root)
    proj_root: Path | None = None
    cfg: Path | None = None

    env_cfg = os.environ.get("LOOME_PROJECT_CONFIG")
    if env_cfg:
        cand = Path(env_cfg).expanduser()
        if not cand.is_symlink() and cand.is_file():
            cfg = cand.resolve()
            if (len(cfg.parents) >= 4 and cfg.parent.name == "config"
                    and cfg.parents[2].name == "projects" and cfg.parents[3].name == ".loome"):
                proj_root = _central_env_root(repo_root, install_root)  # a central config path
            else:
                proj_root = cfg.parents[2] if len(cfg.parents) >= 3 and cfg.parent.name == "config" else cfg.parent

    if cfg is None:
        # One resolver (loome_install.projectcfg): the central place, else the legacy
        # .loome/config/ of the checkout, or of the project a business repo is mapped to.
        inst_dir = str(install_root / "install")
        sys.path.insert(0, inst_dir)
        try:
            from loome_install import projectcfg  # noqa: PLC0415
            for cand_root in dict.fromkeys((repo_root, primary_root)):
                found = projectcfg.project_config(cand_root, install_root)
                if found is not None:
                    cand = found.config_dir / "project.json"
                    if not cand.is_symlink() and cand.is_file():
                        proj_root, cfg = found.project_root, cand
                        break
        except Exception as exc:  # noqa: BLE001
            if _legacy_ok(install_root, exc):
                proj_root, cfg = _legacy_lookup(repo_root, primary_root, install_root)
        finally:
            if sys.path and sys.path[0] == inst_dir:
                sys.path.pop(0)

    if proj_root is None or cfg is None or not cfg.is_file():
        return None, None, primary_root.name

    logical = primary_root.name
    candidate_names = list(dict.fromkeys((repo_root.name, primary_root.name)))
    candidate_roots = {repo_root, primary_root}
    try:
        doc = json.loads(cfg.read_text(encoding="utf-8"))
        delivery = doc.get("delivery") if isinstance(doc, dict) else {}
        if isinstance(delivery, dict):
            tests = delivery.get("tests")
            if isinstance(tests, dict):
                matched_test = next((n for n in candidate_names if n in tests), None)
                if matched_test:
                    logical = matched_test
                elif len(tests) == 1:
                    logical = next(iter(tests))
            repos_cfg = delivery.get("repositories")
            if isinstance(repos_cfg, dict):
                for name, entry in repos_cfg.items():
                    if name in candidate_names:
                        logical = name
                        break
                    if isinstance(entry, dict) and entry.get("path"):
                        ep = Path(entry["path"]).expanduser()
                        if not ep.is_absolute():
                            ep = (proj_root / ep).resolve()
                        if ep in candidate_roots:
                            logical = name
                            break
    except (OSError, ValueError):
        pass
    return proj_root, cfg, logical


def _evidence_roots(proj_root: Path | None, cfg_path: Path | None, install_root: Path = INSTALL_ROOT) -> list[Path]:
    """Candidate directories holding `<id>/gate-evidence.json`."""
    roots: list[Path] = []
    if cfg_path is not None and not cfg_path.is_symlink() and cfg_path.is_file():
        try:
            doc = json.loads(cfg_path.read_text(encoding="utf-8"))
            paths = doc.get("paths") if isinstance(doc, dict) else None
            req = paths.get("requirements") if isinstance(paths, dict) else None
            if isinstance(req, str) and req.strip():
                p = Path(req.strip()).expanduser()
                if not p.is_absolute() and proj_root is not None:
                    p = (proj_root / p).resolve()
                roots.append(p)
        except (OSError, ValueError):
            pass
    sr_env = os.environ.get("LOOME_STATE_ROOT")
    if sr_env:
        p = Path(sr_env).expanduser()
        roots.append((p if p.is_absolute() else (install_root.parent / p).resolve()) / "requirements")
    else:
        inst_dir = str(install_root / "install")
        sys.path.insert(0, inst_dir)
        try:
            from loome_install.common import Scope, resolve_state_root  # noqa: PLC0415
            host = install_root.parent
            home = Path(os.path.expanduser("~")).resolve()
            scope = Scope("user" if host == home else "repo", host, install_root)
            sr, _ = resolve_state_root(scope)
            roots.append(sr / "requirements")
        except Exception:  # noqa: BLE001
            roots.append(install_root / "local" / "requirements")
        finally:
            if sys.path and sys.path[0] == inst_dir:
                sys.path.pop(0)
    seen: set[Path] = set()
    out: list[Path] = []
    for r in roots:
        if r.is_dir() and not r.is_symlink():
            res = r.resolve()
            if res not in seen:
                seen.add(res)
                out.append(r)
    return out


def find_evidence_for_branch(branch: str, proj_root: Path | None, cfg_path: Path | None,
                             install_root: Path = INSTALL_ROOT) -> Path | None:
    """Return the unique gate-evidence.json claiming `branch`, or None."""
    if not branch:
        return None
    found: list[Path] = []
    for ev_root in _evidence_roots(proj_root, cfg_path, install_root=install_root):
        for f in sorted([*ev_root.glob("*/gate-evidence.json"), *ev_root.glob("*/*/gate-evidence.json")]):
            if f.is_symlink():
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and branch in (data.get("branches") or []):
                found.append(f)
    return found[0] if len(found) == 1 else None


def merge_check_is_enforced(cfg_path: Path) -> bool:
    """True only when resolved `delivery.pipeline.stages.merge_check.mode == 'enforce'`."""
    if cfg_path.is_symlink() or not cfg_path.is_file():
        return False
    try:
        doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(doc, dict):
        return False
    delivery = doc.get("delivery")
    proj_pipe = delivery.get("pipeline") if isinstance(delivery, dict) else None
    if not isinstance(proj_pipe, dict):
        return False
    wf_str = str(WORKFLOW)
    sys.path.insert(0, wf_str)
    try:
        import pipeline as pipeline_mod  # noqa: PLC0415
        user_root = Path(os.path.expanduser("~")) / ".loome"
        person_pipe, env_name, _, _ = pipeline_mod.load_person_layer(user_root)
        resolved = pipeline_mod.resolve(proj_pipe, person_pipe, env_name=env_name)
        return resolved["stages"]["merge_check"]["mode"] == "enforce"
    except Exception:  # noqa: BLE001
        return False
    finally:
        if sys.path and sys.path[0] == wf_str:
            sys.path.pop(0)


def run_checks_verify(
    cfg_path: Path,
    repo_name: str,
    repo_root: Path,
    *,
    diff_base: str | None = None,
    head_ref: str | None = None,
    paths: list[str] | None = None,
    evidence: Path | None = None,
) -> tuple[bool | None, str]:
    """Run `delivery.py checks verify` in `repo_root` and return (ok_or_none_on_crash, message)."""
    delivery = WORKFLOW / "delivery.py"
    if not delivery.is_file():
        return None, f"{delivery} not found"
    cmd = [sys.executable, "-B", str(delivery), "--config", str(cfg_path),
           "checks", "verify", "--repo", repo_name, "--root", str(repo_root)]
    if diff_base:
        cmd += ["--diff", diff_base]
    if head_ref:
        cmd += ["--head", head_ref]
    for p in paths or []:
        cmd += ["--path", p]
    if evidence is not None:
        cmd += ["--evidence", str(evidence)]
    proc = subprocess.run(cmd, cwd=str(repo_root), capture_output=True, text=True)
    if proc.returncode == 0:
        return True, ""
    try:
        env = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else None
    except ValueError:
        env = None
    if isinstance(env, dict) and not env.get("ok"):
        err = env.get("error") or {}
        if err.get("code") == "merge_check":
            violations = (err.get("result") or {}).get("violations") or []
            details = "; ".join(v.get("message", "") for v in violations[:5] if isinstance(v, dict))
            msg = err.get("message", "merge check failed")
            return False, f"{msg}: {details}" if details else msg
    return None, (proc.stderr or proc.stdout).strip()[:300]


def _pick_base(repo_root: Path, remote: str, branch: str, remote_sha: str, local_sha: str) -> str | None:
    if remote_sha and remote_sha != ZERO_SHA:
        if _git(repo_root, "cat-file", "-t", remote_sha) == "commit":
            return remote_sha
    for cand in (f"{remote}/{branch}", f"origin/{branch}", f"{local_sha}~1"):
        if cand and _git(repo_root, "rev-parse", "--verify", "-q", cand):
            return cand
    return None


def _run_public_hygiene_for_push(repo_root: Path, lines: list[str], *, install_root: Path = INSTALL_ROOT) -> tuple[int, str]:
    """Run public_hygiene.py --commits on pushed ranges when .loome-public-hygiene.json exists."""
    if not (repo_root / ".loome-public-hygiene.json").is_file():
        return 0, ""
    script = install_root / "core" / "hooks" / "public_hygiene.py"
    if not script.is_file():
        script = repo_root / "core" / "hooks" / "public_hygiene.py"
    if not script.is_file():
        return 0, ""
    for raw in lines:
        parts = raw.strip().split()
        if len(parts) < 4:
            continue
        _local_ref, local_sha, _remote_ref, remote_sha = parts[:4]
        if local_sha == ZERO_SHA:
            continue
        rev_range = local_sha if (not remote_sha or remote_sha == ZERO_SHA or _git(repo_root, "cat-file", "-t", remote_sha) != "commit") else f"{remote_sha}..{local_sha}"
        proc = subprocess.run(
            [sys.executable, "-B", str(script), "check", "--repo", str(repo_root), "--commits", rev_range],
            capture_output=True, text=True,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            return 1, detail or f"loome pre-push: public hygiene blocked push ({rev_range})"
    return 0, ""


def check_push_lines(repo_root: Path, remote: str, lines: list[str], *,
                     install_root: Path = INSTALL_ROOT) -> tuple[int, str]:
    """Check pre-push stdin lines; return (exit_code, stderr_message)."""
    hyg_rc, hyg_msg = _run_public_hygiene_for_push(repo_root, lines, install_root=install_root)
    if hyg_rc != 0:
        return hyg_rc, hyg_msg
    proj_root, cfg_path, repo_name = resolve_project_and_repo(repo_root, install_root=install_root)
    if cfg_path is None or not merge_check_is_enforced(cfg_path):
        return 0, ""
    mains = main_branches(repo_root, remote=remote)
    warnings: list[str] = []
    for raw in lines:
        parts = raw.strip().split()
        if len(parts) < 4:
            continue
        local_ref, local_sha, remote_ref, remote_sha = parts[:4]
        if local_sha == ZERO_SHA:
            continue  # branch deletion
        if not remote_ref.startswith("refs/heads/"):
            continue
        branch = remote_ref[len("refs/heads/"):]
        if branch not in mains:
            continue
        base = _pick_base(repo_root, remote, branch, remote_sha, local_sha)
        if not base:
            continue
        local_branch = local_ref.removeprefix("refs/heads/") if local_ref.startswith("refs/heads/") else branch
        ev = find_evidence_for_branch(local_branch, proj_root, cfg_path, install_root=install_root)
        if ev is None and local_branch != branch:
            ev = find_evidence_for_branch(branch, proj_root, cfg_path, install_root=install_root)
        ok, msg = run_checks_verify(
            cfg_path, repo_name, repo_root,
            diff_base=base, head_ref=local_sha, evidence=ev,
        )
        if ok is False:
            return 1, f"loome pre-push: merge check blocked push to {remote}/{branch}: {msg}"
        if ok is None and msg:
            warnings.append(f"loome pre-push: merge check could not run ({msg}); allowed")
    return 0, "\n".join(warnings)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    remote = argv[0] if argv else "origin"
    top = _git(Path.cwd(), "rev-parse", "--show-toplevel")
    if not top:
        return 0
    lines = sys.stdin.read().splitlines()
    code, msg = check_push_lines(Path(top), remote, lines)
    if msg:
        print(msg, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
