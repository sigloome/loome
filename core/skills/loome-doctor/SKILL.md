---
name: loome-doctor
description: 检查本仓库的 loome 安装是否完好（受管文件、宿主指针、本机状态目录的忽略规则）。在怀疑 .loome/ 被改动、安装不完整或提交前检查失败时使用。
---

# loome-doctor

在仓库根目录运行：

```bash
python3 .loome/install/loome.py doctor
```

- 退出码 0：安装完好。
- 退出码 1：有问题，逐条列出（缺失、被改动、未登记的文件，失效的指针，`.loome/local/` 未被忽略）。
- 退出码 2：无法检查（不是 git 仓库，或没有安装账本）。

不要直接修改 `.loome/` 下的受管文件。需要改动时，到 loome 源码仓库修改后重新安装。
