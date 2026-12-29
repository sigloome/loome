"""HITL item -> shared owner-card spec for DingTalk (requirement WI-9691ebe6).

`item_card(item)` builds the spec dict that `dws dev connect notify` validates and renders
(contract: dingtalk-bot-client `docs/owner-card.md`, spec `v: 1`). This module only builds
data; the card and its text form are rendered by `dws`, so no user-visible layout lives here.

Owner-visible text is Chinese. loome core stays generic and English, so this adapter maps, by
`hitl_type`: the category, the labels of loome's fixed autopilot choices, the fixed titles the
autopilot opens (`autopilot.py`) with the reason codes it puts in them, and the fixed lines (deadline,
how to answer by text). Free-text bodies are passed through as written.

Python standard library only.
"""

from __future__ import annotations

import re
from typing import Any

SPEC_VERSION = 1
SUMMARY_MAX, BODY_MAX, FACT_VALUE_MAX, LABEL_MAX = 40, 6000, 200, 12
ACTIONS_MAX, CONTEXT_VALUE_MAX, HINT_MAX, ACTION_TEXT_MAX = 6, 1024, 80, 1024

CATEGORY = {
    "clarification": "待你确认",
    "triage_decision": "待你决定",
    "code_review": "待你评审",
    "permission_admin": "需要你处理",
    "outbound_confirm": "待你确认发送",
    "acceptance_release": "待你验收",
}

# Labels of the choices loome itself opens (autopilot gates and work-item decisions). The callback
# always carries the original choice; only the button label is translated. Other choices show as is.
CHOICE_LABEL = {
    "accept": "接受", "rework": "返工", "keep waiting": "继续等待", "do not": "不要", "noted": "知道了",
    "save and remove": "保存后删除目录", "keep folder": "保留目录", "answer and continue": "回答并继续",
    "decline": "拒绝", "defer": "推迟", "duplicate": "重复", "needs_info": "待补充",
}

# Reason codes autopilot.py puts in a manual-run title or body: the owner reads the phrase; the body keeps
# the code too. A code not listed here shows as is; "manual" adds nothing to 需要人工处理.
REASON_LABEL = {
    "no_commits": "分支上没有新提交", "head_moved": "工作目录已切到别的分支", "head_unreadable": "读不到工作目录的分支",
    "branch_pushed": "分支已经推送过", "branch_exists": "同名分支已有别的提交", "fetch_back_failed": "没能把分支取回仓库",
    "resume_attempts": "多次续跑仍未完成", "manual": "", "interrupted": "任务被中断", "quota": "额度不足",
    "runner": "执行器出错", "runner_waiting": "执行器仍在等待", "stopped": "任务已停止",
    "no_start_args": "缺少启动参数", "spawn_failed": "没能启动执行器", "timeout": "执行超时",
    "quota_attempts": "额度重试次数用完", "quota_auto_continue_off": "额度恢复后不自动继续",
    "start_failed": "启动失败", "resume_failed": "续跑失败", "resume_usage": "续跑参数有误",
    "no_runner": "没有可用的执行器", "no_session": "找不到原会话", "model_not_found": "配置的模型不可用",
    "needs_decision": "需要你做决定", "blocked": "任务受阻", "nothing_to_do": "没有需要做的事",
    "pool_disabled": "此任务已停用原执行器", "quota_gate": "续跑前需核对已有结果或权限决定",
    "unsupported_request": "执行器无法满足任务的权限限制",
}

# A choice that only means something together with a typed answer: no button, the body says how to reply.
TEXT_CHOICE = "answer and continue"
NEED_LABEL = {"decision": "决定", "info": "信息", "access": "访问权限", "permission": "许可"}
DETAILS = "\n\nRun details:\n"  # run_outcome.DETAILS: the mechanics after the part rendered from `outcome`
WITHHELD = "(not sent: this may contain a credential; `hitl show` on the host has the redacted text)"  # hitl.WITHHELD

