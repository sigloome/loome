"""GitLab handoff sender supporting injected MCP/custom clients and live GitLab REST API v4.

Resolves live REST credentials from environment variables (`GITLAB_TOKEN`,
`GITLAB_TOKEN`, `GITLAB_PERSONAL_ACCESS_TOKEN`) or loome's configured secret resolver
(`install/loome_install/secrets.py`), together with host URL (`GITLAB_API_URL`,
`GITLAB_URL`, `GITLAB_API_URL`, `GITLAB_URL`, or the issue URL's origin in
`target_meta.url`). When no client and no live credentials are available, delegates to
`handler.deliver(..., client=None)` which raises `HandoffError(..., "client_missing")`
so `mode: "auto"` callbacks defer cleanly to a pending draft.

Python standard library only.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))

from core.handoff.drafts import HandoffError  # noqa: E402

DEFAULT_TIMEOUT = 30
TOKEN_ENV_KEYS = ("GITLAB_TOKEN", "GITLAB_TOKEN", "GITLAB_PERSONAL_ACCESS_TOKEN")
URL_ENV_KEYS = ("GITLAB_API_URL", "GITLAB_URL", "GITLAB_API_URL", "GITLAB_URL")


def _load_handler():
    handler_path = HERE.parent / "callback" / "handler.py"
    spec = importlib.util.spec_from_file_location("loome_gitlab_callback_handler", handler_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {handler_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_secrets_lookup() -> Callable[[str], str | None] | None:
    """Reuse loome's existing secret resolver chain (`~/.loome/secrets.env` + env) without duplicating parsing."""
    install_dir = LOOME_ROOT / "install"
    if not install_dir.is_dir():
        return None
    if str(install_dir) not in sys.path:
        sys.path.insert(0, str(install_dir))
    try:
        from loome_install import secrets as secrets_mod  # noqa: PLC0415

        return secrets_mod.resolver_chain(Path.home() / ".loome", commands=False)
    except Exception:  # noqa: BLE001 - missing or unreadable secret store degrades cleanly to no_live_client
        return None


def _normalize_api_base(raw_url: str) -> str | None:
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    cleaned = raw_url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if cleaned.endswith("/api/v4"):
        return cleaned
    return f"{cleaned}/api/v4"


def _origin_from_issue_url(draft: dict[str, Any] | None) -> str | None:
    if not isinstance(draft, dict):
        return None
    meta = draft.get("metadata") if isinstance(draft.get("metadata"), dict) else {}
    tm = meta.get("target_meta") if isinstance(meta.get("target_meta"), dict) else {}
    raw_url = tm.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    parsed = urllib.parse.urlparse(raw_url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def resolve_rest_config(
    draft: dict[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
) -> tuple[str, str] | None:
    """Resolve `(api_base_url, token)` from env/loome secrets + host URL, or return None if unconfigured."""
    environ: Mapping[str, str] = os.environ if env is None else env
    lookup = secrets_lookup
    if lookup is None and env is None:
        lookup = _default_secrets_lookup()

    def _get(key: str) -> str | None:
        val = environ.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if lookup is not None:
            try:
                sec = lookup(key)
            except Exception:  # noqa: BLE001 - degrade cleanly when secret store cannot be read
                sec = None
            if isinstance(sec, str) and sec.strip():
                return sec.strip()
        return None

    token = next((v for k in TOKEN_ENV_KEYS if (v := _get(k))), None)
    if not token:
        return None

    raw_url = next((v for k in URL_ENV_KEYS if (v := _get(k))), None) or _origin_from_issue_url(draft)
    api_base = _normalize_api_base(raw_url) if raw_url else None
    if not api_base:
        return None
    return api_base, token


class GitLabRestClient:
    """Minimal stdlib GitLab REST API v4 client matching `handler.deliver` tool names."""

    def __init__(
        self,
        api_base: str,
        token: str,
        *,
        timeout: int = DEFAULT_TIMEOUT,
        urlopen_fn: Callable[..., Any] | None = None,
    ) -> None:
        norm = _normalize_api_base(api_base)
        if not norm:
            raise HandoffError(f"invalid GitLab API URL {api_base!r}", "usage")
        if not isinstance(token, str) or not token.strip():
            raise HandoffError("GitLab REST client requires a non-empty token", "client_missing")
        self.api_base = norm
        self._token = token.strip()
        self.timeout = timeout
        self._urlopen = urlopen_fn or urllib.request.urlopen

    def _request(self, method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "PRIVATE-TOKEN": self._token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace").strip()[:300]
            except Exception:  # noqa: BLE001
                detail = str(exc.reason)
            raise HandoffError(
                f"GitLab REST {method} {path} failed (HTTP {exc.code}): {detail}",
                "send_failed",
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise HandoffError(
                f"GitLab REST {method} {path} connection failed: {exc}",
                "send_failed",
            ) from None
        text = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
        if not text:
            return {"ok": True}
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"ok": True, "raw": text[:300]}
        return parsed if isinstance(parsed, dict) else {"ok": True, "data": parsed}

    def create_issue_note(self, *, project_id: str, issue_iid: str, body: str) -> dict[str, Any]:
        proj = urllib.parse.quote(str(project_id), safe="")
        iid = urllib.parse.quote(str(issue_iid), safe="")
        return self._request("POST", f"/projects/{proj}/issues/{iid}/notes", {"body": body})

    def update_issue(self, *, project_id: str, issue_iid: str, **fields: Any) -> dict[str, Any]:
        proj = urllib.parse.quote(str(project_id), safe="")
        iid = urllib.parse.quote(str(issue_iid), safe="")
        payload: dict[str, Any] = {}
        for k, v in fields.items():
            if k == "labels" and isinstance(v, list):
                payload[k] = ",".join(str(x) for x in v)
            else:
                payload[k] = v
        return self._request("PUT", f"/projects/{proj}/issues/{iid}", payload)


def build_rest_client(
    draft: dict[str, Any] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> GitLabRestClient | None:
    cfg = resolve_rest_config(draft, env=env, secrets_lookup=secrets_lookup)
    if cfg is None:
        return None
    api_base, token = cfg
    return GitLabRestClient(api_base, token, timeout=timeout, urlopen_fn=urlopen_fn)


def send(
    draft: dict[str, Any],
    *,
    dry_run: bool = False,
    client: Any = None,
    apply_updates: bool | None = None,
    env: Mapping[str, str] | None = None,
    secrets_lookup: Callable[[str], str | None] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Deliver (or dry-run) a GitLab issue callback draft via injected client or live REST API."""
    eff_client = client
    if not dry_run and eff_client is None:
        eff_client = build_rest_client(
            draft,
            env=env,
            secrets_lookup=secrets_lookup,
            urlopen_fn=urlopen_fn,
            timeout=timeout,
        )
    return _load_handler().deliver(draft, client=eff_client, dry_run=dry_run, apply_updates=apply_updates)
