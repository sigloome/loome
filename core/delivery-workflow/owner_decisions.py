"""The owner's own words behind the decisions a change cites, for the independent review (D-5ac924b4).

A reviewer cannot tell from a commit message whether the owner approved something. `evidence(text, adapters)`
looks up every decision number in `text` and gives, for each one, either the message the owner typed or why
it is not verified. Verified means all of: the record is a decision in force, made by a person; its source
names a session and a time; that host's own transcript has a message a person typed there at that time
(`human_turns` of the transcripts port); and the record's `user_words` are in that message, outside its quoted
lines and pasted text. A record that joins words of several messages is not verified. Everything else is `verified: false` with a reason and none of the words.

An agent writes the records, so only the transcript is proof; the capture ledger is not, because it also holds
prompts that agents wrote. A paste the host does not mark as one cannot be told from typing. Records and transcripts are read from the account's home with a clean environment, so
variables of the calling process (LOOME_*, CLAUDE_CONFIG_DIR, HOME) cannot point elsewhere; an install or host
that needs them gets nothing verified. Like the rest of the gate, this does not defend against code that rewrites files in
the owner's home directory.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import os
import pwd
import re
from pathlib import Path

import signals
from data import Data

REF_RE = re.compile(r"(?<![\w-])D-(?:[0-9a-f]{8}|\d{1,6})(?![\w-])")
MAX_REFS = 10
MAX_SAID = 8000  # a longer message is refused, not cut: what is cut could limit the approval
MAX_ASKED = 4000
SAME_MOMENT = dt.timedelta(seconds=2)  # the record's time may come from a hook, a moment after the host's
DELIVERY = dt.timedelta(minutes=15)  # a message sent to a busy session is recorded when it is delivered
# What the app puts around typed text: its own marks on a line of their own, quoted lines, and blocks such as
# <system-reminder> or <pasted_content id="5a6a">, whose closing tag repeats the id.
_TAG = r"[a-z]+(?:[-_][a-z]+)+"
_MARK_RE = re.compile(r"^<!-- (?:reply(?: \d+)?|attach|SELECTED) -->[ \t]*$", re.MULTILINE)
_QUOTE_RE = re.compile(r"^[ \t]*>.*(?:\n[ \t]*>.*)*", re.MULTILINE)
_OPEN_RE = re.compile(rf"<({_TAG})(?: id=\"([^\"<>]*)\"| [^<>]*)?>")
_EMPTY_RE = re.compile(rf"<{_TAG}(?: [^<>]*)?/>")
_SPECIAL_RE = re.compile(rf"^[ \t]*>|</?{_TAG}\b|<!--", re.MULTILINE)
APP_NOTE = "system-reminder"
# Where a clause ends: a line end, a stop or a comma, but not one inside a word or number (1.1.2, 12:30). Emphasis,
# quotes and brackets can stand in the middle of a clause.
_CLAUSE_RE = re.compile(r"\n|[。！？；：，、…]|[.!?;:,](?![0-9A-Za-z])")
_LIST_MARK_RE = re.compile(r"^\s*(?:[-+#]+|\d+\))\s+")


class _No(Exception):
    """Not verified; the message is the reason."""


def _ports(adapters: Path) -> list:
    """The `human_turns` functions of the hosts whose transcripts tell who typed a message."""
    out = []
    for path in sorted(Path(adapters).glob("*/transcripts/transcripts.py")):
        spec = importlib.util.spec_from_file_location(f"loome_turns_{path.parents[1].name.replace('-', '_')}", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if hasattr(mod, "human_turns"):
            out.append(mod.human_turns)
    return out


def _split(text: str, echoes: list[tuple[int, int]] = ()) -> tuple[str, str]:
    """What the owner typed, and what came along with it (pasted, quoted, taken from a page or, at `echoes`, repeated
    from the agent; the app's own notes are dropped). `[attached N]` keeps each piece's place, so every answer stays with its question.

    Read from the start, so a mark inside a quote or a block is part of it. Attached text can hold tags of its own:
    a message that does not come apart cleanly is refused."""
    unclear = _No("typed and attached text cannot be told apart")
    typed, attached, pos = "", [], 0
    since: dict[str, int] = {}  # block name -> where in `typed` its last block ended
    while True:
        m = _SPECIAL_RE.search(text, pos)
        echo = next((e for e in echoes if e[0] >= pos and (m is None or e[1] <= m.start())), None)
        if echo:
            attached.append(text[slice(*echo)].strip())
            typed, pos = f"{typed}{text[pos:echo[0]]}\n[attached {len(attached)}]\n", echo[1]
            continue
        if m is None:
            break
        typed, pos = typed + text[pos:m.start()], m.start()
        if found := _MARK_RE.match(text, pos) or _EMPTY_RE.match(text, pos):
            pos = found.end()
            continue
        if found := _QUOTE_RE.match(text, pos):
            name, end = "", found.end()
        elif found := _OPEN_RE.match(text, pos):
            name = found[1]
            close = f"</{name}>" if found[2] is None else f'</{name} id="{found[2]}">'
            end = text.find(close, found.end())
            # Without an id, text between two blocks of one name could be inside a single block.
            if end < 0 or (found[2] is None and (f"<{name}" in text[found.end():end]
                                                 or _fold(typed[since.get(name, len(typed)):]))):
                raise unclear
            end += len(close)
        else:
            raise unclear
        # A block in the middle of a line must not look like the end of a sentence.
        before = "\n" if not typed or typed.endswith("\n") else " "
        after = "\n" if re.match(r"[ \t]*(?:\n|$)", text[end:]) else " "
        if name == APP_NOTE:
            typed += before + after
        else:
            attached.append(text[pos:end].strip())
            typed += f"{before}[attached {len(attached)}]{after}"
        since[name], pos = len(typed), end
    typed += text[pos:]
    return (re.sub(r"\n{3,}", "\n\n", typed).strip(),
            "\n\n".join(f"[attached {i}]\n{piece}" for i, piece in enumerate(attached, 1)))


def _fold(typed: str) -> str:
    """Typed words on one line, without the places of attached text."""
    return " ".join(re.sub(r"\[attached \d+\]", " ", typed).split())


def _clauses(typed: str) -> list[str]:
    parts = _CLAUSE_RE.split(re.sub(r"\[attached \d+\]|[*`]", "", typed))
    return [" ".join(_LIST_MARK_RE.sub("", part).split()) for part in parts if part.strip()]


def _holds(said: list[str], words: list[str]) -> bool:
    """Whole clauses in a row: part of one ("merge it" in "do not merge it") can mean the opposite."""
    return any(said[i:i + len(words)] == words for i in range(len(said) - len(words) + 1))


def owner_home() -> Path:
    """The account's home, not $HOME: whoever starts the review must not choose where the evidence comes from."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def _mask(text: str) -> str:
    text = signals._PEM_BLOCK_RE.sub("<redacted>", text)
    text = signals._KNOWN_TOKEN_RE.sub("<token>", signals.redact_credentials(text))
    return signals.redact_phones_and_ids(signals._EMAIL_RE.sub("<email>", text), preserve_git_sha=True)


def _near(turn: dict, when: dt.datetime) -> bool:
    try:
        late = when - signals.parse_iso(turn["at"])
    except signals.SignalError:
        return False
    return -SAME_MOMENT <= late <= (DELIVERY if turn["queued"] else SAME_MOMENT)


def _verify(rec: dict, ports: list) -> dict:
    if rec.get("error") or not isinstance(rec.get("data"), dict):
        raise _No("no such decision in the owner's records")
    data = rec["data"]
    if rec.get("kind") != "decision" or data.get("status") != "decided" or rec.get("conflicts"):
        raise _No("not a decided record")
    if not str(data.get("decided_by") or "").startswith("human:"):
        raise _No("not decided by a person")
    newer = [ln.get("src") for ln in (rec.get("links") or {}).get("in") or [] if ln.get("rel") in ("revises", "supersedes")]
    if newer:
        raise _No(f"revised by {', '.join(map(str, newer))}; cite the decision in force")
    words = data.get("user_words")
    words = _clauses(_split(words)[0]) if isinstance(words, str) else []
    if not words:
        raise _No("the record has no words of the owner")
    source = data.get("source") if isinstance(data.get("source"), dict) else {}
    session, at = source.get("session_id"), source.get("ts")
    if not (isinstance(session, str) and session and isinstance(at, str) and at):
        raise _No("the record has no source message")
    try:
        when = signals.parse_iso(at)
    except signals.SignalError as exc:
        raise _No("the record has no source message: unreadable time") from exc
    turns = [t for port in ports for t in port(session, {"HOME": str(owner_home())}) if _near(t, when)]
    if not turns:
        raise _No("no message the owner typed was found at the recorded session and time")
    for turn in sorted(turns, key=lambda t: abs(when - signals.parse_iso(t["at"]))):
        said, attached = _split(turn["text"], turn["echoes"])
        if _holds(_clauses(said), words):
            break
    else:
        raise _No("the recorded words are not in the owner's message")
    if len(said) + len(attached) > MAX_SAID:
        raise _No("the owner's message is too long to show in full")
    if _mask(said) != said:
        raise _No("the owner's message holds text that must be masked, which could hide a limit of the approval")
    asked = _mask(turn["before"].strip())  # masked first: the cut could part a secret from its name
    asked = asked if len(asked) <= MAX_ASKED else "[start cut] " + asked[-MAX_ASKED:]
    return {"said_at": turn["at"], "owner_said": said, "attached": _mask(attached), "asked": asked}


def evidence(text: str, adapters: Path) -> list[dict]:
    """One entry per decision number cited in `text`. Never raises: what cannot be checked is not verified."""
    refs = list(dict.fromkeys(REF_RE.findall(text)))
    if not refs:
        return []
    looked = refs[:MAX_REFS]
    try:
        ports = _ports(adapters)
        records = Data(home=owner_home()).get_many(looked)
        if len(records) != len(looked):
            raise ValueError("records missing")
    except Exception as exc:  # noqa: BLE001 - no records or no port: nothing is verified
        ports, records, broken = [], None, type(exc).__name__
    out = []
    for i, ref in enumerate(refs):
        entry: dict = {"ref": ref, "verified": False}
        try:
            if i >= MAX_REFS:
                raise _No(f"more than {MAX_REFS} decisions cited")
            if records is None:
                raise _No(f"the owner's records or transcripts could not be read ({broken})")
            found = _verify(records[i], ports)
            claims = {k: _mask(str(records[i]["data"].get(k) or ""))[:MAX_ASKED] for k in ("title", "decision")}
            entry.update(verified=True, **found, **claims)
        except _No as exc:
            entry["reason"] = str(exc)
        except Exception as exc:  # noqa: BLE001 - a malformed record or transcript
            entry["reason"] = f"could not be checked ({type(exc).__name__})"
        out.append(entry)
    return out
