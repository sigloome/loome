#!/usr/bin/env python3
"""Local server for the review shell.

- Shell origin (default 127.0.0.1:4310): the shell (/), overlay/, data/, prd/,
  and GET /api/decisions?spec=<id> (read-only view of loome decisions).
- Stub origin (default 127.0.0.1:4311): stub/ pages, a second origin so the
  overlay's cross-origin postMessage path is exercised as with real apps.

Binds to loopback only. Both ports are declared in the workspace's loome
`delivery.ports` (services review-desk and review-desk-stub); start this server
through `delivery.py ports run review-desk`, which passes them (see README).

Decisions are never stored in this repo: they are read with
`loome data q --project <slug>` (slug from review-desk.json). Set
LOOME_DATA_PY to point at another loome_data.py, LOOME_DATA_DB at another store.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
SHELL_DIRS = ("shell", "overlay", "data", "prd", "local/prd", "local/anchors", "local/specs.json",
              "local/surfaces.json")
# Specs built from real PRD source go to local/specs.json (committed, D-16a3c017) and,
# when present, are served in place of the committed sample data/specs.json.
LOCAL_SPECS = ROOT / "local" / "specs.json"
LOCAL_ANCHORS = ROOT / "local" / "anchors"
LOCAL_ATTRIBUTION = ROOT / "local" / "attribution.json"
# Surface URLs for a device whose app ports differ from data/surfaces.json; generated
# (git-ignored) by the workspace's pm-demo start, served in place of the committed file.
LOCAL_SURFACES = ROOT / "local" / "surfaces.json"
SPEC_RE = re.compile(r"^[A-Z]+[0-9]*-[0-9]+[A-Z]?$")
DECISION_FIELDS = "number,full_number,alias,status,type,stage,title,question,recommendation,decision"
DECISION_STAGES = ("prototype", "dev", "online", "all")
CACHE_SECONDS = 10
CACHE_MAX = 200
# Shell pages run only their own scripts; spec HTML comes from a replaceable
# build script, so inline script in it must never execute.
SHELL_CSP = "script-src 'self'; object-src 'none'; base-uri 'none'"
_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_cache_lock = threading.Lock()
_stage_flag_cache: dict[tuple[str, int], bool] = {}


def project_config() -> dict:
    env_project = (os.environ.get("REVIEW_DESK_PROJECT") or "").strip()
    if env_project:
        return {"loome_project": env_project}
    env_cfg = (os.environ.get("REVIEW_DESK_CONFIG") or "").strip()
    if env_cfg:
        return json.loads(Path(env_cfg).expanduser().read_text(encoding="utf-8"))
    data_dir = (os.environ.get("REVIEW_DESK_DATA_DIR") or "").strip()
    if data_dir:
        candidate = Path(data_dir).expanduser() / "review-desk.json"
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    return json.loads((ROOT / "review-desk.json").read_text(encoding="utf-8"))


def specs_path() -> Path:
    return LOCAL_SPECS if LOCAL_SPECS.is_file() else ROOT / "data" / "specs.json"


def surfaces_path() -> Path:
    return LOCAL_SURFACES if LOCAL_SURFACES.is_file() else ROOT / "data" / "surfaces.json"


def load_surfaces() -> dict | None:
    """The served surfaces. A local copy generated before `rolePresets` existed gets the committed
    presets per surface id; None when the file is not a surfaces object (it is then served as it is)."""
    try:
        data = json.loads(surfaces_path().read_text(encoding="utf-8"))
        committed = json.loads((ROOT / "data" / "surfaces.json").read_text(encoding="utf-8"))
        presets = {s["id"]: s["rolePresets"] for s in committed["surfaces"] if "rolePresets" in s}
        for s in data["surfaces"]:
            if s.get("id") in presets:
                s.setdefault("rolePresets", presets[s["id"]])
        return data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def anchors_path(surface_id: str) -> Path:
    local = LOCAL_ANCHORS / f"{surface_id}.json"
    if LOCAL_SPECS.is_file() and local.is_file():
        return local
    return ROOT / "data" / "anchors" / f"{surface_id}.json"


def load_attribution(spec: str | None = None) -> dict:
    """Read the two-column change-attribution list (本次要求 / 我自行补充)."""
    src = LOCAL_ATTRIBUTION if LOCAL_ATTRIBUTION.is_file() else ROOT / "data" / "attribution.json"
    if not src.is_file():
        return {"ok": True, "requirement": "", "items": []}
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ok": False, "error": f"attribution: {exc}"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "attribution: root must be a JSON object"}
    raw_items = data.get("items", [])
    if not isinstance(raw_items, list):
        return {"ok": False, "error": "attribution: items must be a list"}
    items = [it for it in raw_items if isinstance(it, dict)]
    if spec:
        items = [it for it in items if it.get("spec") == spec]
    return {
        "ok": True,
        "requirement": data.get("requirement", "") if isinstance(data.get("requirement"), str) else "",
        "assumption": data.get("assumption", "") if isinstance(data.get("assumption"), str) else "",
        "items": items,
    }


def known_specs() -> set[str]:
    try:
        data = json.loads(specs_path().read_text(encoding="utf-8"))
        return set(data.get("specs", {}))
    except (OSError, ValueError):
        return set()


def loome_data_py() -> Path:
    env = os.environ.get("LOOME_DATA_PY")
    return Path(env).expanduser() if env else Path.home() / ".loome" / "core" / "store" / "loome_data.py"


def _supports_stage_flag(script: Path) -> bool:
    """Check per (script path, mtime) whether `loome data q` accepts `--stage`."""
    try:
        resolved = script.resolve()
        key = (str(resolved), resolved.stat().st_mtime_ns)
    except OSError:
        return False
    with _cache_lock:
        if key in _stage_flag_cache:
            return _stage_flag_cache[key]
    try:
        text = resolved.read_text(encoding="utf-8", errors="ignore")
        supported = '"--stage"' in text or "'--stage'" in text
    except OSError:
        supported = False
    with _cache_lock:
        _stage_flag_cache[key] = supported
    return supported


def query_decisions(spec: str, stage: str = "prototype") -> dict:
    """Product and technical decisions about one feature.

    Convention (see .agents/skills/review-desk-loome): a decision belongs to a
    feature when its title starts with "[<id>]". `--text` narrows the query;
    the prefix match and stage filter are enforced here so prototype review
    never mixes in engineering (`dev`) or shipped (`online`) decisions unless
    explicitly requested via `stage="all"`.
    """
    if stage not in DECISION_STAGES:
        return {"ok": False, "error": f"bad stage: {stage!r}"}
    cache_key = (spec, stage)
    with _cache_lock:
        hit = _cache.get(cache_key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
    script = loome_data_py()
    if not script.is_file():
        return {"ok": False, "error": f"loome_data.py not found at {script} (set LOOME_DATA_PY)"}
    try:
        slug = project_config()["loome_project"]
    except (OSError, ValueError, KeyError) as e:
        return {"ok": False, "error": f"review-desk.json: {e}"}
    db = os.environ.get("LOOME_DATA_DB")  # tests point this at a scratch store
    cmd = [sys.executable, "-B", str(script), *(["--db", db] if db else []),
           "q", "--project", slug, "--kind", "decision",
           *(["--stage", stage] if stage != "all" and _supports_stage_flag(script) else []),
           "--text", spec, "--limit", "0", "--fields", DECISION_FIELDS]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, cwd=str(ROOT))
        out = json.loads(proc.stdout or "{}")
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        return {"ok": False, "error": f"loome data failed: {e}"}
    if not isinstance(out, dict) or not out.get("ok"):
        return {"ok": False, "error": (proc.stderr or str(out))[:500]}
    prefix = f"[{spec}]"
    items = [
        r for r in out.get("data", [])
        if r.get("type") in ("product", "technical")
        and (r.get("title") or "").startswith(prefix)
        and (stage == "all" or r.get("stage") == stage)
    ]
    result = {"ok": True, "project": slug, "spec": spec, "stage": stage, "items": items}
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            _cache.clear()
        _cache[cache_key] = (time.time(), result)
    return result


class Handler(SimpleHTTPRequestHandler):
    allowed: tuple[str, ...] = ()
    shell_origin = ""
    stub_origin = ""
    stub = False

    def log_message(self, fmt, *args):  # keep the console quiet except errors
        if args and str(args[1]).startswith(("4", "5")):
            super().log_message(fmt, *args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not self.stub:
            self.send_header("Content-Security-Policy", SHELL_CSP)
        super().end_headers()

    def host_ok(self) -> bool:
        """Only loopback Host headers: blocks DNS-rebinding pages from reading this server."""
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def allowed_file(self, path: str) -> Path | None:
        """The file a URL path maps to, if it sits inside an allowed directory.
        Checked after percent-decoding and normalising, as the base class serves it."""
        target = Path(self.translate_path(path)).resolve()
        for d in self.allowed:
            base = (ROOT / d).resolve()
            if target == base or base in target.parents:
                return target
        return None

    def send_json(self, status: int, body: dict) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        return self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)

    def do_GET(self):
        if not self.host_ok():
            return self.send_error(HTTPStatus.BAD_REQUEST, "unexpected Host")
        url = urlsplit(self.path)
        path = url.path
        if not self.stub and path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return
        if not self.stub and path == "/api/decisions":
            qs = parse_qs(url.query)
            spec = (qs.get("spec") or [""])[0]
            stage = (qs.get("stage") or ["prototype"])[0]
            if not SPEC_RE.match(spec):
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bad spec id"})
            if stage not in DECISION_STAGES:
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bad stage"})
            if spec not in known_specs():
                return self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "unknown feature"})
            return self.send_json(HTTPStatus.OK, query_decisions(spec, stage=stage))
        if not self.stub and path == "/api/info":
            return self.send_json(HTTPStatus.OK, {"ok": True, "stub_origin": self.stub_origin})
        if not self.stub and path == "/api/attribution":
            spec = (parse_qs(url.query).get("spec") or [""])[0]
            if spec and not SPEC_RE.match(spec):
                return self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "bad spec id"})
            return self.send_json(HTTPStatus.OK, load_attribution(spec or None))
        if not self.stub and path in ("/", "/index.html"):
            self.path = "/shell/index.html" + (f"?{url.query}" if url.query else "")
            path = "/shell/index.html"
        if self.stub and path == "/":
            path = self.path = "/stub/admin.html"
        if not self.stub and path == "/data/surfaces.json":
            surfaces = load_surfaces()
            if surfaces is not None:
                return self.send_json(HTTPStatus.OK, surfaces)
            path = "/" + surfaces_path().relative_to(ROOT).as_posix()
            self.path = path
        if not self.stub and path == "/data/specs.json":
            if (parse_qs(url.query).get("stub") or [""])[0] != "1":
                path = "/" + specs_path().relative_to(ROOT).as_posix()
                self.path = path
        if not self.stub and path.startswith("/data/anchors/") and path.endswith(".json"):
            sid = Path(path).stem
            if (parse_qs(url.query).get("stub") or [""])[0] != "1" and re.match(r"^[a-z0-9_-]+$", sid) and path == f"/data/anchors/{sid}.json":
                resolved_anchor = anchors_path(sid)
                if resolved_anchor.is_file():
                    path = "/" + resolved_anchor.relative_to(ROOT).as_posix()
                    self.path = path
        file = self.allowed_file(path)
        if file is None:
            return self.send_error(HTTPStatus.NOT_FOUND)
        if self.stub and file.suffix == ".html":
            return self.send_stub(file)
        return super().do_GET()

    def send_stub(self, file: Path) -> None:
        if not file.is_file():
            return self.send_error(HTTPStatus.NOT_FOUND)
        body = file.read_text(encoding="utf-8").replace("__REVIEW_DESK_SHELL__", self.shell_origin).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def make_server(host: str, port: int, *, stub: bool, shell_origin: str,
                stub_origin: str = "") -> ThreadingHTTPServer:
    attrs = {"allowed": ("stub",) if stub else SHELL_DIRS, "shell_origin": shell_origin,
             "stub_origin": stub_origin, "stub": stub}
    handler = type("StubHandler" if stub else "ShellHandler", (Handler,), attrs)
    return ThreadingHTTPServer((host, port), partial(handler, directory=str(ROOT)))


def main(argv: list[str] | None = None) -> int:
    default_port = int(os.environ.get("REVIEW_DESK_PORT") or os.environ.get("PORT") or "4310")
    default_stub = int(os.environ.get("REVIEW_DESK_STUB_PORT") or "4311")
    ap = argparse.ArgumentParser(description="Serve the review shell and the self-test stub pages.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=default_port)
    ap.add_argument("--stub-port", type=int, default=default_stub, help="0 disables the stub origin")
    ap.add_argument("--project", default="", help="loome project slug (overrides REVIEW_DESK_PROJECT)")
    ap.add_argument("--data-dir", default="", help="workspace directory with project data/ and local/ overrides")
    args = ap.parse_args(argv)
    if args.project:
        os.environ["REVIEW_DESK_PROJECT"] = args.project
    if args.data_dir:
        os.environ["REVIEW_DESK_DATA_DIR"] = args.data_dir
    if args.host not in ("127.0.0.1", "localhost"):
        print("serve: refusing to bind a non-loopback address", file=sys.stderr)
        return 2
    shell_origin = f"http://{args.host}:{args.port}"
    stub_origin = f"http://{args.host}:{args.stub_port}" if args.stub_port else ""
    shell = make_server(args.host, args.port, stub=False, shell_origin=shell_origin, stub_origin=stub_origin)
    servers = [shell]
    if args.stub_port:
        servers.append(make_server(args.host, args.stub_port, stub=True, shell_origin=shell_origin))
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    same_site_hint = f" (same-site with localhost dev servers: http://localhost:{args.port}/)" if args.host == "127.0.0.1" else ""
    print(f"review shell: {shell_origin}/{same_site_hint}" +
          (f"   stub self-test: {shell_origin}/?surfaces=stub" if args.stub_port else ""), flush=True)
    try:
        shell.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
