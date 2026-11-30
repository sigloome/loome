# Decisions: Bot and channels

Part of the [decision record](../decisions.md), which states how decisions are recorded and indexes every section. Newest first.

## 2026-11-30 (bot deployment with common project configs and Docker cloud-setup verification)

Labels: type=product, scope=loome

- **Deploy the bot with the common project configs enabled now.** The live DingTalk bot loads the project's shared `.loome/config/` (`rules.md`, `doc-budget.conf`, `project.json`, and `connectors.json` fallback) together with the isolated `bot` loome install, and any mismatches or gaps found in the current project configs (such as missing secrets in `~/.loome/secrets.env` or legacy intake tooling) are reported back for follow-up updates rather than silently skipped or breaking live runs.
- **Verify `install/cloud-setup.sh` in a plain Docker container first.** Before testing against a hosted cloud runner, validate `install/cloud-setup.sh` end-to-end inside a plain local Docker container (which caught and verified fixes for `init --env cloud` without `--person` and without git user identity configured).

### 用户原话

> you may ask claude for the bot deployment, you can deploy it, but the bot should contain the common project configs now ( tell me if there's something wrong with it, we can update then),  install/cloud-setup.sh may be checked with a plain docker first

## 2026-11-28 (the bot is a channel, a workflow and an environment)

Labels: type=product, scope=loome

Background: workspace `local/research/harness-agnostic-core/B2-bot-as-channel.md`.

- **A bot is three things combined, not a delivery specialization.**
  - A **channel**: a connector that receives and sends messages, such as DingTalk.
  - A **workflow** defined in loome core: receive → authorize → route → prepare worktree → run the agent → polish → sanitize → send → record. The agent (Claude Code or Codex) runs through the host adapters' headless-runner port. Step state lives in a run store in the active install's `local/` (SQLite), so failures can be retried and diagnosed.
  - An **environment profile**: sandbox, permissions, connectors, skills, which channels are attached and who may trigger them.

  The "bot harness" profile is dropped from `profiles/`; this replaces that part of the 2026-11-25 "three specializations" decision. Talking to the outside is an ability any environment can attach (local, cloud, bot host). Whether an environment may do so is set by its own profile, not by the bot. 〔Agent's reading of "where the bot I can't decide it".〕
- **A bot run's agent works as it does when used directly.** Every mode gets the Skill tool, limited to the skills its environment profile and the caller's mode allow (for example, `ro` allows only read-only skills). Skill versions stay pinned at deploy time. This replaces "only remote dev runs load skills, from a hard-coded list".
- **humanizer is a loome skill.** It goes in `practices/humanizer-zh/` with its upstream source tagged, and is used both by the person and by the bot environment. The DingTalk channel's outbound workflow invokes it as an explicit step (`/humanizer-zh <draft>`) before sanitizing and sending. It stays `disable-model-invocation: true`, so it never fires on its own in ordinary sessions. Tested on Claude Code 2.1.332 headless: a manual-only skill runs when invoked by slash name, and the model cannot trigger it unprompted. The Codex equivalent is not tested. This supersedes the "not decided yet" humanizer item in the section below.
- **The owner's personal skills (env repo, pinned to a commit) load only in runs the owner triggers.** Runs triggered by others, including group chats, use only loome and project skills.
- **Folder direction** 〔Agent's proposal, accepted as a whole; details may change during the split〕:
  - `core/` gains channel, runner and connector-proxy ports, the request workflow, the run-store schema and environment-profile defaults (`core/environments/`).
  - `adapters/claude-code/` and `adapters/codex/` gain a `runner/` port.
  - New adapters: `adapters/dingtalk/` (channel, outbound steps, chat collector), `adapters/figma/`, a macOS sandbox adapter and a remote-execution adapter.
  - What remains of workspace `modules/bot-harness/` (botctl, deploy, access-data schema) is the bot deployment, which moves to its own repo as already decided.

### 用户原话

The user replied to the redesign proposal's three decisions (drop the bot-harness profile; skills in every bot mode with humanizer as an explicit outbound step; owner's personal skills only in owner-triggered runs):

> Accept all three

The replies that led to the proposal are quoted in full in B2-bot-as-channel.md §6. The central ones:

> I think a bot should have some skills and connectors that actually run it, just like a workflow.
>
> We define the workflow in the harness, but to run it, we still need other tools like an agent (such as Cloud Code or Codex, which we already have in the adapters) to read and write data. Additionally, to handle failures, we might need a database. I think that makes sense.

> Actually, I think we have made it wrong here. The humanizer should be a skill which should be in the bot environment, and I don't think bots don't need skills. We shall let it use the skills, or if it can't, that's something wrong

> I don't know what we should design for it. But I believe that the bot is just an interface that connects to the agent, and the agent should be able to work as when we use agents directly. But it's just communicating with bots, so I think there is something wrong.

## 2026-11-27 (feedback loop and the bot)

Labels: type=product, scope=loome

- Feedback is collected automatically (tool errors, useless permission requests, errors of the bot and other components): a kind of problem enters intake only after it accumulates past a threshold, with no separate entity. Problems with loome itself also stay in local records. Before any data leaves the machine, a draft is generated and confirmed by a person. Design in the workspace's `local/research/harness-agnostic-core/F-feedback-loop.md`.
- The bot is also a loome environment, with its own bot environment manifest; the bot's skills and MCP are managed by loome. Whether the manifest is pinned at deploy is to be confirmed. 〔Confirmed 2026-11-28: the user answered "Yes" — the bot manifest is pinned at deploy time; see [codex-and-hosts.md](codex-and-hosts.md#2026-11-28-codex-hook-trust-bot-manifest-pin-branch-merging).〕 Discussion in the workspace's `local/research/harness-agnostic-core/B-bot-skill-trust.md`.
