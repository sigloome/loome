"""Workbench renderer: the `delivery.py status` snapshot as one Markdown page with Mermaid views.

Contract (core/delivery-workflow/landscape.py): `render(snapshot) -> str`. Standard library only. The page
is read-only: every row says what is waiting and the exact command or link to open it; nothing here acts.
Large landscapes stay readable: lists are capped (with a "+N more" line) and done work is only counted.
"""

from __future__ import annotations

import datetime as dt
import math
import re
import shlex
import sys
from pathlib import Path
from urllib.parse import quote

_STORE_DIR = Path(__file__).resolve().parents[3] / "core" / "store"
if str(_STORE_DIR) not in sys.path:
    sys.path.append(str(_STORE_DIR))
import model as store_model  # noqa: E402

TABLE_CAP = 12      # rows per group in "Waiting on me"
GRAPH_WI_CAP = 20
GRAPH_RUN_CAP = 30
KANBAN_CAP = 8      # cards per column
GANTT_CAP = 40      # bars
GANTT_WINDOW_H = 72
ACTIVE_RUN = ("queued", "running", "waiting")
NEEDS_PERSON = ("manual", "failed")
# Mermaid gantt statements: a task name starting with one would be read as that statement.
GANTT_WORDS = {"section", "title", "click", "dateformat", "axisformat", "tickinterval", "excludes", "includes",
               "todaymarker", "weekday", "weekend", "topaxis", "accTitle".lower(), "accDescr".lower(), "gantt",
               "vert", "end"}
URGENCY_ORDER = {"blocking": 0, "normal": 1}
DELIVERY = "delivery.py"


# -- escaping ------------------------------------------------------------------------------


def _flat(text, limit: int) -> str:
    s = re.sub(r"\s+", " ", "" if text is None else str(text)).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def mm(text, limit: int = 48) -> str:
    """A label inside double quotes: every character that Mermaid reads as syntax becomes an entity."""
    s = _flat(text, limit).replace("#", "#35;")
    for ch, ent in (("&", "#amp;"), ('"', "#quot;"), ("<", "#lt;"), (">", "#gt;"), ("`", "#96;")):
        s = s.replace(ch, ent)
    return s


def plain(text, limit: int = 40) -> str:
    """Text for places with no quoting (gantt names, kanban cards, sections): drop the syntax characters."""
    return re.sub(r"[:;#,\[\](){}@\"'`<>|\\]", " ", _flat(text, limit)).strip() or "-"


def cell(text, limit: int = 90) -> str:
    """A Markdown table cell."""
    s = _flat(text, limit).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = re.sub(r"(?i)\b(https?|ftp):", r"\1&#58;", s)  # no autolinks
    for ch in "[]()!|`":  # no links, images or code spans from user text
        s = s.replace(ch, "\\" + ch)
    return s


def code(text) -> str:
    """An inline code span inside a table cell: the text byte for byte, no cap."""
    s = str(text).replace("\n", " ")
    fence = "`" * (max((len(m) for m in re.findall(r"`+", s)), default=0) + 1)
    pad = " " if s.startswith("`") or s.endswith("`") else ""
    return f"{fence}{pad}{s.replace('|', chr(92) + '|')}{pad}{fence}"


def short(run_id) -> str:
    return str(run_id or "-").rsplit("-", 1)[-1]


# -- time ----------------------------------------------------------------------------------


