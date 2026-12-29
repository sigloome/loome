"""DingTalk outbound handoff sender adapter using the `dws` CLI.

Always passes body text through `DingTalkChannel.prepare_outbound` (mandatory
sanitize step) and never records success when `dws` times out, exits non-zero,
or reports a JSON error payload.

Python standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
import sys
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
LOOME_ROOT = HERE.parents[2]
WORKFLOW_DIR = LOOME_ROOT / "core" / "delivery-workflow"
if str(LOOME_ROOT) not in sys.path:
    sys.path.insert(0, str(LOOME_ROOT))
if str(WORKFLOW_DIR) not in sys.path:
    sys.path.append(str(WORKFLOW_DIR))

import signals as signals_mod  # noqa: E402
from adapters.dingtalk.channel.outbound import DingTalkChannel  # noqa: E402
from core.handoff.drafts import HandoffError  # noqa: E402

DEFAULT_TIMEOUT = 120
MAX_BODY_LEN = 4000


def _redact_preserve_layout(text: str) -> str:
    """Redact secrets/tokens/PII/home paths without 200-char clamp or collapsing newlines/indentation."""
    s = str(text)
    homes = {str(Path.home()), str(Path.home().resolve())}
    for home in sorted((h for h in homes if h and h != "/"), key=len, reverse=True):
        s = signals_mod.re.sub(signals_mod.re.escape(home) + r"(?=[/'\"\s]|$)", "~", s)
    s = signals_mod._PEM_RE.sub("<private-key>", s)
    s = signals_mod.redact_credentials(s)
    s = signals_mod._HOME_UNIX_RE.sub("~", s)
    s = signals_mod._KNOWN_TOKEN_RE.sub("<token>", s)
    s = signals_mod._EMAIL_RE.sub("<email>", s)
    s = signals_mod.redact_phones_and_ids(s, preserve_git_sha=True)
    return s[:MAX_BODY_LEN]


def _sanitize_body(text: str) -> tuple[str, list[str]]:
    hit = signals_mod.find_sensitive_data(text)
    findings = [hit] if hit else []
    cleaned = _redact_preserve_layout(text)
    return cleaned, findings


def _format_mentions(body: str, mentions: list[Any] | None) -> str:
    if not mentions:
        return body
    tags: list[str] = []
    for m in mentions:
        if isinstance(m, dict):
            name = m.get("display_name") or m.get("actor_slug") or m.get("username")
        elif isinstance(m, str):
            name = m.strip()
        else:
            name = None
        if not name:
            continue
        tag = name if name.startswith("@") else f"@{name}"
        if tag not in body and tag not in tags:
            tags.append(tag)
    if not tags:
        return body
    return f"{' '.join(tags)}\n{body}"


RESOLVE_ATTEMPTS = 3
RETRY_DELAY_S = 1.0
DWS_VALIDATION_EXIT = 3


def _is_validation_error(text: str) -> bool:
    """dws's structured error envelope: `{"error": {"category": "validation", ...}}`."""
    try:
        obj = json.loads(text)
    except ValueError:
        return False
    err = obj.get("error") if isinstance(obj, dict) else None
    return isinstance(err, dict) and err.get("category") == "validation"