# Fixed English titles the autopilot opens, per hitl_type: (pattern, Chinese template). `{why}` is the
# reason: "：<phrase>" for a known code, "（<code>）" otherwise; `{because}` is the body's "（<phrase>，<code>）".
TITLE_TEMPLATES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "permission_admin": (
        (re.compile(r"^Run (?P<ref>.+) needs a person \((?P<code>.+)\)$"), "任务 {ref} 需要人工处理{why}"),
        (re.compile(r"^Run (?P<ref>.+) waits for your answer: (?P<n>\d+) question\(s\)$"), "任务 {ref} 等你回答 {n} 个问题"),
        (re.compile(r"^Run (?P<ref>.+): (?P<n>\d+) denied request\(s\)$"), "任务 {ref}：{n} 项请求被拒绝"),
        (re.compile(r"^(?P<n>\d+) unclassified denied request\(s\) on (?P<days>.+)$"), "{n} 项未归类的被拒请求（{days}）"),
        (re.compile(r"^Item (?P<ref>.+) cannot be prepared \((?P<code>.+)\)$"), "条目 {ref} 无法准备（{code}）"),
    ),
    "acceptance_release": (
        (re.compile(r"^Branch ready for (?P<ref>.+)$"), "{ref} 的分支已就绪，待验收"),
    ),
    "triage_decision": (
        (re.compile(r"^Bug (?P<ref>.+) was not reproduced automatically$"), "Bug {ref} 未能自动复现"),
    ),
}

# dws's own rules (internal/helpers/owner_card.go): a body line `^\s{0,3}#{1,6}(\s|$)` outside ``` fences is rejected.
_HEADING = re.compile(r"^\s{0,3}#{1,6}(\s|$)")
_FENCE = re.compile(r"^\s{0,3}```")
_HEADING_MARK = re.compile(r"^\s{0,3}#{1,6}[ \t]?")

