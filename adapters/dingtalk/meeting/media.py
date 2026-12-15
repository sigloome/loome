"""Bounded DWS queries for explicitly requested group recordings and reminders."""
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

MAX_FILE_BYTES = 64 * 1024 * 1024
_AUDIO = {".wav", ".m4a", ".mp3", ".aac", ".amr", ".ogg", ".opus", ".flac", ".webm"}
# Limit bytes during download, not just at ASR time. Use a separate process so
# a threaded router never changes its own rlimits or needs a preexec_fn.
_LIMIT_DOWNLOAD = """import os, resource, sys
limit = int(sys.argv[1])
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
os.execvp(sys.argv[2], sys.argv[2:])
"""


def _require(ok):
    if not ok:
        raise ValueError("incomplete or unexpected DWS data")


def _id(value):
    _require(isinstance(value, str) and 0 < len(value) <= 1024 and value.isprintable()
             and not value.startswith("-") and "," not in value and not any(c.isspace() for c in value))
    return value


def _run(dws, *args, deadline, cwd=None):
    command = [dws, *args, "-f", "json"]
    if cwd is not None:
        command = [sys.executable, "-I", "-S", "-c", _LIMIT_DOWNLOAD, str(MAX_FILE_BYTES), *command]
    timeout = min(deadline - time.monotonic(), 60 if cwd else 30)
    _require(timeout > 0)
    try:
        result = subprocess.run(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout)
        _require(result.returncode == 0 and len(result.stdout) <= 8 * 1024 * 1024)
        data = json.loads(result.stdout)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        raise ValueError("DWS read failed") from None
    _require(isinstance(data, dict) and not data.get("error") and not data.get("errors")
             and not data.get("partial") and not data.get("truncated") and not data.get("failedCount")
             and not data.get("failures") and not data.get("decryptFailedCount"))
    return data


def _complete(page):
    _require(isinstance(page, dict) and page.get("complete") is True and page.get("hasMore") is False
             and page.get("partial") is False and page.get("failedCount") == 0 and not page.get("failures")
             and not page.get("nextCursor") and not page.get("truncated") and not page.get("errors"))


def group_members(dws, conversation_id, names):
    """Resolve only unique exact aliases in a complete membership snapshot."""
    _id(conversation_id)
    _require(isinstance(names, (list, tuple, set)) and all(isinstance(n, str) for n in names))
    deadline = time.monotonic() + 60
    data = _run(dws, "chat", "+chat-members-list", "--conversation-id", conversation_id,
                "--member-types", "user", deadline=deadline)
    _complete(data)
    _require(data.get("conversationId") == conversation_id and isinstance(data.get("buckets"), dict)
             and isinstance(data.get("counts"), dict) and isinstance(data.get("users"), list))
    bucket = data["buckets"].get("users")
    _complete(bucket)
    users = data["users"]
    _require(bucket.get("count") == data["counts"].get("users") == len(users))
    aliases = []
    for row in users:
        _require(isinstance(row, dict))
        labels = [row.get(k) for k in ("name", "nick", "memberEmpName", "memberNick", "memberGroupNick")]
        _require(all(v is None or isinstance(v, str) for v in labels))
        aliases.append({v.strip() for v in labels if v and v.strip()})
    # Count aliases even on rows without a convertible staff ID. Otherwise a
    # duplicate could appear unique after filtering unresolved members.
    counts = Counter(label for labels in aliases for label in labels)
    owners = {name: i for i, labels in enumerate(aliases) for name in labels if counts[name] == 1}
    selected = {}
    for name in names:
        index = owners.get(name)
        if index is not None and (index in selected or len(selected) < 20):
            selected.setdefault(index, set()).add(name)
    members = []
    for index, labels in selected.items():
        open_id = users[index].get("openDingtalkId")
        if not open_id:
            continue
        result = _run(dws, "contact", "user", "get-by-open-dingtalk-id", "--id", _id(open_id),
                      deadline=deadline)
        _require(result.get("success") is True and result.get("errorCode", 0) == 0)
        uid = _id(result.get("user_id"))
        _require(uid.lower() not in {"all", "@all"} and len(uid) <= 64)
        members.append((uid, labels))
    return members


def _created(row):
    value = row.get("createTime")
    _require(isinstance(value, str))
    try:
        return time.mktime(time.strptime(value, "%Y-%m-%d %H:%M:%S"))
    except (OverflowError, OSError, ValueError):
        raise ValueError("invalid message time") from None


