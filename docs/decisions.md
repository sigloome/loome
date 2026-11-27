# 决定记录

只记录已确认的决定，最新的在前。调研过程和备选方案保存在发起调研的工作区，不放在这里。

## 2026-11-27（安装与体检）

- 安装命令为 `python3 install/loome.py install --target <仓库根>`，只能从源码仓库运行；体检用安装后的副本 `python3 .loome/install/loome.py doctor`。只用 Python 标准库。
- 安装账本放 `.loome/install-ledger.json`，随安装结果入库（不放 `.loome/local/`）：别的 clone 升级时要靠它判断文件归属。账本只含源码提交号和目标状态，不含时间戳和本机绝对路径，同一源码重装时字节不变。
- 指针由适配器包根目录或 `core/formats/<格式>/` 下的 `pointers.json` 声明；`install/` 只实现通用的几类记录：`symlink`（由 `skill-links` 展开）、`json-list-item`、`git-config`、`gitignore-line`。`pointers.json` 是安装元数据，不算端口。
- `install/` 可以假定目标是 git 仓库（检查忽略规则、写 `.gitignore`）；git hook 和 `core.hooksPath` 归 `adapters/git/`。
- skill 以“每个 skill 一条软链”的方式放进 `.agents/skills/<name>`、`.claude/skills/<name>`，不整体链接目录，宿主目录里原有的 skill 不受影响。skill 名在所有分组间必须唯一。
- 冲突默认整体阻断、不做任何改动（退出码 1）；`--skip-conflicts` 应用其余部分，冲突项原样保留并列出（退出码 3）。已存在但内容不同的宿主位置（指向别处的软链、别的 `core.hooksPath`、`.git/hooks` 里已有的 hook）也算冲突。
- 指针记录带 `written`，卸载只撤销 loome 自己写入的；安装前就已满足的条目保留。
- 用户所有的文件来自 `install/templates/`，目前只有 `.loome/config/loome.json`（`state_root`，默认 null）。
- 卸载已实现：保留 `.loome/config/`、`.loome/local/`；`.loome/local/` 还在时保留它的忽略规则。
- 提交前检查：`adapters/git/hooks/pre-commit` 运行 doctor，有问题时阻止提交。
- 本仓库自安装写出的宿主指针（`.agents/skills/loome-*`、`.claude/skills/loome-*`、`.claude/settings.json`）和 `.loome/` 一样被忽略。以后本仓库需要入库的 Claude 设置时再改。

## 2026-11-27

- 适配器按工具分包，包内按端口分子目录。多个工具共用的格式（如 `.agents/skills`、Claude 式 hook JSON）放 `core/formats/`；涉及两个工具的代码归持有凭据或策略的一方，另一方只经核心契约提供数据；适配器包之间不互相 import；同一端口的通用逻辑（访问控制、外部写入确认等）放核心。
- 源码分组：`core/`、`profiles/`、`practices/`、`install/`（原称 lifecycle）、`adapters/`，外加不安装的 `dev/`；不设 `tools` 组。
- 配置分两处：机器读取的配置放 `.loome/config/`，在安装账本里登记为用户所有，卸载时保留；给人读的项目文档留在 `project/`。
- K 的附带问题按建议：bot 服务以后拆成独立仓库；工时拆成核心端口加 TAPD 适配器；引入的第三方实践单独标注来源。
- 工作项标准状态集：draft → ready → in_progress → verifying → released → done，另有 cancelled；blocked 是标记，不是状态。补充字段：`resolution`（完成、不做、重复、无法复现等）、`duplicate_of`、`blocked_reason`、verifying 的子阶段（测试中、测完待发版）。每个项目在配置里指定哪个平台状态算已上线；没有发布环节的项目可跳过 released。依据是 TAPD、Linear、Jira 的对照。
- 核心包含收件（intake）环节，用来记录内外部提出的需求、Bug 等，再决定是否做。收件条目是独立实体，不是工作项的初始状态，只存本机。
  - 状态：new / needs_info / accepted / deferred / declined / duplicate / linked。needs_info 记等谁、何时复查；deferred 记复查时间。
  - 拒绝和标重复由人决定，必须写理由，不要求先转 deferred。
  - duplicate 可指向另一条收件或既有工作项，被合并条目的来源和附件转到保留的一方。
  - 开工时新建工作项（初始 ready；还要补需求文档的为 draft），或关联既有工作项。两边都记：收件写 `work_item`，工作项写 `sources[]`。
  - 平台有收件箱状态（如 Linear Triage）时，适配器可以把收件条目镜像过去，核心模型不依赖它。