# Fixed bodies the autopilot opens (`autopilot.py`), per hitl_type: (pattern, Chinese template). Values
# captured from the English text (run ids, branches, codes, free-text reasons) are kept as they are.
_REPRO_REASONS = (
    (re.compile(r"^The repro run was blocked; it needs: (?P<needs>.+?)\.(?: It reported: (?P<ev>.*))?$", re.S),
     "复现任务做不了，缺少：{needs}。"),
    (re.compile(r"^The repro run gave no answer \((?P<code>.*?)\)\.(?: It reported: (?P<ev>.*))?$", re.S),
     "复现任务没有得出结论（{code}）。"),
    (re.compile(r"^The repro run could not reproduce it, but the item changed since the run started \(or its start state is "
                r"unknown\), so it was not declined\.(?: It reported: (?P<ev>.*))?$", re.S),
     "复现任务没有复现出来，但运行期间条目有变化（或不清楚开始时的内容），所以没有自动拒绝。"),
    (re.compile(r"^The result of the repro run could not be recorded \(no work-item hook\)\.$"), "复现结果无法记录（没有 work-item 钩子）。"),
    (re.compile(r"^Recording the result of the repro run failed \((?P<code>.*)\)\.$", re.S), "记录复现结果失败（{code}）。"),
)
# Codes of a repro run without an answer; run error codes are in REASON_LABEL.
_REPRO_LABEL = {"no_result": "没有留下有效结果", "unclear": "结果没有说明是没复现出来还是没法做", "denied": "运行中有请求被拒绝"}
BODY_TEMPLATES: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    "permission_admin": (
        (re.compile(r"^Run (?P<run>.+) is `manual`: (?P<code>.+?)\. It will not be resumed automatically\. "
                    r"Worktree: (?P<wt>.*?); branch: (?P<br>.*?)\. This job uses a project directory\. It stays in place\."
                    r"(?P<cont> `answer and continue` sends your answer to the run, which goes on in the same folder; "
                    r"nothing is removed\.)?$", re.S),
         "定时任务 {run} 已转人工{because}，不会自动继续。保留项目目录 {wt}，分支为 {br}。{cont}"),
        (re.compile(r"^Run (?P<run>.+) is `manual`: (?P<code>.+?)\. It will not be resumed automatically\. "
                    r"Worktree: (?P<wt>.*?); branch: (?P<br>.*?)\. Unsaved work in the folder: (?P<state>.+?)\. "
                    r"`save and remove` stores them under a private ref in the repository \(nothing is pushed\), "
                    r"checks the copy, then removes the folder; if that fails the folder stays\. "
                    r"`keep folder` removes nothing\. Ignored files are never saved\. Also not saved: earlier staged "
                    r"versions of files changed again, commits no branch or tag points to, and submodule contents\."
                    r"(?: Ignored top-level paths: (?P<ign>.*?)\.)?(?P<cont> `answer and continue` sends your answer to the run, "
                    r"which goes on in the same folder; nothing is removed\.)?$", re.S),
         "任务 {run} 已转人工{because}，不会自动继续。工作目录：{wt}；分支：{br}。目录里未保存的工作：{state}。"
         "选「保存后删除目录」会把它们存到仓库里的私有引用（不会推送），核对无误后再删除目录；保存失败则保留目录。"
         "选「保留目录」什么都不删。被忽略的文件不会保存。另外不会保存：被再次修改的文件的早先暂存版本、没有分支或标签指向的提交、子模块内容。{ign}{cont}"),
        (re.compile(r"^Run (?P<run>.+) is `manual`: (?P<code>.+?)\. It will not be resumed automatically\. "
                    r"Worktree: (?P<wt>.*?); branch: (?P<br>.*)\.$", re.S),
         "任务 {run} 已转人工{because}，不会自动继续。工作目录：{wt}；分支：{br}。"),
        (re.compile(r"^Preparing a run directory for item (?P<ref>.+) failed (?P<n>\d+) times in a row "
                    r"\(last: (?P<code>.+)\)\. The autopilot stops retrying it until this item is closed\.$", re.S),
         "为条目 {ref} 准备运行目录已连续失败 {n} 次（最近：{code}）。在你处理本事项之前，自动流程不再重试。"),
    ),
    "acceptance_release": (
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"It has commits and nothing was pushed, merged or deployed; the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。分支上有提交，尚未推送、合并或部署；运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"It has commits and nothing was pushed, merged or deployed; its uncommitted work was saved as "
                    r"(?P<ref>\S+) and the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。分支上有提交，尚未推送、合并或部署；"
         "未提交的改动已先保存为 {ref}，运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"It has commits and nothing was pushed, merged or deployed; the run directory was kept "
                    r"\((?P<code>.+)\)\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。分支上有提交，尚未推送、合并或部署；"
         "运行目录已保留（{code}，详见 autopilot status）。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"Pre-review passed \(clean\): (?P<detail>.*); waiting for human acceptance; "
                    r"nothing was pushed, merged or deployed; the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。预评审通过（clean：{detail}），等待人工验收。"
         "尚未推送、合并或部署，运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"Pre-review passed \(clean\): (?P<detail>.*); waiting for human acceptance; "
                    r"nothing was pushed, merged or deployed; its uncommitted work was saved as (?P<ref>\S+) "
                    r"and the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。预评审通过（clean：{detail}），等待人工验收。"
         "尚未推送、合并或部署，未提交的改动已先保存为 {ref}，运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"Pre-review passed \(clean\): (?P<detail>.*); waiting for human acceptance; "
                    r"nothing was pushed, merged or deployed; the run directory was kept \((?P<kept>.+)\)\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。预评审通过（clean：{detail}），等待人工验收。"
         "尚未推送、合并或部署，运行目录已保留（{kept}，详见 autopilot status）。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"Pre-review did not pass: (?P<code>\w+) \((?P<detail>.*)\); waiting for human acceptance; "
                    r"nothing was pushed, merged or deployed; the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。预评审未通过（{code}）：{detail}，等待人工验收。"
         "尚未推送、合并或部署，运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"Pre-review did not pass: (?P<code>\w+) \((?P<detail>.*)\); waiting for human acceptance; "
                    r"nothing was pushed, merged or deployed; its uncommitted work was saved as (?P<ref>\S+) "
                    r"and the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。预评审未通过（{code}）：{detail}，等待人工验收。"
         "尚未推送、合并或部署，未提交的改动已先保存为 {ref}，运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"Pre-review did not pass: (?P<code>\w+) \((?P<detail>.*)\); waiting for human acceptance; "
                    r"nothing was pushed, merged or deployed; the run directory was kept \((?P<kept>.+)\)\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。预评审未通过（{code}）：{detail}，等待人工验收。"
         "尚未推送、合并或部署，运行目录已保留（{kept}，详见 autopilot status）。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"loome did not accept it: (?P<code>\w+) \((?P<detail>.*)\); nothing was pushed, merged or deployed; "
                    r"the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。loome 自动验收未通过（{code}）：{detail}。"
         "尚未推送、合并或部署，请你决定。运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"loome did not accept it: (?P<code>\w+) \((?P<detail>.*)\); nothing was pushed, merged or deployed; "
                    r"its uncommitted work was saved as (?P<ref>\S+) and the run directory was removed\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。loome 自动验收未通过（{code}）：{detail}。"
         "尚未推送、合并或部署，请你决定。未提交的改动已先保存为 {ref}，运行目录已清理。"),
        (re.compile(r"^Run (?P<run>.+) finished: branch (?P<br>.+) in (?P<repo>.+), base (?P<base>.+)\. "
                    r"loome did not accept it: (?P<code>\w+) \((?P<detail>.*)\); nothing was pushed, merged or deployed; "
                    r"the run directory was kept \((?P<kept>.+)\)\.$", re.S),
         "任务 {run} 已完成：仓库 {repo} 的分支 {br}，基线 {base}。loome 自动验收未通过（{code}）：{detail}。"
         "尚未推送、合并或部署，请你决定。运行目录已保留（{kept}，详见 autopilot status）。"),
    ),
    "triage_decision": (
        (re.compile(r"^(?P<reason>.+?) Run (?P<run>\S+); the autopilot does not try again by itself\. Add what is missing "
                    r"with (?P<cmd>`[^`]*`) to allow one more attempt, or record a reproduction yourself with `work-item repro`\.$", re.S),
         "{reason} 任务 {run}；自动流程不会自己再试。补充缺少的信息后可再试一次（{cmd}），也可以自己用 `work-item repro` 记录复现。"),
    ),
}
_GATE_HEADERS = {
    "The host denied these requests and the run must not route around them:": "宿主拒绝了这些请求，任务不得绕过：",
}
_SUMMARY_HEADER = ("Denied requests that could not be classified. Each stays on its run record. To see whether "
                   "a pattern can be allowed or avoided, use the auditing-permission-prompts skill.")