def _resource(row):
    kind = str(row.get("messageType", "")).lower()
    if kind not in {"audio", "voice", "file"}:
        return None
    refs = row.get("resourceRefs")
    _require(not row.get("forwarded") and "quotedMessage" not in row
             and isinstance(refs, list) and len(refs) == 1 and isinstance(refs[0], dict))
    ref = refs[0]
    if kind == "file":
        _require(isinstance(ref.get("name"), str) and ref.get("contentType", "file") == "file")
        if Path(ref["name"]).suffix.lower() not in _AUDIO:
            return None
    _require(ref.get("type") in ("fileId", "mediaId") and ref.get("resourceIdType", ref["type"]) == ref["type"])
    return row["messageId"], ref["type"], _id(ref.get("resourceId"))


def _sources(page, cid, mid, limit):
    # One newest-first page is intentional. Allow more *older* messages only
    # when the chosen recording sequence ends within this page.
    more = page.get("hasMore") is True
    _require((page.get("complete") is True and page.get("hasMore") is False)
             or (more and page.get("complete") is False and page.get("stopReason") == "single_page"))
    rows = page.get("messages")
    _require(isinstance(rows, list) and page.get("count") == len(rows) <= limit + 1)
    positions = {}
    for index, row in enumerate(rows):
        _require(isinstance(row, dict) and row.get("conversationId") == cid)
        row_id = _id(row.get("messageId"))
        _require(row_id not in positions)
        positions[row_id] = index
    _require(mid in positions)
    anchor = positions[mid]
    current = rows[anchor]
    # The authenticated callback's exact message ID anchors senderId. DWS
    # may return an openDingtalkId here, not the callback's staff_id.
    sender = _id(current.get("senderId"))
    newest = _created(current)
    now = time.time()
    _require(now - 43200 <= newest <= now + 60)
    quoted = "quotedMessage" in current
    if quoted:
        quote = current["quotedMessage"]
        _require(isinstance(quote, dict) and quote.get("conversationId", cid) == cid)
        index = positions.get(_id(quote.get("messageId")))
        _require(index is not None and index > anchor)
        candidates = [rows[index]]
    else:
        candidates = rows[anchor + 1:]
    sources = []
    for row in candidates:
        if not quoted and row.get("senderId") != sender:
            break
        ref = _resource(row)
        if not ref:
            break
        created = _created(row)
        _require(now - 43200 <= created <= newest and len(sources) < 5)
        sources.append(ref)
        newest = created
    else:
        _require(quoted or not more)
    _require(sources)
    return reversed(sources)


def _fetch(dws, cid, sources, folder, deadline):
    paths = []
    for i, (mid, kind, rid) in enumerate(sources):
        path = folder / f"recording-{i}.bin"
        # Passing both identities forces exactChatMessage to verify even
        # fileId resources against the original message and conversation.
        result = _run(dws, "chat", "+messages-resource-download", "--type", kind,
                      "--resource-id", rid, "--message-id", mid, "--open-conversation-id", cid,
                      "--output", path.name, cwd=folder, deadline=deadline)
        _require(result.get("messageVerified") is True and result.get("messageId") == mid
                 and result.get("resourceId") == rid and result.get("resourceType") == kind
                 and result.get("localPath") == path.name)
        info = path.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                 and 0 < info.st_size == result.get("sizeBytes") <= MAX_FILE_BYTES)
        path.chmod(0o600)
        paths.append(path)
    return paths


@contextmanager
def history_audio(dws, message, limit):
    """Fetch the quoted recording or the requester's adjacent recordings."""
    _require(isinstance(message, dict) and message.get("conversation_type") == "2"
             and message.get("bot_mentioned") is True and type(limit) is int and limit > 0
             and message.get("sender_corp_id") == message.get("chatbot_corp_id"))
    _id(message.get("staff_id"))
    cid = _id(message.get("conversation_id"))
    mid = _id(message.get("message_id"))
    limit = min(limit, 100)
    deadline = time.monotonic() + 150
    page = _run(dws, "chat", "+chat-messages", "--conversation-id", cid, "--limit", str(limit + 1),
                "--no-reactions", deadline=deadline)
    sources = _sources(page, cid, mid, limit)
    with tempfile.TemporaryDirectory(prefix="bot-recordings-") as directory:
        try:
            paths = _fetch(dws, cid, sources, Path(directory), deadline)
        except OSError:
            raise ValueError("invalid local recording") from None
        yield paths
