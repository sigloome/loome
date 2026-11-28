# loome 开发规则

- 先读 [docs/principles.md](docs/principles.md)（两条核心原则，设计冲突时以它为准）、[README.md](README.md) 和 [docs/decisions.md](docs/decisions.md)。
- 只改源码。`.loome/` 是本仓库的自安装结果，被 Git 忽略；要改它，就改源码后重新安装，不要直接编辑。
- 仓库里不放任何项目数据、凭据、Token、Cookie 或真实用户数据。
- 核心概念层不写具体工具名；工具相关的内容只放在对应的适配器里。
- 新增目录、类型或组件前先做归类检查：已有的分类能否容纳，名字是否与已有的分类重复。
- 代码注释使用英语。文档和 skill 默认用英语写；已有的中文文档不必专门翻译，改到时再换。
- 方案还没定的地方，先在 `docs/decisions.md` 里讨论并记下结论，再建目录或写代码。
- 用户做出或修改决定时，当场写进 `docs/decisions.md`，在该节的“用户原话”里原文照录用户的回复；整理出的决定与原话不符时，以原话为准，修正决定和受影响的文档、skill。
- 推送：`main` 上经过评审的提交自动推送（GitHub 和 GitLab 镜像），不强推；其他分支不推。
- **Development workflow.** loome's own changes follow the [development process](core/skills/following-development-process/SKILL.md) and the [review process](core/skills/reviewing-changes/SKILL.md), within the [change-scope rule](core/rules/change-scope.md).
- **Tests.** New or changed main functions come with tests in `dev/tests/`. A loome work item's tests carry its alias and run through the test workflow with `delivery.py --config dev/loome-project.json test … --repo loome`. Tests use a fake `HOME` (and `CODEX_HOME`) and temporary repos, never the real home directory.
- **Before anything merges into `main`:** rebase the branch onto the current `main` and run `sh dev/check.sh` (the full suite); it must print `PASS`, and skipped tests in its count are named in the merge report. An independent review must also have cleared its must-fix items. Only then fast-forward `main` and push. A failing or skipped check means no merge.