_SUMMARY_LINE = re.compile(r"^- (?P<day>\S+) run (?P<run>.+?) x(?P<n>\d+): (?P<tool>.+?)(?P<parts>(?:, (?:command prefix|path class|kind) \S+)*)$")
_SUMMARY_MORE = re.compile(r"^- \.\.\. (?P<n>\d+) more group\(s\) not listed; each is on its run record$")
_GATE_LINE = re.compile(r"^- (?P<tool>.+?) \(class (?P<cls>[^,]+), source (?P<src>[^)]*)\)(?:: (?P<parts>.*))?$")


def _reason_groups(groups: dict[str, Any]) -> dict[str, Any]:
    """Adds `why` (title) and `because` (body) for a captured reason code."""
    code = groups.get("code")
    if code is None:
        return groups
    label = REASON_LABEL.get(code)
    if label == "":
        return {**groups, "why": "", "because": ""}
    return {**groups, "why": f"：{label}" if label else f"（{code}）",
            "because": f"（{label}，{code}）" if label else f"（{code}）"}


def _translate_parts(parts: str) -> str:
    return (parts.replace("command prefix ", "命令前缀 ").replace("path class ", "路径类别 ")
            .replace("kind ", "类型 "))


def _translate_summary_body(body: str) -> str | None:
    lines = body.split("\n")
    if lines[0] != _SUMMARY_HEADER:
        return None
    out = ["无法归类的被拒请求。每条仍记在对应任务上。想知道哪些模式可以放行或避免，请用 auditing-permission-prompts 技能。"]
    for line in lines[1:]:
        m = _SUMMARY_LINE.match(line)
        if m:
            out.append(f"- {m['day']} 任务 {m['run']} ×{m['n']}：{m['tool']}" + _translate_parts(m["parts"]).replace(", ", "，"))
            continue
        m = _SUMMARY_MORE.match(line)
        if not m:
            return None
        out.append(f"- …另有 {m['n']} 组未列出，各自记在任务上")
    return "\n".join(out)


