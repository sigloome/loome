"""Read one explicitly requested personal source. Returned text remains untrusted."""
import json
import os
import re
import subprocess

MAX_CHARS = 30000
MAX_BYTES = 2 * 1024 * 1024
SEARCH_PAGES = 5
TRANSCRIPT_PAGES = 20
ID = r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}"
TRACKING = r"(?:from|utm_scene|utm_source|utm_medium)=[a-zA-Z0-9_-]{1,80}"
TRACKING_QUERY = rf"(?:\?{TRACKING}(?:&{TRACKING})*)?"
LINKS = {
    "document": re.compile(rf"https://alidocs\.dingtalk\.com/i/nodes/({ID}){TRACKING_QUERY}"),
    "minutes": re.compile(rf"https://shanji\.dingtalk\.com/(?:app/transcribes/({ID}){TRACKING_QUERY}"
                          rf"|meeting/minutes\?taskUuid=({ID})(?:&{TRACKING})*)"),
}
LATEST = "最新听记"
DENIED = "仅限本人或已开放听记查询且明确 @ 机器人的群。"
INVALID = "请在当前消息中明确提供一条钉钉听记或文档节点链接、听记《完整标题》或“最新听记”。"
FAILED = "无法确认已完整读取指定资料，请检查权限、链接和内容长度。"


def _require(ok, reason=FAILED):
    if not ok:
        raise ValueError(reason)


def _authorize(message, config):
    _require(isinstance(message, dict) and message.get("user_text") is True and isinstance(config, dict), DENIED)
    for key in ("staff_id", "sender_corp_id", "conversation_id", "message_id"):
        _require(isinstance(message.get(key), str) and message[key].strip(), DENIED)
    corp = message["sender_corp_id"]
    _require(corp == message.get("chatbot_corp_id") and
             (not config.get("corp_id") or config["corp_id"] == corp), DENIED)
    owner = message["staff_id"] == config.get("owner")
    if message.get("conversation_type") == "1":
        _require(owner, DENIED)
    else:
        _require(message.get("conversation_type") == "2" and message.get("bot_mentioned") is True, DENIED)
        groups = config.get("groups")
        _require(isinstance(groups, dict), DENIED)
        group = groups.get(message["conversation_id"])
        _require(isinstance(group, dict) and group and (owner or group.get("allow_meeting_lookup") is True), DENIED)


def _resolve(dws, text, source, query, clean_input, confirm):
    """Check a single literal target, then independently confirm intent before any DWS call."""
    _require(isinstance(source, str) and source in LINKS and isinstance(query, str) and
             0 < len(query) <= 512 and isinstance(text, str) and 0 < len(text) <= 4096 and
             text == clean_input(text), INVALID)
    link = LINKS[source].fullmatch(query)
    if link:
        _require(text.count("://") == 1 and LATEST not in text and
                 re.search(r"(?:^|[\s：:（(《「“<]|[一-鿿])" + re.escape(query) +
                           r"(?=$|[\s。，！？；）)》」”>])", text), INVALID)
        _require("《" not in text.replace("《" + query + "》", ""), INVALID)
    else:
        _require(source == "minutes" and not re.search(r"://|www\.|dingtalk\.com", text, re.I), INVALID)
        if query == LATEST:
            _require(text.count(LATEST) == 1 and "《" not in text and "》" not in text, INVALID)
        else:
            _require(len(query) <= 120 and query.isprintable() and not query.startswith(("-", "@")) and
                     text.count("《") == text.count("》") == 1 and LATEST not in text and
                     f"《{query}》" in text, INVALID)
    try:
        approved = confirm(source, query, text)
    except Exception:  # Never propagate a model or provider error containing private text.
        raise ValueError(INVALID) from None
    _require(approved is True, INVALID)
    if link:
        return next(part for part in link.groups() if part)
    if query == LATEST:
        return None  # +transcript without --id selects the caller's newest recording.
    return _find_title(dws, query)


def _complete(data):
    _require(isinstance(data, dict))
    for key in ("complete", "success", "endpointExhausted", "endpoint_exhausted"):
        _require(data.get(key, True) is True)
    for key in ("hasMore", "hasNext", "truncated", "isTruncated", "partial", "dry_run"):
        _require(data.get(key, False) is False)
    _require(not any(data.get(k) for k in ("nextToken", "next_token", "error", "failure", "failurePage")))