## 2026-11-26

- 远程仓库：自建 GitLab 和 GitHub 都要，先建 GitHub。
- 交付核心先沿用 `delivery-workflow` 这个名字。
- 特化只能比基础更严，不能放宽基础要求。
- 分类登记写在术语表里另开的一节；出现 2 个共同实例就提取公共父类。
- 工作项内部 ID 的格式为 `wi-<ulid>`。现有按 TAPD ID 命名的需求目录保留原名，另加别名索引。
- hook 事件名沿用 Spec Kit 的 6 个通用事件（session_start、pre_tool_use、post_tool_use、user_prompt_submit、stop、session_end），再由各宿主适配器映射到自己的事件名。
- 适配器先手写；同类适配器有 2 个以上、重复明显了，再考虑生成。
- 会话内直接提问算作人机交互端口的第二个真实实现，与钉钉并列。
- 评测先用 promptfoo，不依赖 Docker。第一批落地先做会话账本和提交 trailer。
- 分发仓库的目录叫 `loome/`；安装进目标仓库后，安装目录叫 `.loome/`。
- harness 只在本仓库里开发。使用它的工作仓库在功能开发好后再安装、升级，不兼做开发场所。
- 暂不创建 `~/.loome`。harness 的结果和副作用，除非特别声明或确有必要，都放在所在仓库的 `.loome/` 下。本机状态（记录库、账本、运行记录、本机仓库路径）放在 `.loome/local/`。
- 安装结果是否入库按仓库区分：本仓库自安装的 `.loome/` 被忽略，因为它只是打包结果；工作仓库里的安装结果入库，`.loome/local/` 仍被忽略。本仓库里必要的内容都不能被忽略。
- 升级时不做三方合并。按 hash 或指纹判断文件归属，只改写未被改动过的受管文件；有改动就阻断，或者保留并列出来。不碰旧流程产生的用户内容；布局变更走单独的迁移命令，执行前先备份，并经人工批准。
- 构建产物不入库。
- 多仓库项目的成员仓库可以 clone 在本机任意位置，不用软链。共享的仓库登记入库；各仓库的本机路径单独记一层，放在 `.loome/local/` 下，agent 按登记找到路径。
- 迁移现有工作区时，先设计，再模拟迁移，没有问题后才真实应用。

## 2026-11-25

- harness 是独立仓库，安装方式为“复制进目标仓库并提交”。宿主插件形式的分发以后再补。
- 命名为 loome：点目录 `.loome/`、命令行 `loome`、环境变量前缀 `LOOME_`。PyPI 上的 `loome` 已被占用，发包时另取包名；正式公开前先查商标。
- 宿主目录里只放指针；`AGENTS.md` 受管区块为可选项，在 init 和 doctor 时询问。
- hook 以 Claude Code 为主，其他宿主为辅。强制检查的底线放在提交前检查和 MR 前的证据检查；agent hook 只负责提前发现问题。
- 核心层是一个通用的交付模型，下面有三个特化：业务软件、agent harness、bot harness。继承只有一层，形式为“基础 + 配置档”。
- 工作项使用内部 ID，平台 ID 只作别名。
- 同时支持单项目和多项目两种模式。跨仓库默认支持；跨项目时记录可以一起查询，但每个工作项只属于一个项目。
