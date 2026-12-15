"""Run an untrusted grade probe on a private copy, separate from the trusted evaluator."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "run"))
import confine  # noqa: E402


def validate_tree(app: Path, workspace: Path) -> None:
    if not app.is_dir() or app.resolve() != workspace.resolve() / app.relative_to(workspace):
        raise confine.ConfineError("fixture is missing or its path crosses a symlink")
    if any(p.is_symlink() or not (p.is_dir() or p.is_file() and p.stat().st_nlink == 1)
           for p in app.rglob("*")):
        raise confine.ConfineError("fixture contains a link or special file")


def run(app: Path, argv: list[str], *, timeout: int, hidden: Path | None = None):
    """Run one probe. Only a trusted executable and paths inside the copy may be used."""
    reason = confine.available()
    if reason:
        raise confine.ConfineError(reason)
    binary = Path(argv[0]).resolve(strict=True)
    validate_tree(app, app.parent)
    with tempfile.TemporaryDirectory(prefix="grade-probe-") as tmp:
        base = Path(tmp).resolve()
        work, control = base / "work", base / "control"
        control.mkdir()
        work.mkdir()
        home = work / "home"
        home.mkdir()
        copy = work / "app"
        shutil.copytree(app, copy, symlinks=True)
        validate_tree(copy, work)
        args = []
        for arg in argv[1:]:
            if hidden and arg == str(hidden):
                dest = work / "hidden.mjs"
                shutil.copyfile(hidden, dest)
                args.append(str(dest))
            elif Path(arg).is_absolute():
                args.append(str(copy / Path(arg).relative_to(app)))
            else:
                args.append(arg)
        real = confine.real_home()
        prefix = confine.toolchain(binary, real)
        profile = confine.profile(work, control, "probe", real, temp_roots=[work], reads=[prefix])
        # Tighten the trial profile: no generic temp reads, external calls or access to the grader.
        reads = [work, prefix, "/System", "/usr", "/bin", "/sbin", "/Library/Apple",
                 "/opt/homebrew/Cellar", "/private/etc", "/private/var/db/dyld"]
        profile += "(deny file-read-data)\n"
        profile += "(allow file-read-data " + " ".join(f"(subpath {confine.q(p)})" for p in reads) + ")\n"
        # macOS dyld's libignition opens / as an openat base. Allow only the directory itself.
        profile += '(allow file-read-data (literal "/"))\n'
        profile += '(allow file-read-data (literal "/dev/null") (literal "/dev/urandom"))\n'
        profile += r'(deny file-read-data (regex #"/(\.mcp\.json|\.?npmrc|\.env(\.[^/]*)?)$"))' + "\n"
        profile += "(deny network*)\n"
        path = control / "profile.sb"
        path.write_text(profile)
        confine.selftest(path, work, control, temp_roots=[work])
        env = {"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(work), "LANG": "en_US.UTF-8"}
        return subprocess.run([confine.SANDBOX_EXEC, "-f", str(path), str(binary), *args],
                              cwd=copy, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=timeout)