def _call(dws, *args):
    try:
        proc = subprocess.run([dws, *args, "--format", "json"], timeout=30,
                              env={**os.environ, "DWS_NO_UPDATE_CHECK": "1"},
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        _require(proc.returncode == 0 and 0 < len(proc.stdout) <= MAX_BYTES)
        result = json.loads(proc.stdout)
    except (ValueError, OSError, TypeError, RecursionError, subprocess.SubprocessError):
        raise ValueError(FAILED) from None
    _complete(result)
    if "ok" not in result and "outcome" not in result:
        return result  # legacy direct business payload
    _require(result.get("ok") is True and result.get("outcome") == "success")
    data, meta = result.get("data"), result.get("meta", {})
    _complete(data)
    _complete(meta)
    if args[0] == "minutes" or "pagination" in meta:
        page = meta.get("pagination")
        _complete(page)
        _require(page.get("endpoint_exhausted") is True)
        if args[0] == "minutes":
            count = data.get("paragraphCount" if args[1] == "+transcript" else "count")
            _require(meta.get("count") == count == page.get("items") and page.get("pages") == data.get("pages"))
    return data


def _rows(data, key, count, limit):
    rows, pages = data.get(key), data.get("pages")
    _require(data.get("complete") is True and type(pages) is int and 1 <= pages <= limit and
             isinstance(rows, list) and rows and type(data.get(count)) is int and
             data[count] == len(rows) and all(isinstance(row, dict) for row in rows))
    return rows


def _find_title(dws, title):
    data = _call(dws, "minutes", "+search", "--query", title, "--scope", "mine",
                 "--page-all", "--page-limit", str(SEARCH_PAGES))
    rows = _rows(data, "minutes", "count", SEARCH_PAGES)
    _require(data.get("scope") == "mine" and type(data.get("scannedCount")) is int and
             len(rows) <= data["scannedCount"] <= 20 * SEARCH_PAGES)
    for row in rows:
        _require(isinstance(row.get("title"), str) and isinstance(row.get("taskUuid"), str)
                 and re.fullmatch(ID, row["taskUuid"]))
    matches = [row["taskUuid"] for row in rows if row["title"] == title]
    _require(len(matches) == 1, "未找到唯一的同名听记，请直接提供听记链接。")
    return matches[0]


def _paragraph(item, depth=0):
    """Prefer full text to its breakdown. Never silently drop an unreadable part."""
    _require(isinstance(item, dict) and depth <= 2)
    for key in ("paragraph", "sentence", "word", "text", "content"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value
    for key in ("sentenceList", "sentences", "wordList", "words"):
        if key in item:
            parts = item[key]
            _require(isinstance(parts, list) and parts)
            return "".join(_paragraph(part, depth + 1) for part in parts)
    raise ValueError(FAILED)


def read_source(dws, message, config, source: str, query: str, *, clean_input, clean_output, confirm) -> str:
    """Read exactly one requested source, or raise ValueError without echoing private data."""
    _authorize(message, config)
    target = _resolve(dws, message.get("text"), source, query, clean_input, confirm)
    if source == "document":
        data = _call(dws, "doc", "read", "--node", target, "--content-format", "markdown")
        _require(data.get("nodeId", target) == target and data.get("dentryUuid", target) == target)
        text = data.get("markdown")
    else:
        flags = ["--id", target] if target else []
        data = _call(dws, "minutes", "+transcript", *flags, "--page-limit", str(TRANSCRIPT_PAGES))
        uid = data.get("taskUuid")
        _require(isinstance(uid, str) and re.fullmatch(ID, uid) and (target is None or target == uid)
                 and data.get("direction") == "0")
        rows = _rows(data, "paragraphList", "paragraphCount", TRANSCRIPT_PAGES)
        text = "\n".join(_paragraph(row) for row in rows)
    _require(isinstance(text, str) and 0 < len(text) <= MAX_CHARS and "\x00" not in text)
    # In particular, never put temporary attachment download URLs into the model context.
    text = clean_output(clean_input(text))
    _require(isinstance(text, str) and text.strip() and len(text) <= MAX_CHARS and not re.search(r"[\ud800-\udfff]", text))
    return text.strip()
