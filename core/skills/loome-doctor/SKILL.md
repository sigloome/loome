---
name: loome-doctor
description: 检查当前使用的 loome 安装是否完好（受管文件、宿主指针、本机状态目录的忽略规则）。在怀疑 loome 安装被改动、不完整，或提交前检查失败时使用。
---

# loome-doctor

仓库里有仓库级安装（`.loome/install-ledger.json` 存在）时，在仓库内运行：

```bash
python3 .loome/install/loome.py doctor
```

否则检查用户级安装：

```bash
python3 ~/.loome/install/loome.py doctor
```

- 退出码 0：安装完好。
- 退出码 1：有问题，逐条列出（缺失、被改动、未登记的文件，缺失或过期的指针，`.loome/local/` 未被忽略）。
- 退出码 2：无法检查（没有安装账本等）。

不要直接修改安装目录下的受管文件。需要改动时，到 loome 源码仓库修改后重新安装。