def build_command(
    draft: dict[str, Any],
    content: str,
    *,
    dry_run: bool = False,
    dws_bin: str = "dws",
    send_mode: str = "cli",
    robot_code: str | None = None,
) -> list[str]:
    target_kind = draft.get("target_kind")
    target = str(draft.get("target") or "").strip()
    if not target:
        raise HandoffError("DingTalk handoff draft is missing target", "usage")
    if target.startswith("-"):
        raise HandoffError(f"refusing flag-like DingTalk target {target!r}", "usage")
    if robot_code is not None and str(robot_code).startswith("-"):
        raise HandoffError(f"refusing flag-like robot_code {robot_code!r}", "usage")

    mode_flag = "--dry-run" if dry_run else "--yes"
    if send_mode == "bot" and not robot_code:
        raise HandoffError("bot send needs a robot code; refusing to fall back to the user's own account", "usage")
    if send_mode == "bot":
        # Bot identity through the unified send command. dws sends the bot's text as Markdown, so
        # every line break becomes a paragraph break to keep lines apart, and Markdown markers in
        # the content are rendered. Bot sends take no idempotency key.
        text = content.replace("\n", "\n\n")
        title = " ".join(str(draft.get("title") or "").split())[:60]
        dest = {"group": f"--group={target}", "dm": f"--users={target}"}.get(target_kind)
        if dest is None:
            raise HandoffError(f"unsupported DingTalk target_kind {target_kind!r}", "usage")
        return [dws_bin, "chat", "+messages-send", "--as=bot", f"--robot-code={robot_code}", dest,
                *([f"--title={title}"] if title else []), f"--text={text}", mode_flag]

    # User-identity send through `dws chat +messages-send` (dws >= the unified send command);
    # the target is an id (open conversation id or userId), never a display name.
    # A stable idempotency key makes a retried user-identity send safe to repeat.
    key = str(draft.get("idempotency_key") or "").strip() or hashlib.sha256(
        f"{target_kind}\0{target}\0{content}".encode("utf-8")).hexdigest()[:40]
    if target_kind == "group":
        return [dws_bin, "chat", "+messages-send", "--as=user", f"--group={target}",
                f"--text={content}", f"--idempotency-key={key}", mode_flag]
    if target_kind == "dm":
        return [dws_bin, "chat", "+messages-send", "--as=user", f"--user={target}",
                f"--text={content}", f"--idempotency-key={key}", mode_flag]
    raise HandoffError(f"unsupported DingTalk target_kind {target_kind!r}", "usage")


# Structural spec fields (enumerations and event names validated by dws) are not user text: not redacted.
_CARD_STRUCTURAL_KEYS = frozenset({"v", "level", "event", "style"})
NOTIFY_TIMEOUT = 120