def _t(value) -> dt.datetime | None:
    if not value:
        return None
    try:
        d = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def _stamp(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")


# -- snapshot helpers ----------------------------------------------------------------------


def _all_runs(snap: dict) -> list[dict]:
    return [r for rows in (snap.get("runs") or {}).values() for r in rows]


def _open_cell(links: list[dict]) -> str:
    parts = []
    for link in links or []:
        if link.get("command"):
            parts.append(code(link["command"]))
        elif re.match(r"https?://", str(link.get("url") or "")):
            url = quote(str(link["url"]), safe=":/?&=#%@+,;~*'!$")
            label = _flat(link.get("label") or "open", 30)
            parts.append(f"[{re.sub(r'[][]', ' ', label)}]({url.replace('(', '%28').replace(')', '%29')})")
    return "<br>".join(parts)


def _more(total: int, shown: int, noun: str, columns: int = 4) -> list[str]:
    return [f"| | _+{total - shown} more {noun} not shown_ |" + " |" * (columns - 2)] if total > shown else []


# -- (a) waiting on me ---------------------------------------------------------------------


def _work_item_command(ref: str) -> str:
    return code(f"{DELIVERY} stops report --work-item {shlex.quote(ref)}")


_VALID_ADM_STATES = ("ok", "busy", "throttled", "paused")


def _top_processes_text(adm: dict, limit: int = 3) -> str:
    raw = adm.get("top_processes")
    if not isinstance(raw, list):
        readings = adm.get("readings")
        raw = readings.get("top_processes") if isinstance(readings, dict) else None
    if not isinstance(raw, list):
        return ""
    parts: list[str] = []
    for p in raw:
        if len(parts) >= limit:
            break
        if not isinstance(p, dict) or not isinstance(p.get("name"), str):
            continue
        name = p["name"].strip()
        if not name:
            continue
        cpu = p.get("cpu_pct")
        if isinstance(cpu, (int, float)) and not isinstance(cpu, bool) and math.isfinite(cpu):
            parts.append(f"{name} ({round(cpu)}%)")
        else:
            parts.append(name)
    return ", ".join(parts)


def _admission_state(snap: dict) -> tuple[str, list[str], str]:
    adm = snap.get("admission") or {}
    if not isinstance(adm, dict):
        adm = {}
    explicit = adm.get("state")
    if isinstance(explicit, str) and explicit in _VALID_ADM_STATES:
        state = explicit
    elif not adm.get("admit") or adm.get("level") == "paused":
        state = "paused"
    elif adm.get("level") == "throttled" or (isinstance(adm.get("throttle_reasons"), list) and adm.get("throttle_reasons")):
        state = "throttled"
    else:
        budget = adm.get("budget") if isinstance(adm.get("budget"), dict) else snap.get("budget")
        has_maint = bool(snap.get("active_maintenance")) or bool(snap.get("active_self_applies"))
        bg = (snap.get("slots") or {}).get("background") or {}
        bg_used, bg_limit = bg.get("used"), bg.get("limit")
        bg_full = (
            isinstance(bg_used, (int, float)) and not isinstance(bg_used, bool)
            and isinstance(bg_limit, (int, float)) and not isinstance(bg_limit, bool)
            and bg_used >= bg_limit
        )
        if (isinstance(budget, dict) and budget.get("busy") is True) or (has_maint and bg_full):
            state = "busy"
        else:
            state = "ok"
    if state == "paused":
        reasons = list(adm.get("reasons") or [])
    elif state == "throttled":
        reasons = list(adm.get("throttle_reasons") or [])
    else:
        reasons = []
    top_str = _top_processes_text(adm) if state in ("paused", "throttled") else ""
    return state, reasons, top_str


def _waiting_rows(snap: dict) -> list[str]:
    runs = {r["run_id"]: r for r in _all_runs(snap)}
    rows: list[str] = []

    def group(items: list, build) -> None:
        for item in items[:TABLE_CAP]:
            rows.append(build(item))
        rows.extend(_more(len(items), TABLE_CAP, "items"))

    adm = snap.get("admission") or {}
    if snap.get("enabled") and adm:
        adm_state, adm_reasons, adm_top = _admission_state(snap)
        if adm_state == "paused":
            why = "; ".join(adm_reasons) or "paused"
            if adm_top:
                why = f"{why} · top: {adm_top}"
            rows.append(f"| Autopilot paused | {cell(why)} | now | {code(DELIVERY + ' autopilot status')} |")

    def hitl_row(h: dict) -> str:
        origin = h.get("origin") or {}
        bits = [h.get("hitl_type"), h.get("urgency")]
        if h.get("deadline"):
            bits.append("by " + str(h["deadline"]))
        if h.get("recommended"):
            bits.append("recommended: " + str(h["recommended"]))
        links = _open_cell(((runs.get(origin.get("run_id")) or {}).get("open") or [])[:1])
        cmd = code(f"{DELIVERY} hitl show {h['id']}")
        return (f"| Decision {code(h['id'])} | {cell(h.get('title'))} | {cell(' · '.join(str(b) for b in bits if b))} "
                f"| {cmd}{('<br>' + links) if links else ''} |")

    open_hitl = sorted(snap.get("hitl") or [],
                       key=lambda h: (URGENCY_ORDER.get(h.get("urgency"), 9), h.get("created_at") or ""))
    group(open_hitl, hitl_row)
    represented = {(h.get("origin") or {}).get("ref") for h in open_hitl}
    waiting = [r for r in snap.get("session_work_items") or [] if r.get("gate") and r["gate"] != "user_pause"
               and not r.get("paused") and r["ref"] not in represented]
    group(waiting, lambda r: f"| Work item {cell(r['ref'])} | {cell(r['title'])} | {cell(r['gate'])} "
                             f"| {_work_item_command(r['ref'])} |")

    def run_row(label: str):
        def build(r: dict) -> str:
            why = r.get("error_code") or r.get("wait_reason") or r.get("status")
            what = f"{r.get('branch') or '-'} ({r.get('work_item_ref') or 'no work item'})"
            return (f"| {label} {code(short(r['run_id']))} | {cell(what)} | {cell(why)} · {cell(r.get('host') or '-')} "
                    f"| {_open_cell(r.get('open'))} |")
        return build

    for status in NEEDS_PERSON:
        group(sorted((snap.get("runs") or {}).get(status, []), key=lambda r: r.get("updated_at") or "", reverse=True),
              run_row(f"Run {status}"))
    group(sorted((snap.get("runs") or {}).get("ready", []), key=lambda r: r.get("updated_at") or "", reverse=True),
          run_row("Branch ready"))

    expired = [x for x in snap.get("leases") or [] if x.get("expired")]
    def lease_row(x: dict) -> str:
        args = ["lease", "release", x["resource"]]
        if snap.get("lease_dir"):
            args += ["--lease-dir", snap["lease_dir"]]
        args += ["--holder", str(x.get("holder")), "--force"]
        release = f"{DELIVERY} " + " ".join(shlex.quote(a) for a in args)
        return (f"| Expired lease | {cell(x['resource'])} held by {cell(x.get('holder'))} "
                f"| expired {cell(x.get('expires_at'))} | {code(release)} |")

    group(expired, lease_row)

    quota = snap.get("quota") or {}
    stale = [n for n, p in (quota.get("pools") or {}).items() if p.get("enabled") and p.get("stale")]
    if quota and (quota.get("stale") or stale):
        rows.append(f"| Quota stale | snapshot {cell(quota.get('snapshot_at') or 'never')}"
                    f"{' · pools ' + cell(', '.join(stale)) if stale else ''} | | {code(DELIVERY + ' quota refresh')} |")
    return rows


# -- (b) hierarchy -------------------------------------------------------------------------

_CLASSES = ("classDef iter fill:#e8eefc,stroke:#4a63b8;\n"
            "    classDef run_running fill:#dff5e1,stroke:#2f8f46;\n"
            "    classDef run_ready fill:#e3f1fb,stroke:#2d78b4;\n"
            "    classDef run_waiting fill:#fff5d6,stroke:#b8901a;\n"
            "    classDef run_bad fill:#fde2e2,stroke:#c0392b;\n"
            "    classDef hitl fill:#fdebd0,stroke:#d9822b;")


def _run_class(status: str) -> str:
    return {"running": "run_running", "ready": "run_ready", "manual": "run_bad", "failed": "run_bad"}.get(
        status, "run_waiting")


def _hierarchy(snap: dict) -> list[str]:
    wi_open = (snap.get("work_items") or {}).get("open") or []
    by_id = {w["id"]: w for w in wi_open if w.get("id")}
    live_runs = [r for r in _all_runs(snap) if r["status"] not in ("done",)]
    by_wi: dict[str, list[dict]] = {}
    for r in live_runs:
        by_wi.setdefault(r.get("work_item_ref") or "", []).append(r)
    hitl_by_run: dict[str, list[dict]] = {}
    hitl_by_ref: dict[str, list[dict]] = {}
    for h in snap.get("hitl") or []:
        o = h.get("origin") or {}
        if o.get("run_id"):
            hitl_by_run.setdefault(o["run_id"], []).append(h)
        elif o.get("record_kind") == "work_item" and o.get("ref"):
            hitl_by_ref.setdefault(o["ref"], []).append(h)

    def connected(w: dict) -> bool:
        return bool(by_wi.get(w["id"]) or hitl_by_ref.get(w["id"])
                    or (w.get("parent") and w["parent"] in by_id))

    shown = [w for w in wi_open if connected(w)][:GRAPH_WI_CAP]
    if not shown:
        return []
    lines = ["flowchart LR", "    " + _CLASSES]
    n = {"i": 0, "r": 0, "h": 0, "b": 0, "t": 0}

    def nid(prefix: str) -> str:
        n[prefix] += 1
        return f"{prefix}{n[prefix]}"

    parent_node: dict[str, str] = {}
    runs_drawn = 0
    hitl_drawn = 0

    def draw_hitl(hs: list[dict], parent: str) -> None:
        nonlocal hitl_drawn
        for h in hs[:3]:
            hid = nid("h")
            lines.append(f'    {hid}{{{{"{mm(h["id"], 12)} {mm(h.get("hitl_type"), 20)}"}}}}:::hitl -.- {parent}')
            hitl_drawn += 1

    for item in shown:
        node = nid("i")
        pid = item.get("parent")
        if pid and pid in by_id:
            if pid not in parent_node:
                parent_node[pid] = nid("t")
                p = by_id[pid]
                lines.append(f'    {parent_node[pid]}["{mm(p.get("alias") or p.get("number"), 16)} {mm(p.get("title"), 40)}'
                             f' ({mm(p.get("phase") or p.get("status"), 14)})"]:::iter')
            lines.append(f"    {parent_node[pid]} --> {node}")
        label = f'{mm(item.get("alias"), 14)} {mm(item.get("title"), 40)} ({mm(item.get("status"), 12)})'
        lines.append(f'    {node}["{label}"]')
        draw_hitl(hitl_by_ref.get(item["id"], []), node)
        for r in by_wi.get(item["id"], []):
            if runs_drawn >= GRAPH_RUN_CAP:
                break
            runs_drawn += 1
            rn = nid("r")
            lines.append(f'    {node} --> {rn}["run {mm(short(r["run_id"]), 8)} · {mm(r.get("host") or "-", 14)}'
                         f' · {mm(r["status"], 10)}"]:::{_run_class(r["status"])}')
            if r.get("branch"):
                bn = nid("b")
                lines.append(f'    {rn} --> {bn}(["{mm(r["branch"], 36)}"])')
            draw_hitl(hitl_by_run.get(r["run_id"], []), rn)
    return lines


# -- (c) status board ----------------------------------------------------------------------

_RUN_COLUMNS = ("queued", "running", "waiting", "ready", "manual", "failed")
_WI_COLUMNS = tuple(
    s for s in ("intake", "needs_info", "ready", "in_progress", "verifying", "deferred")
    if s in store_model.WORK_ITEM_STATES
)


def _kanban(columns: list[tuple[str, str, list[str]]]) -> list[str]:
    lines = ["kanban"]
    for key, name, cards in columns:
        lines.append(f"  c_{key}[{plain(name, 30)}]")
        for idx, card in enumerate(cards[:KANBAN_CAP]):
            lines.append(f"    k_{key}_{idx}[{plain(card, 52)}]")
        if len(cards) > KANBAN_CAP:
            lines.append(f"    k_{key}_more[+{len(cards) - KANBAN_CAP} more]")
    return lines


def _board_runs(snap: dict) -> list[str]:
    by = snap.get("runs") or {}
    cols = []
    for st in _RUN_COLUMNS:
        rows = by.get(st) or []
        cards = [f"{short(r['run_id'])} {r.get('branch') or r.get('work_item_ref') or ''}".strip() for r in rows]
        cols.append((st, f"{st} {len(rows)}", cards))
    if not any(c[2] for c in cols):
        return []
    done = len(by.get("done") or [])
    if done:
        cols.append(("done", f"done {done}", []))
    return _kanban(cols)


def _board_work_items(snap: dict) -> list[str]:
    counts = (snap.get("work_items") or {}).get("counts") or {}
    open_items = (snap.get("work_items") or {}).get("open") or []
    cols = []
    for st in _WI_COLUMNS:
        cards = [f"{i.get('alias')} {i.get('priority') or ''} {i.get('title') or ''}" for i in open_items
                 if i.get("status") == st]
        cols.append((st, f"{st} {counts.get(st, 0)}", cards))
    if not any(c[2] for c in cols):
        return []
    closed = sum(v for k, v in counts.items() if k not in _WI_COLUMNS)
    if closed:
        cols.append(("closed", f"closed {closed}", []))
    return _kanban(cols)


# -- (d) timeline --------------------------------------------------------------------------


def _timeline(snap: dict) -> list[str]:
    now = _t(snap.get("generated_at")) or dt.datetime.now(dt.timezone.utc)
    floor = now - dt.timedelta(hours=GANTT_WINDOW_H)
    bars: list[tuple[str, str, str, dt.datetime, dt.datetime]] = []  # section, name, tag, start, end
    for r in _all_runs(snap):
        start = _t(r.get("created_at"))
        if start is None:
            continue
        end = now if r["status"] in ACTIVE_RUN else (_t(r.get("updated_at")) or now)
        if end < floor:
            continue
        tag = {"running": "active", "manual": "crit", "failed": "crit"}.get(r["status"], "done" if r["status"] in (
            "ready", "done") else "")
        sec = f"{r.get('host') or 'unknown'} {r.get('kind') or ''}".strip()
        bars.append((sec, f"{short(r['run_id'])} {r['status']}", tag, max(start, floor), end))
    bars.sort(key=lambda b: b[3], reverse=True)
    bars = bars[:GANTT_CAP]
    for x in (snap.get("leases") or [])[:10]:
        start, end = _t(x.get("acquired_at")), _t(x.get("expires_at"))
        if start and end and x.get("holder"):
            bars.append(("leases", f"{x['resource']} {'expired' if x.get('expired') else x['holder']}",
                         "crit" if x.get("expired") else "active", max(start, floor), max(end, floor)))
    if not bars:
        return []
    lines = ['%%{init: {"gantt": {"useWidth": 1000, "leftPadding": 140}}}%%',
             "gantt", "    dateFormat YYYY-MM-DD HH:mm", "    axisFormat %m-%d %H:%M",
             "    tickInterval 12hour", "    title Runs and leases (UTC)"]
    sections: dict[str, list] = {}
    for b in bars:
        sections.setdefault(b[0], []).append(b)
    n = 0
    for sec, items in sections.items():
        lines.append(f"    section {plain(sec, 30)}")
        for _, name, tag, start, end in sorted(items, key=lambda b: b[3]):
            n += 1
            if end <= start:
                end = start + dt.timedelta(minutes=1)
            label = plain(name, 40)
            if label.split()[0].lower() in GANTT_WORDS:
                label = "- " + label
            lines.append(f"    {label} :{tag + ', ' if tag else ''}g{n}, {_stamp(start)}, {_stamp(end)}")
    return lines


# -- requirements and their branches ---------------------------------------------------------


def _requirements(view: dict) -> list[str]:
    """One row per requirement, for the owner to read: Chinese, and repositories instead of branch names."""
    def where(r: dict) -> str:
        if r.get("branch") is None:
            return f"{r['repo']}：{r['branches']} 个分支，没有唯一的集成分支"
        kind = "" if r["integration"] else "单个分支，"
        gap = "无上游主干" if r["ahead"] is None else f"落后 {r['behind']}，领先 {r['ahead']}"
        return f"{r['repo']}：{kind}{gap}，" + ("已推送" if r["pushed"] else f"{r['unpushed']} 个提交未推送")

    rows = view["requirements"]
    ages = [r["remote_at"] for row in rows for r in row["repos"] if r.get("remote_at")]
    out = [f"只读，不联网刷新。远端信息最早取自 {cell(min(ages)) if ages else '未知时间'}。", "",
           "| 需求 | 各仓进度 | 负责的会话 | 等谁 |", "| --- | --- | --- | --- |"]
    for row in rows[:TABLE_CAP]:
        who = "<br>".join(cell(f"{s['task']}（{str(s['session'])[:8]}）") for s in row["sessions"][:3]) or "—"
        title = row.get("title") or ""
        title = title if title.startswith(row["requirement"]) else f"{row['requirement']} {title}".strip()
        out.append(f"| {cell(title, 60)} | {'<br>'.join(cell(where(r)) for r in row['repos'])} | {who} | {cell(row['waiting_on'])} |")
    if len(rows) > TABLE_CAP:
        out.append(f"| 另有 {len(rows) - TABLE_CAP} 个需求未显示 | | | {code(DELIVERY + ' branches overview')} |")
    loose = view["unregistered"]
    if loose["branches"]:
        per_repo = "，".join(f"{k} {v}" for k, v in sorted(loose["repos"].items(), key=lambda kv: -kv[1]))
        total = f"共 {loose['branches']} 个分支：{per_repo}"
        out.append(f"| 未登记 | {cell(total, 300)} | — | — |")
    return out


# -- page ----------------------------------------------------------------------------------


def _fence(lines: list[str]) -> list[str]:
    return ["```mermaid", *lines, "```"]


def _capacity(snap: dict) -> list[str]:
    adm_state, adm_reasons, adm_top = _admission_state(snap)
    if adm_state == "paused":
        detail = "; ".join(adm_reasons)
        if adm_top:
            detail = f"{detail} · top: {adm_top}" if detail else f"top: {adm_top}"
        adm_text = f"PAUSE {cell(detail)}" if detail else "PAUSE"
    elif adm_state == "throttled":
        detail = "; ".join(adm_reasons)
        if adm_top:
            detail = f"{detail} · top: {adm_top}" if detail else f"top: {adm_top}"
        adm_text = f"THROTTLED {cell(detail)}" if detail else "THROTTLED"
    elif adm_state == "busy":
        adm_text = "busy"
    else:
        adm_text = "admit"
    slots = ", ".join(f"{k} {v['used']}/{v['limit']}" for k, v in (snap.get("slots") or {}).items())
    out = [f"- Autopilot: {'enabled' if snap.get('enabled') else 'disabled'}; admission: "
           f"{adm_text}; slots: {cell(slots)}"]
    am = snap.get("active_maintenance")
    if isinstance(am, dict):
        elapsed = am.get("elapsed_s")
        parts: list[str] = []
        if am.get("alive") is False:
            parts.append("awaiting reap")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            parts.append(f"{elapsed}s")
        detail = f", {', '.join(parts)}" if parts else ""
        out.append(
            f"- Maintenance: {cell(am.get('kind') or 'self-apply')} {cell(am.get('run_id') or '-')} "
            f"{cell(am.get('branch') or '-')} (pid {cell(am.get('pid') or '-')}{detail})"
        )
    lt = snap.get("last_tick")
    out.append(f"- Last tick: {cell(lt['at']) if lt else 'never'}")
    for name, p in ((snap.get("quota") or {}).get("pools") or {}).items():
        wins = ", ".join(f"{b['window']} {round((b.get('remaining_fraction') or 0) * 100)}%"
                         + (" (stale)" if b.get("stale") else "") for b in p.get("buckets") or [])
        out.append(f"- Quota {cell(name)} ({cell(p.get('host'))}{'' if p.get('enabled') else ', disabled'}): {cell(wins) or 'no reading'}")
    return out


def _archive_section(snap: dict) -> list[str]:
    archive = snap.get("archive") or []
    pending = snap.get("callbacks_pending") or {}
    drafts = pending.get("drafts") or []
    relays = pending.get("relay") or []
    if not archive and not drafts and not relays:
        return []
    out: list[str] = ["", "## 交付归档", ""]
    if drafts or relays:
        out.append(f"- 待处理回调：草稿 {len(drafts)} 条，Relay 队列 {len(relays)} 条（`{DELIVERY} callbacks relay list`）")
        out.append("")
    if archive:
        out += ["| 事项 | 来源 | 摘要 | 回调状态 | 时间 |", "| --- | --- | --- | --- | --- |"]
        for entry in archive[:TABLE_CAP]:
            item_lbl = (entry.get("work_item_label") or entry.get("work_item_number") or entry.get("work_item_alias")
                        or entry.get("archive_id"))
            title = f"{item_lbl} {entry.get('title') or ''}".strip()
            cb_str = ", ".join(
                f"{c.get('adapter') or c.get('kind')}:{c.get('status')}"
                for c in (entry.get("callbacks") or [])
            ) or "archived"
            out.append(
                f"| {cell(title, 60)} | {cell(entry.get('source') or '-')} | {cell(entry.get('summary') or '-', 80)} "
                f"| {cell(cb_str)} | {cell(entry.get('at') or '')} |"
            )
        out.extend(_more(len(archive), TABLE_CAP, "archived items", columns=5))
    return out


def render(snapshot: dict) -> str:
    snap = snapshot
    counts = (snap.get("work_items") or {}).get("counts") or {}
    out = ["# Workbench", "",
           f"Read-only view of the loome landscape, generated {cell(snap.get('generated_at'))}. It changes nothing: "
           f"refresh it with {code(DELIVERY + ' workbench render')}; every row names the command that opens the item.", ""]
    out += _capacity(snap)
    for w in snap.get("warnings") or []:
        out.append(f"- Warning: {cell(w, 160)}")
    out += ["", "## Waiting on me", ""]
    rows = _waiting_rows(snap)
    if rows:
        out += ["| Item | What | Why | Open with |", "| --- | --- | --- | --- |", *rows]
    else:
        out.append("Nothing is waiting on you.")
    if snap.get("branches"):
        out += ["", "## 需求进度", "", *_requirements(snap["branches"])]
    tracked = snap.get("session_work_items") or []
    if tracked:
        out += ["", "## Session work items", "", "| Work item | Parent | Title | Stage | Open checks | Open with |",
                "| --- | --- | --- | --- | --- | --- |"]
        for row in tracked[:TABLE_CAP]:
            stage = "paused" if row.get("paused") else row.get("gate") or row["stage"]
            pending = [f"{step} {_flat(case, 36)}" for case, step in row["pending"].items()]
            checks = ", ".join(pending + row["remaining"]) or "—"
            out.append("| " + " | ".join(cell(value) for value in (
                row["ref"], row.get("parent") or "—", row["title"], stage, checks))
                + f" | {_work_item_command(row['ref'])} |")
        out += _more(len(tracked), TABLE_CAP, "session work items", columns=6)
    views = [
        ("Hierarchy", "Parent work item, child work item, run (host) and branch; open decisions hang on their node. Only items with a "
                      "link to a run, decision or parent are drawn; done runs are not.", _hierarchy(snap)),
        ("Status board: runs", f"Done runs are only counted. At most {KANBAN_CAP} cards per column.", _board_runs(snap)),
        ("Status board: work items", "Column headings count every item in that state (all states: " + ", ".join(
            f"{k} {v}" for k, v in sorted(counts.items())) + f"). At most {KANBAN_CAP} cards per column; closed "
            "items are only counted.", _board_work_items(snap)),
        ("Timeline", f"Runs by host and slot, and leases, over the last {GANTT_WINDOW_H} hours.", _timeline(snap)),
    ]
    for title, note, lines in views:
        out += ["", f"## {title}", "", note, ""]
        out += _fence(lines) if lines else ["Nothing to show."]
    out += _archive_section(snap)
    return "\n".join(out) + "\n"