def _translate_gate_body(body: str) -> str | None:
    lines = body.split("\n")
    if lines[0] not in _GATE_HEADERS:
        return None
    out = [_GATE_HEADERS[lines[0]]]
    for line in lines[1:]:
        m = _GATE_LINE.match(line)
        if not m:
            return None
        text = f"- {m['tool']}（类别 {m['cls']}，来源 {m['src']}）"
        if m["parts"]:
            text += "：" + _translate_parts(m["parts"])
        out.append(text)
    return "\n".join(out)


_UNSAVED = re.compile(r"^(?P<c>\d+) commit\(s\) not in the repository, (?P<f>\d+) uncommitted or untracked file\(s\)$")


def _translate_unsaved(state: str) -> str:
    m = _UNSAVED.match(state)
    if m:
        return f"{m['c']} 个提交尚未进入仓库，{m['f']} 个未提交或未跟踪的文件"
    return "无法读取目录，未知" if state.startswith("unknown") else state


def _translate_reason(reason: str) -> str:
    for pattern, template in _REPRO_REASONS:
        m = pattern.match(reason)
        if m:
            groups = m.groupdict()
            label = REASON_LABEL.get(groups.get("code")) or _REPRO_LABEL.get(groups.get("code"))
            if label:
                groups["code"] = f"{label}，{groups['code']}"
            return template.format(**groups) + (f"它报告：{groups['ev']}" if groups.get("ev") else "")
    return reason


_CODE = re.compile(r"^Run .+? is `manual`: (?P<code>.+?)\. It will not be resumed automatically\.")


def _plain(value: Any) -> Any:
    """Text a run wrote, without the characters that make a link, an image or a code span in a card."""
    if isinstance(value, str):
        return value.replace(WITHHELD, "（这里可能含有凭据，没有发送；在主机上用 hitl show 可以看到脱敏后的内容）").replace("`", "'").replace("](", "] (")
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return [_plain(v) for v in value] if isinstance(value, list) else value


