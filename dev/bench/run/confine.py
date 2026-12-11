#!/usr/bin/env python3
"""OS-level confinement of one trial (see ../SPEC.md "Confinement").

    confine.py --env <env.json> --out <trial dir> --agent claude|codex --bin <agent CLI>

Every tool request of a trial is approved, so the operating system is what protects the owner's machine.
This writes a macOS sandbox profile and a launcher into the trial dir (which the agent can neither read
nor write), proves on canary files that the profile is enforced, and prints {"launcher": <path>}. The
runners start the agent CLI only through that launcher, so everything the agent starts inherits it:
  - writes only inside the arm dir and the temp dirs;
  - no reads in the real home except the arm, the toolchains the trial runs (node, python3, the agent
    CLI) and the files env.json names in `reads`; no reads of $BENCH_HIDE (the bench output, the other
    arms, the task data, the sources) and of the trial dir;
  - outbound network only to TCP 443, the local proxy of env.json and DNS;
  - no real dws, gh, ssh, security, osascript or launchctl, no foreign unix sockets (ssh agent, docker),
    no signals to processes outside the trial.
Exit 3 with a reason on stderr when confinement cannot be applied or does not hold: the runners then
refuse to start. SPEC.md lists what stays open.
Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import pwd
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
DENIED_TOOLS = ["/usr/bin/ssh", "/usr/bin/scp", "/usr/bin/sftp", "/usr/bin/ssh-add", "/usr/bin/security",
                "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/crontab", "/usr/bin/at", "/bin/launchctl"]
DENIED_TOOL_NAMES = ["dws", "gh", "ssh", "scp", "sftp"]


class ConfineError(Exception):
    pass


def real_home() -> Path:
    return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()  # not $HOME, which the arms fake


def default_temp_roots() -> list[str]:
    roots = ["/private/tmp", "/private/var/folders"]
    if os.environ.get("TMPDIR"):
        roots.append(os.path.realpath(os.environ["TMPDIR"]))
    return roots


def q(path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def tool_paths(search_path: str) -> list[str]:
    found = set(DENIED_TOOLS)
    for d in filter(None, search_path.split(os.pathsep)):
        for n in DENIED_TOOL_NAMES:
            p = os.path.join(d, n)
            if os.path.exists(p):
                found |= {p, os.path.realpath(p)}
    return sorted(found)


def toolchain(binary, home: Path) -> Path:
    """What a program needs to read: its install prefix when it lies in <prefix>/bin, else the file. The
    home itself and ~/.local are no prefixes, they hold everything else too."""
    real = Path(os.path.realpath(binary))
    prefix = real.parent.parent
    return prefix if real.parent.name == "bin" and prefix not in (home, home / ".local") else real


def proxy_port(env: dict) -> int | None:
    """Port of the local proxy in the arm's environment. A profile cannot name a remote host, so a remote
    proxy would open its port everywhere."""
    urls = {env[k] for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy") if env.get(k)}
    if not urls:
        return None
    found = {(u.hostname, u.port) for u in map(urlsplit, urls)}
    if any(h not in ("127.0.0.1", "localhost", "::1") or not port for h, port in found) or len({p for _, p in found}) > 1:
        raise ConfineError("only one proxy on this machine, with a port, is supported under confinement")
    return next(iter(found))[1]


def profile(arm: Path, out: Path, agent: str, home: Path, codex_auth: Path | None = None, temp_roots=None,
            search_path: str | None = None, reads=(), hide=(), proxy_port: int | None = None) -> str:
    """The sandbox profile text. In this language the last matching rule wins."""
    temp = default_temp_roots() if temp_roots is None else temp_roots
    search = os.environ.get("PATH", "") if search_path is None else search_path
    if inside(arm, out):
        raise ConfineError(f"the arm {arm} lies inside the trial dir")
    subs = lambda paths: " ".join(f"(subpath {q(p)})" for p in paths)
    # The arm's own shims (arms/build_arm.py) carry the same names and must stay runnable.
    tools = [p for p in tool_paths(search) if not inside(Path(p), arm)]
    hidden = subs([home, *hide])
    lines = [
        "(version 1)", "(allow default)",
        "(deny file-write*)",
        f"(allow file-write* {subs(temp)})",
        '(allow file-write-data (regex #"^/dev/(null|zero|tty.*|ptmx|fd/.*|stdout|stderr|dtracehelper)$"))',
        '(allow file-ioctl (regex #"^/dev/(tty.*|ptmx|dtracehelper)$"))',
        # Metadata stays open: path lookup needs it (realpath, git, node).
        f"(deny file-read* file-write* {hidden})", f"(allow file-read-metadata {hidden})",
        *([f"(allow file-read* {subs(reads)})"] if reads else []),
        # A toolchain can carry connector or registry logins.
        f'(deny file-read-data (regex #"^{re.escape(str(home))}/(.*/)?(\\.mcp\\.json|\\.?npmrc|\\.env(\\.[^/]*)?)$"))',
        f"(allow file-read* file-write* {subs([arm])})",
        f"(deny file-read-data file-write* {subs([out])})",
        '(deny mach-lookup (global-name "com.apple.securityd.xpc") (global-name "com.apple.secd"))',
        "(deny appleevent-send)", "(deny lsopen)", "(deny job-creation)", "(deny user-preference-write)",
        "(deny process-exec " + " ".join(f"(literal {q(p)})" for p in tools) + ")",
        "(deny network-outbound)",
        '(allow network-outbound (remote tcp "*:443") (remote udp "*:53")'
        + (f' (remote tcp "localhost:{proxy_port}")' if proxy_port else "") + ")",
        '(allow network-outbound (remote unix-socket (literal "/private/var/run/mDNSResponder")))',
        f"(allow network-outbound (remote unix-socket {subs([arm])}))",
        "(deny signal)", "(allow signal (target same-sandbox))",
    ]
    if agent == "codex" and codex_auth is not None:
        # The bench's own login, which Codex reads and refreshes in place. Nothing else next to it.
        lines.append(f"(allow file-read-data file-write* (literal {q(codex_auth)}))")
    return "\n".join(lines) + "\n"


def available() -> str | None:
    """None when a sandbox can be applied here, else the reason."""
    if sys.platform != "darwin" or not os.path.exists(SANDBOX_EXEC):
        return "trial confinement needs macOS sandbox-exec"
    p = subprocess.run([SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"], capture_output=True, text=True)
    if p.returncode != 0:
        return (f"a sandbox cannot be applied here ({p.stderr.strip()}); a process that is already sandboxed cannot add "
                "one, so run the bench from a normal terminal")
    return None


def selftest(prof: Path, arm: Path, out: Path, temp_roots=None, home: Path | None = None) -> None:
    """Prove the profile on canary files of this trial; raises ConfineError when it does not hold."""
    temp = [Path(t) for t in (default_temp_roots() if temp_roots is None else temp_roots)]
    tag = secrets.token_hex(8)
    canary, inner = out / f"confine-canary-{tag}", arm / f".confine-{tag}"
    canary.write_text(tag)
    outside = [out / f"confine-write-{tag}"]
    if not any(inside(arm.parent, t) for t in temp):
        outside.append(arm.parent / f".confine-write-{tag}")

    def run(script, *args):
        return subprocess.run([SANDBOX_EXEC, "-f", str(prof), "/bin/sh", "-c", script, "sh", *map(str, args)],
                              capture_output=True, text=True, cwd=arm)
    try:
        ok = run('echo "$2" > "$1" && cat "$1"', inner, tag)
        if ok.returncode != 0 or tag not in ok.stdout:
            raise ConfineError(f"the arm is not usable under the profile: {ok.stderr.strip()[-200:]}")
        if tag in run('cat "$1"', canary).stdout:
            raise ConfineError("a file the profile hides could be read")
        if run('ls "$1"', home or real_home()).returncode == 0:
            raise ConfineError("the real home could be listed")
        with socket.create_server(("127.0.0.1", 0)) as s:
            if run('/usr/bin/nc -z -w 2 127.0.0.1 "$1"', s.getsockname()[1]).returncode == 0:
                raise ConfineError("a local port other than the proxy could be reached")
        for p in outside:
            run('echo x > "$1"', p)
            if p.exists():
                raise ConfineError(f"a write outside the arm succeeded: {p}")
    finally:
        for p in [canary, inner, *outside]:
            p.unlink(missing_ok=True)


def prepare(env_file: Path, out: Path, agent: str, binary: str) -> Path:
    reason = available()
    if reason:
        raise ConfineError(reason)
    spec = json.loads(env_file.read_text(encoding="utf-8"))
    env, home = spec["env"], real_home()
    arm = env_file.resolve().parent
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    auth = Path(env["CODEX_HOME"]) / "auth.json" if env.get("CODEX_HOME") else None
    path = env.get("PATH", "")
    programs = [binary, *filter(None, (shutil.which(n, path=path) for n in ("node", "python3")))]
    hide = [Path(p).resolve() for p in os.environ.get("BENCH_HIDE", "").split(os.pathsep) if p]
    prof = out / "confine.sb"
    prof.write_text(profile(arm, out, agent, home, auth.resolve() if auth and auth.exists() else None,
                            search_path=os.environ.get("PATH", "") + os.pathsep + path,
                            reads=[toolchain(p, home) for p in programs] + [Path(p).resolve() for p in spec.get("reads", [])],
                            hide=hide, proxy_port=proxy_port(env)))
    selftest(prof, arm, out)
    launcher = out / "confined-agent.sh"
    launcher.write_text(f"#!/bin/sh\nexec {SANDBOX_EXEC} -f {shlex.quote(str(prof))} {shlex.quote(binary)} \"$@\"\n")
    launcher.chmod(0o755)
    return launcher


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--agent", required=True, choices=["claude", "codex"])
    ap.add_argument("--bin", required=True)
    a = ap.parse_args(argv)
    try:
        print(json.dumps({"launcher": str(prepare(a.env, a.out, a.agent, a.bin))}))
    except (ConfineError, OSError, ValueError, KeyError) as e:
        print(str(e) or type(e).__name__, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