def _redact_spec(value: Any, key: str = "") -> Any:
    """Copy of a card spec with G1 redaction applied to every user-visible string field."""
    if isinstance(value, dict):
        return {k: _redact_spec(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_spec(v, key) for v in value]
    if isinstance(value, str) and key not in _CARD_STRUCTURAL_KEYS:
        return _redact_preserve_layout(value)
    return value


def send_card(
    spec: dict[str, Any],
    target: str,
    robot_code: str,
    app_id: str | None = None,
    *,
    dry_run: bool = False,
    run_cmd: Callable[..., Any] = subprocess.run,
    dws_bin: str | None = None,
    timeout: int = NOTIFY_TIMEOUT,
) -> dict[str, Any]:
    """Send an owner card spec (see `adapters/dingtalk/handoff/card.py`) to one user as the bot.

    Runs `dws dev connect notify`, which validates the spec, delivers it as a card and falls back to
    its text form itself; the spec goes in on stdin. Every string field is G1-redacted first. Returns
    `{"ok", "delivered": "card"|"text", "external_ref", "fallback", "command", "stdout"}` and raises
    `HandoffError` when dws fails, rejects the spec (exit 3) or reports no success.
    """
    for what, val in (("target", target), ("robot_code", robot_code), ("unified app id", app_id)):
        if val is not None and (not str(val).strip() or str(val).startswith("-")):
            raise HandoffError(f"refusing empty or flag-like {what} {val!r}", "usage")
    if "," in str(target):
        raise HandoffError(f"a card goes to one user, not {target!r}", "usage")
    if not target or not robot_code:
        raise HandoffError("a card send needs a target and a robot code", "usage")
    bin_name = dws_bin or os.environ.get("DWS_BIN") or resolve_dws()
    cmd = [bin_name, "dev", "connect", "notify", f"--robot-code={robot_code}", f"--users={target}",
           *([f"--unified-app-id={app_id}"] if app_id else []), "--spec=-", "--format=json",
           *(["--dry-run"] if dry_run else [])]
    payload = json.dumps(_redact_spec(spec), ensure_ascii=False)
    try:
        proc = run_cmd(cmd, input=payload, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise HandoffError(f"DingTalk dws notify timed out after {timeout}s", "send_timeout") from exc
    except OSError as exc:
        raise HandoffError(f"cannot run {bin_name}: {exc}", "send_failed") from exc
    stdout = (getattr(proc, "stdout", None) or "").strip()
    stderr = (getattr(proc, "stderr", None) or "").strip()
    rc = getattr(proc, "returncode", 1)
    if rc != 0:
        reason = "the card spec was rejected" if rc == DWS_VALIDATION_EXIT else "failed"
        raise HandoffError(f"DingTalk dws notify {reason} (exit {rc}): {stderr or stdout or 'no output'}",
                           "spec_rejected" if rc == DWS_VALIDATION_EXIT else "send_failed")
    try:
        parsed = json.loads(stdout) if stdout else {}
    except ValueError:
        parsed = {}
    # notify prints the dws result envelope {"ok", "outcome", "data": {"success", "delivered", ...}}.
    if not isinstance(parsed, dict) or parsed.get("ok") is not True or not isinstance(parsed.get("data"), dict):
        raise HandoffError(f"DingTalk dws notify did not report success: {stdout or 'no output'}", "send_failed")
    parsed = parsed["data"]
    if parsed.get("success") is not True:
        raise HandoffError(f"DingTalk dws notify did not report success: {stdout or 'no output'}", "send_failed")
    ids = parsed.get("outTrackIds")
    return {
        "ok": True,
        "dry_run": dry_run,
        "delivered": parsed.get("delivered"),
        "external_ref": ids[0] if isinstance(ids, list) and ids else None,
        "fallback": parsed.get("fallback"),
        "command": cmd,
        "stdout": stdout,
    }


def resolve_dws(name: str = "dws") -> str:
    """`dws` on PATH, else the installer's default `~/.local/bin/dws`.

    Scheduled and launchd runs often have a minimal PATH without `~/.local/bin`; when neither is
    found the bare name is returned so the error still names it.
    """
    found = shutil.which(name)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / name
    return str(fallback) if os.access(fallback, os.X_OK) else name


def send(
    draft: dict[str, Any],
    *,
    dry_run: bool = False,
    run_cmd: Callable[..., Any] = subprocess.run,
    dws_bin: str | None = None,
    send_mode: str | None = None,
    robot_code: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    sleep: Callable[[float], Any] = time.sleep,
    state_root: str | Path | None = None,
    relay_id: str | None = None,
) -> dict[str, Any]:
    """Send (or dry-run) a confirmed handoff draft to DingTalk via `dws`."""
    raw_body = str(draft.get("body") or "").strip()
    if not raw_body:
        raise HandoffError("DingTalk handoff draft has empty body", "usage")

    formatted = _format_mentions(raw_body, draft.get("mention"))
    channel = DingTalkChannel(sanitize_fn=_sanitize_body)
    prepared = channel.prepare_outbound(formatted, context={"skip_polish": True})
    content = prepared.text
    redacted_kinds = list(prepared.redacted_kinds)

    bin_name = dws_bin or os.environ.get("DWS_BIN") or resolve_dws()
    eff_mode = send_mode or os.environ.get("DWS_SEND_MODE") or "cli"
    eff_robot = robot_code or os.environ.get("DWS_ROBOT_CODE") or None
    cmd = build_command(
        draft, content, dry_run=dry_run, dws_bin=bin_name, send_mode=eff_mode, robot_code=eff_robot,
    )

    # dws resolves a userId through a contact search that intermittently misses; it then
    # exits with a validation error before anything is sent, so the DM send is retried.
    attempts = RESOLVE_ATTEMPTS if draft.get("target_kind") == "dm" and "--as=user" in cmd else 1
    for attempt in range(attempts):
        try:
            proc = run_cmd(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise HandoffError(f"DingTalk dws send timed out after {timeout}s", "send_timeout") from exc
        except OSError as exc:
            raise HandoffError(f"cannot run {bin_name}: {exc}", "send_failed") from exc

        stdout = (getattr(proc, "stdout", None) or "").strip()
        stderr = (getattr(proc, "stderr", None) or "").strip()
        rc = getattr(proc, "returncode", 1)
        if not (rc == DWS_VALIDATION_EXIT and _is_validation_error(stderr or stdout)) or attempt + 1 >= attempts:
            break
        sleep(RETRY_DELAY_S)
    if rc != 0:
        detail = stderr or stdout or f"exit status {rc}"
        raise HandoffError(f"DingTalk dws failed (exit {rc}): {detail}", "send_failed")

    parsed: dict[str, Any] | None = None
    if stdout:
        try:
            obj = json.loads(stdout)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError:
            parsed = None

    if parsed is not None:
        if (parsed.get("ok") is False or parsed.get("success") is False
                or parsed.get("errcode") not in (None, 0) or parsed.get("failedCount") not in (None, 0)):
            msg = parsed.get("errmsg") or parsed.get("error") or stdout
            raise HandoffError(f"DingTalk dws rejected message: {msg}", "send_failed")

    external_ref = None
    if parsed is not None:
        external_ref = (
            parsed.get("processQueryKey")
            or parsed.get("messageId")
            or parsed.get("message_id")
            or parsed.get("id")
        )

    # Follow-up verification image attachments: bot mode ONLY (never send images as user per D-0c8cdf87).
    media_sent: list[str] = []
    media_failed: list[str] = []
    raw_media = draft.get("media")
    if isinstance(raw_media, list) and raw_media and eff_mode == "bot" and eff_robot:
        import media as media_mod  # noqa: PLC0415

        target_kind = draft.get("target_kind")
        target = str(draft.get("target") or "").strip()
        dest = {"group": f"--group={target}", "dm": f"--users={target}"}.get(target_kind)
        mode_flag = "--dry-run" if dry_run else "--yes"
        eff_relay_id = relay_id or draft.get("relay_id")
        if dest is not None:
            for desc in raw_media[:media_mod.MAX_CALLBACK_MEDIA_COUNT]:
                if not isinstance(desc, dict):
                    continue
                name = str(desc.get("name") or "image")
                path = media_mod.resolve_media_file(state_root, desc, relay_id=eff_relay_id)
                if path is None:
                    media_failed.append(name)
                    continue
                file_cmd = [
                    bin_name, "chat", "+messages-send", "--as=bot",
                    f"--robot-code={eff_robot}", dest,
                    "--msg-type=file", f"--file=./{path.name}", mode_flag,
                ]
                try:
                    fproc = run_cmd(file_cmd, capture_output=True, text=True, timeout=timeout, cwd=str(path.parent))
                    frc = getattr(fproc, "returncode", 1)
                    fout = (getattr(fproc, "stdout", None) or "").strip()
                    fparsed = None
                    if fout:
                        try:
                            obj = json.loads(fout)
                            if isinstance(obj, dict):
                                fparsed = obj
                        except ValueError:
                            fparsed = None
                    if frc != 0 or (
                        fparsed is not None and (
                            fparsed.get("ok") is False
                            or fparsed.get("success") is False
                            or fparsed.get("errcode") not in (None, 0)
                            or fparsed.get("failedCount") not in (None, 0)
                        )
                    ):
                        media_failed.append(name)
                    else:
                        media_sent.append(name)
                except (subprocess.TimeoutExpired, OSError):
                    media_failed.append(name)

    res: dict[str, Any] = {
        "ok": True,
        "dry_run": dry_run,
        "command": cmd,
        "content": content,
        "redacted_kinds": redacted_kinds,
        "external_ref": external_ref,
        "stdout": stdout,
    }
    if media_sent or media_failed:
        res["media_sent"] = media_sent
        res["media_failed"] = media_failed
    return res