def _outcome_text(item: dict[str, Any], details: str) -> str:
    """What a stopped run says about itself and asks (`outcome`, see run_outcome.py), in the run's own words
    under Chinese labels."""
    o = _plain(item["outcome"])
    m = _CODE.match(details)
    parts = []
    if m and (m["code"] != o.get("outcome") or not o.get("summary")):
        parts.append((REASON_LABEL.get(m["code"]) or f"任务停止了（{m['code']}）") + "。")
    if o.get("summary"):
        parts.append(o["summary"])
    error = o.get("error")
    if error and m:
        parts.append(f"记录的错误：{error.get('message') or error.get('code')}"
                     + ("\n这是配置问题，改好配置之前重试也会同样失败。" if error.get("configuration") else ""))
    needs = o.get("needs") or []
    if needs:
        rows = []
        for n in needs:
            rows.append(f"{n['id']}.（{NEED_LABEL.get(n['kind'], n['kind'])}）{n['question']}"
                        + (f"\n原因：{n['why']}" if n.get("why") else "")
                        + (f"\n选项：{' / '.join(n['options'])}" if n.get("options") else "")
                        + (f"\n建议：{n['recommended']}" if n.get("recommended") else ""))
        parts.append("需要你回答：\n" + "\n".join(rows))
    if TEXT_CHOICE in (item.get("choices") or []):
        what = "你对每个问题的回答" if needs else "你要告诉它的话"
        parts.append(f"回复「/answer {item['id']} {TEXT_CHOICE} {what}」，任务就会接着做。")
    if "Your earlier answer is kept;" in item["body"]:
        parts.append("你之前的回答已保存，任务可能还没有收到。原因解决后，运行 run retry 会把它一起送过去。")
    if o.get("evidence"):
        parts.append(f"依据：{o['evidence']}")
    for head, lines in (("已完成：", o.get("done")), ("还没做：", o.get("left"))):
        if lines:
            parts.append(head + "\n" + "\n".join(f"- {x}" for x in lines))
    if o.get("message"):
        parts.append(f"任务没有留下结构化的结果。它的最后一条消息：\n{o['message']}")
    return "\n\n".join(parts)


def _body_text(item: dict[str, Any]) -> str:
    body = str(item.get("body") or "").strip()
    if item.get("outcome"):
        details = body.rpartition(DETAILS)[2]  # without the separator the whole body is the mechanics
        lead = _outcome_text(item, details)
        tail = _body_text({**item, "outcome": None, "body": details})
        room = BODY_MAX - len(tail) - 2
        return f"{_clamp(lead, room)}\n\n{tail}" if lead else tail
    kind = item.get("hitl_type") or ""
    if kind == "permission_admin":
        gate = _translate_gate_body(body) or _translate_summary_body(body)
        if gate is not None:
            return gate
    for pattern, template in BODY_TEMPLATES.get(kind, ()):
        m = pattern.match(body)
        if m:
            groups = m.groupdict()
            if "reason" in groups:
                groups["reason"] = _translate_reason(groups["reason"])
            if "state" in groups:
                groups["state"] = _translate_unsaved(groups["state"])
                groups["ign"] = f"已忽略的顶层路径：{groups['ign']}。" if groups.get("ign") else ""
            if "cont" in groups:
                groups["cont"] = "回答问题后，任务会在原目录里继续，不删任何东西。" if groups.get("cont") else ""
            return template.format(**_reason_groups(groups))
    return body


def _strip_headings(body: str) -> str:
    """Remove `#` heading marks outside ``` fences (dws rejects them); fenced code stays untouched."""
    lines, in_code = [], False
    for line in body.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _FENCE.match(line):
            in_code = not in_code
        elif not in_code:
            while _HEADING.match(line):
                line = _HEADING_MARK.sub("", line, count=1)
        lines.append(line)
    return "\n".join(lines).strip()


