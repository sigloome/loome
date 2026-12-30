#!/usr/bin/env python3
"""Public-repository hygiene guard for git pre-commit, pre-push, and CI checks.

Opt-in per repository: runs only when `.loome-public-hygiene.json` (or `--config FILE`)
exists and sets `"enabled": true`. No-op (exit 0) for private repositories without it.

Checks two layers:
  1. Built-in generic rules (no private strings in the public repo):
     - Real-looking secrets/tokens/PEM private keys (excluding obvious synthetic fixtures).
     - Non-placeholder `/Users/<name>` or `/home/<name>` home paths.
     - Non-generic `*.local` mDNS hostnames.
  2. Optional private local/user denylist (never committed to public repos), loaded from:
     - `--private-config FILE` or `$LOOME_PUBLIC_HYGIENE_PRIVATE_CONFIG`, else
     - the person layer's `public-hygiene.json` (`<person_dir>/public-hygiene.json` or
       `~/.loome/user/public-hygiene.json`).
     Supports `forbidden_literals`, `forbidden_patterns` (regex, case-insensitive),
     `allowed_author_emails` (exact, case-insensitive), and `forbidden_author_patterns`.

Usage:
  public_hygiene.py check --staged [--repo DIR] [--config FILE] [--private-config FILE]
  public_hygiene.py check --tracked [--repo DIR] [--config FILE] [--private-config FILE]
  public_hygiene.py check --commits RANGE [--repo DIR] [--config FILE] [--private-config FILE]
  public_hygiene.py check [--repo DIR] [--config FILE] [--private-config FILE] FILE...

Exit codes: 0 clean (or not enabled), 1 hygiene violations found, 2 usage/config error.
Python standard library only; names no host tool.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

CONFIG_NAME = ".loome-public-hygiene.json"
PRIVATE_CONFIG_NAME = "public-hygiene.json"
PRIVATE_ENV_VAR = "LOOME_PUBLIC_HYGIENE_PRIVATE_CONFIG"

GENERIC_USERS = frozenset({
    "alice", "bob", "carol", "dave", "dev", "devuser", "user", "you", "me", "test", "foo", "bar",
    "a", "b", "x", "u", "ab", "fixture", "tmp", "home", "example", "...", "ab.", "someone",
    "owner", "colleague", "runner", "ci", "bot", "loome", "name", "nobody", "zed", "victim",
    "mock", "secret", "realperson", "admin", "tester", "engineer", "jane", "john",
    "person", "member", "work", "workspace", "demo", "sample", "contributor",
})

GENERIC_LOCAL_HOSTS = frozenset({
    "loome.local", "test.local", "example.local", "host.local", "dev.local",
    "workstation.local", "localhost.local", "machine.local", "node.local", "box.local",
    "env.local", "settings.local", "claude.local", "mise.local", "threading.local",
    "self.local", "user.local", "scope.local", "repo.local", "install.local",
})

# High-confidence secret patterns.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_\-]{15,}\b")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{15,}\b")),
    ("dingtalk-webhook", re.compile(r"oapi\.dingtalk\.com/robot/send\?access_token=[A-Za-z0-9]{16,}")),
    ("dingtalk-secret", re.compile(r"\bSEC[0-9a-f]{40,}\b")),
)

PEM_RE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
HOME_PATH_RE = re.compile(r"(?:/Users|/home)/([A-Za-z0-9][A-Za-z0-9_-]*)(?=/|\b)")
LOCAL_HOST_RE = re.compile(r"(?<![./A-Za-z0-9_-])([A-Za-z0-9][A-Za-z0-9-]*\.local)(?![.A-Za-z0-9_(])", re.I)

SYNTHETIC_SECRET_MARKERS = (
    "1234567890",
    "abcdef",
    "ABCDEF",
    "0123456789",
    "FAKE",
    "TEST",
    "DUMMY",
    "EXAMPLE",
    "PLACEHOLDER",
    "super-secret",
    "SecretToken",
    "UNIQUE_TEST_SECRET",
    "abcdefghijklmnopqrstuvwxyz",
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
)


class UsageError(Exception):
    pass


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "core.quotePath=false", *args],
        capture_output=True,
    )


def _repo_root(path: Path) -> Path | None:
    proc = _git(path, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        return None
    return Path(os.path.realpath(proc.stdout.decode("utf-8", "replace").strip()))


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:4096]


def _mask_secret(val: str) -> str:
    if len(val) <= 10:
        return val[:3] + "***"
    return val[:6] + "..." + val[-3:]


def _is_synthetic_secret(val: str) -> bool:
    low = val.lower()
    for marker in SYNTHETIC_SECRET_MARKERS:
        if marker.lower() in low:
            return True
    return False


def _load_json(path: Path, label: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"cannot read {label} ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise UsageError(f"{label} ({path}) must be a JSON object")
    return data


def _find_repo_config(root: Path, explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        return p if p.is_absolute() else (Path.cwd() / p)
    cand = root / CONFIG_NAME
    return cand if cand.is_file() and not cand.is_symlink() else None


def _find_private_config(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit).expanduser()
        if not p.is_file():
            raise UsageError(f"private config not found: {p}")
        return p
    env_p = os.environ.get(PRIVATE_ENV_VAR, "").strip()
    if env_p:
        p = Path(env_p).expanduser()
        return p if p.is_file() else None

    home = Path(os.path.expanduser("~"))
    loome_home = home / ".loome"
    # Check person checkout from ~/.loome/local/environment.json first so edits in loome-env take effect immediately.
    env_meta = loome_home / "local" / "environment.json"
    if env_meta.is_file() and not env_meta.is_symlink():
        try:
            doc = json.loads(env_meta.read_text(encoding="utf-8"))
            person = doc.get("person") if isinstance(doc, dict) else None
            if isinstance(person, str) and person.strip():
                cand = Path(person.strip()).expanduser() / PRIVATE_CONFIG_NAME
                if cand.is_file() and not cand.is_symlink():
                    return cand
        except (OSError, ValueError):
            pass
    landed = loome_home / "user" / PRIVATE_CONFIG_NAME
    if landed.is_file() and not landed.is_symlink():
        return landed
    return None


def _compile_private_rules(priv: dict[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "patterns": [],
        "allowed_author_emails": set(),
        "forbidden_author_patterns": [],
    }
    if not priv:
        return out
    for lit in priv.get("forbidden_literals") or []:
        if isinstance(lit, str) and lit:
            out["patterns"].append((f"private-literal", re.compile(re.escape(lit), re.I)))
    for pat in priv.get("forbidden_patterns") or []:
        if isinstance(pat, str) and pat:
            try:
                out["patterns"].append((f"private-pattern", re.compile(pat, re.I)))
            except re.error as exc:
                raise UsageError(f"invalid regex in private forbidden_patterns: {exc}") from exc
    for email in priv.get("allowed_author_emails") or []:
        if isinstance(email, str) and email.strip():
            out["allowed_author_emails"].add(email.strip().lower())
    for pat in priv.get("forbidden_author_patterns") or []:
        if isinstance(pat, str) and pat:
            try:
                out["forbidden_author_patterns"].append(re.compile(pat, re.I))
            except re.error as exc:
                raise UsageError(f"invalid regex in private forbidden_author_patterns: {exc}") from exc
    return out


def _matches_any_glob(rel: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(rel, g) for g in globs)


def check_text(
    rel: str,
    text: str,
    repo_cfg: dict[str, Any],
    priv_rules: dict[str, Any],
) -> list[str]:
    """Return list of human-readable violation strings for `rel`."""
    violations: list[str] = []
    ignore_paths = list(repo_cfg.get("ignore_paths") or [])
    if _matches_any_glob(rel, ignore_paths):
        return violations

    allow_pem_paths = list(repo_cfg.get("allow_pem_paths") or [])
    allow_users = set(GENERIC_USERS) | {u.lower() for u in (repo_cfg.get("allow_home_users") or []) if isinstance(u, str)}
    allow_local = set(GENERIC_LOCAL_HOSTS) | {h.lower() for h in (repo_cfg.get("allow_local_hosts") or []) if isinstance(h, str)}

    for lineno, line in enumerate(text.splitlines(), 1):
        # 1. Secrets
        for rule_name, rx in SECRET_PATTERNS:
            for m in rx.finditer(line):
                val = m.group(0)
                if not _is_synthetic_secret(val):
                    violations.append(f"{rel}:{lineno}: [{rule_name}] potential secret ({_mask_secret(val)})")

        if not _matches_any_glob(rel, allow_pem_paths) and PEM_RE.search(line):
            violations.append(f"{rel}:{lineno}: [private-key] PEM private key header")

        # 2. Non-placeholder home paths
        for m in HOME_PATH_RE.finditer(line):
            user = m.group(1)
            if user.lower() not in allow_users and not user.startswith(("<", "{", "$")):
                violations.append(f"{rel}:{lineno}: [home-path] local user home path ({m.group(0)})")

        # 3. Local .local hostnames
        for m in LOCAL_HOST_RE.finditer(line):
            host = m.group(1).lower()
            if host not in allow_local:
                violations.append(f"{rel}:{lineno}: [local-hostname] local machine hostname ({m.group(1)})")

        # 4. Private denylist (from ~/.loome/user/public-hygiene.json)
        for rule_name, rx in priv_rules["patterns"]:
            m = rx.search(line)
            if m:
                violations.append(f"{rel}:{lineno}: [{rule_name}] matched private denylist rule")
                break  # one private violation per line is enough without echoing private text

    return violations


def check_identity(
    name: str,
    email: str,
    source_label: str,
    priv_rules: dict[str, Any],
) -> list[str]:
    violations: list[str] = []
    ident = f"{name} <{email}>"
    low_email = email.strip().lower()
    allowed = priv_rules["allowed_author_emails"]
    if allowed and low_email and low_email not in allowed:
        violations.append(
            f"{source_label}: [author-email] email {email!r} is not in allowed_author_emails "
            f"(set with `git config user.email <public-email>`)"
        )
    for rx in priv_rules["forbidden_author_patterns"]:
        if rx.search(ident):
            violations.append(f"{source_label}: [author-identity] identity matches private denylist")
            break
    for _, rx in priv_rules["patterns"]:
        if rx.search(ident):
            violations.append(f"{source_label}: [author-identity] identity matches private denylist")
            break
    if LOCAL_HOST_RE.search(email):
        host = LOCAL_HOST_RE.search(email).group(1).lower()  # type: ignore[union-attr]
        if host not in GENERIC_LOCAL_HOSTS:
            violations.append(f"{source_label}: [author-email] local hostname in email ({email!r})")
    return violations


def _git_config_val(root: Path, key: str) -> str:
    proc = _git(root, "config", "--get", key)
    return proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else ""


def check_current_git_identity(root: Path, priv_rules: dict[str, Any]) -> list[str]:
    violations: list[str] = []
    author_name = os.environ.get("GIT_AUTHOR_NAME") or _git_config_val(root, "user.name")
    author_email = os.environ.get("GIT_AUTHOR_EMAIL") or _git_config_val(root, "user.email")
    committer_name = os.environ.get("GIT_COMMITTER_NAME") or author_name
    committer_email = os.environ.get("GIT_COMMITTER_EMAIL") or author_email

    if author_email:
        violations.extend(check_identity(author_name, author_email, "git author", priv_rules))
    if committer_email and (committer_name, committer_email) != (author_name, author_email):
        violations.extend(check_identity(committer_name, committer_email, "git committer", priv_rules))
    return violations


def check_commits(
    root: Path,
    rev_range: str,
    repo_cfg: dict[str, Any],
    priv_rules: dict[str, Any],
) -> list[str]:
    violations: list[str] = []
    proc = _git(root, "log", rev_range, "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s%x1f%b%x1e")
    if proc.returncode != 0:
        return [f"commits ({rev_range}): git log failed: {proc.stderr.decode('utf-8', 'replace').strip()}"]

    commits = [c for c in proc.stdout.decode("utf-8", "replace").split("\x1e") if c.strip("\r\n")]
    for entry in commits:
        parts = entry.strip("\r\n").split("\x1f")
        if len(parts) < 7:
            continue
        sha, an, ae, cn, ce, subj, body = parts[:7]
        short = sha[:10]
        violations.extend(check_identity(an, ae, f"commit {short} author", priv_rules))
        if (cn, ce) != (an, ae):
            violations.extend(check_identity(cn, ce, f"commit {short} committer", priv_rules))

        msg_text = f"{subj}\n{body}"
        for msg_v in check_text(f"commit:{short}:message", msg_text, repo_cfg, priv_rules):
            violations.append(msg_v)

        # Check blobs added/modified by this commit.
        diff_proc = _git(root, "diff-tree", "--no-commit-id", "--name-only", "-r", "--diff-filter=ACMR", "--root", sha)
        if diff_proc.returncode == 0:
            for rel in diff_proc.stdout.decode("utf-8", "replace").splitlines():
                rel = rel.strip()
                if not rel:
                    continue
                blob = _git(root, "show", f"{sha}:{rel}")
                if blob.returncode != 0 or _is_binary(blob.stdout):
                    continue
                text = blob.stdout.decode("utf-8", "replace")
                for fv in check_text(rel, text, repo_cfg, priv_rules):
                    violations.append(f"commit {short} {fv}")
    return violations


def cmd_check(args: list[str]) -> int:
    repo_arg: str | None = None
    config_arg: str | None = None
    private_arg: str | None = None
    staged = False
    tracked = False
    commits_range: str | None = None
    files: list[str] = []

    while args:
        a = args.pop(0)
        if a == "--repo":
            if not args:
                raise UsageError("--repo needs a value")
            repo_arg = args.pop(0)
        elif a == "--config":
            if not args:
                raise UsageError("--config needs a value")
            config_arg = args.pop(0)
        elif a == "--private-config":
            if not args:
                raise UsageError("--private-config needs a value")
            private_arg = args.pop(0)
        elif a == "--staged":
            staged = True
        elif a == "--tracked":
            tracked = True
        elif a == "--commits":
            if not args:
                raise UsageError("--commits needs a revision range")
            commits_range = args.pop(0)
        elif a == "--":
            files.extend(args)
            args = []
        elif a.startswith("-"):
            raise UsageError(f"unknown option: {a}")
        else:
            files = [a, *args]
            args = []

    base_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd()
    root = _repo_root(base_dir)
    if root is None:
        raise UsageError("not in a git repository")

    cfg_path = _find_repo_config(root, config_arg)
    if cfg_path is None:
        return 0
    if not cfg_path.is_file():
        raise UsageError(f"config not found: {cfg_path}")

    repo_cfg = _load_json(cfg_path, "public hygiene config")
    if not repo_cfg.get("enabled", False):
        return 0

    priv_path = _find_private_config(private_arg)
    priv_cfg = _load_json(priv_path, "private public hygiene config") if priv_path else None
    priv_rules = _compile_private_rules(priv_cfg)

    violations: list[str] = []

    if commits_range:
        violations.extend(check_commits(root, commits_range, repo_cfg, priv_rules))
    elif staged:
        violations.extend(check_current_git_identity(root, priv_rules))
        proc = _git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR")
        rels = [p.strip() for p in proc.stdout.decode("utf-8", "replace").splitlines() if p.strip()]
        for rel in rels:
            blob = _git(root, "show", f":{rel}")
            if blob.returncode != 0 or _is_binary(blob.stdout):
                continue
            violations.extend(check_text(rel, blob.stdout.decode("utf-8", "replace"), repo_cfg, priv_rules))
    elif tracked or not files:
        violations.extend(check_current_git_identity(root, priv_rules))
        proc = _git(root, "ls-files")
        rels = [p.strip() for p in proc.stdout.decode("utf-8", "replace").splitlines() if p.strip()]
        for rel in rels:
            p = root / rel
            if not p.is_file() or p.is_symlink():
                continue
            data = p.read_bytes()
            if _is_binary(data):
                continue
            violations.extend(check_text(rel, data.decode("utf-8", "replace"), repo_cfg, priv_rules))
    else:
        for f in files:
            p = Path(f).expanduser()
            abs_p = p if p.is_absolute() else (Path.cwd() / p)
            if not abs_p.is_file():
                continue
            try:
                rel = str(abs_p.resolve().relative_to(root))
            except ValueError:
                rel = str(abs_p)
            data = abs_p.read_bytes()
            if _is_binary(data):
                continue
            violations.extend(check_text(rel, data.decode("utf-8", "replace"), repo_cfg, priv_rules))

    if violations:
        print(f"public-hygiene: BLOCK ({len(violations)} issue(s) found):", file=sys.stderr)
        for v in violations[:50]:
            print(f"  - {v}", file=sys.stderr)
        if len(violations) > 50:
            print(f"  ... ({len(violations) - 50} more)", file=sys.stderr)
        print("public-hygiene: fix the issues above before committing/pushing to a public repo.", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] != "check":
        print(
            "usage: public_hygiene.py check [--staged | --tracked | --commits RANGE | FILE...] "
            "[--repo DIR] [--config FILE] [--private-config FILE]",
            file=sys.stderr,
        )
        return 2
    try:
        return cmd_check(argv[1:])
    except UsageError as exc:
        print(f"public-hygiene: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