def _clamp(text: Any, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[:max(limit - 1, 0)] + "…"


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _title(item: dict[str, Any]) -> str:
    title = _one_line(item.get("title"))
    for pattern, template in TITLE_TEMPLATES.get(item.get("hitl_type") or "", ()):
        m = pattern.match(title)
        if m:
            title = template.format(**_reason_groups(m.groupdict()))
            break
    title = title.rstrip("。").strip()
    return _clamp(title or "待处理事项", SUMMARY_MAX)


def _answer_hint(item: dict[str, Any]) -> str:
    what = "选项" if item.get("choices") else "你的回答"
    return _clamp(f"也可以回复「{item['id']} {what}」", HINT_MAX)


def _choice_action(item: dict[str, Any], choice: str) -> dict[str, Any] | None:
    shown = _one_line(choice)
    if not shown:
        return None
    recommended = choice == item.get("recommended")
    label = CHOICE_LABEL.get(choice, shown)
    label = _clamp(label, LABEL_MAX - 4) + "（建议）" if recommended else _clamp(label, LABEL_MAX)
    return {
        "label": label, "event": "hitl_answer",
        "context": {"hitl_id": item["id"], "choice": _clamp(choice, CONTEXT_VALUE_MAX)},
        "style": "primary" if recommended else "default",
        "text": _clamp(f"/answer {item['id']} {shown}", ACTION_TEXT_MAX),
    }


def _choice_actions(item: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """Up to six buttons (the recommended choice always among them) and the choices left without one."""
    pairs = [(c, a) for c in item.get("choices") or [] if c != TEXT_CHOICE and (a := _choice_action(item, c))]
    keep = list(range(len(pairs)))[:ACTIONS_MAX]
    rec = next((i for i, (c, _a) in enumerate(pairs) if c == item.get("recommended")), None)
    if rec is not None and rec not in keep:
        keep[-1] = rec
        keep.sort()
    hidden = [_one_line(c) for i, (c, _a) in enumerate(pairs) if i not in keep]
    return [pairs[i][1] for i in keep], hidden


def _quick_actions(item: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """A quick reply is a `reply` action: tapping it sends its text to the bot like a typed message.

    Replies that get no button (more than six, or a text that does not fit) come back as texts, which
    `item_card` lists in the body so the owner can still type them.
    """
    actions, hidden = [], []
    for q in item.get("quick_replies") or []:
        text = _one_line(q.get("text"))
        if not text:
            continue
        if len(actions) >= ACTIONS_MAX or len(text) > CONTEXT_VALUE_MAX:
            hidden.append(text)
            continue
        label = _clamp(_one_line(q.get("label")) or text, LABEL_MAX)
        actions.append({"label": label, "event": "reply", "context": {"text": text}, "style": "default",
                        "text": text})
    return actions, hidden


def item_card(item: dict[str, Any]) -> dict[str, Any]:
    """The card spec for one HITL item (pure; every field is clamped to the contract limits)."""
    spec: dict[str, Any] = {"v": SPEC_VERSION}
    category = CATEGORY.get(item.get("hitl_type") or "")
    if category:
        spec["category"] = category
    spec["summary"] = _title(item)
    if item.get("quick_replies"):
        actions, hidden = _quick_actions(item)
        hidden_line = "也可以直接回复：" + "；".join(f"「{t}」" for t in hidden) if hidden else ""
    else:
        actions, hidden = _choice_actions(item)
        hidden_line = "全部选项：" + "、".join(_one_line(c) for c in item.get("choices") or []) if hidden else ""
    body = _strip_headings(_body_text(item))
    if hidden_line:
        body = f"{body}\n\n{hidden_line}" if body else hidden_line
    if body:
        spec["body"] = _clamp(body, BODY_MAX)
    if item.get("deadline") and _one_line(item["deadline"]):
        spec["facts"] = [{"key": "截止", "value": _clamp(_one_line(item["deadline"]), FACT_VALUE_MAX)}]
    if actions:
        spec["actions"] = actions
    if not item.get("quick_replies"):
        spec["footer"] = {"hint": _answer_hint(item)}
    return spec


def item_text(item: dict[str, Any]) -> str:
    """Plain Chinese text of the item, for when dws rejects the card spec (sent as a normal message)."""
    spec = item_card(item)
    lines = [f"【{spec['category']}】{spec['summary']}" if spec.get("category") else spec["summary"]]
    if spec.get("body"):
        lines.append(spec["body"])
    for fact in spec.get("facts", []):
        lines.append(f"{fact['key']}：{fact['value']}")
    for a in spec.get("actions", []):
        lines.append(f"- {a['label']}：回复「{a['text']}」")
    if item.get("choices") and not item.get("quick_replies"):
        lines.append(f"回复「{item['id']} 选项」作答")
    elif not item.get("quick_replies"):
        lines.append(f"回复「{item['id']} 你的回答」作答")
    return "\n".join(lines)
