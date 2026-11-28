# dev

loome 自身的开发工具与测试，永远不安装进目标仓库。

放这里：测试（`tests/`）、开发辅助脚本、评测配置（`bench/stubs/`: connector stub fixtures for the benchmark）。

`loome-project.json` is loome's own test config for the delivery workflow (`delivery.tests.loome`): `python3 -B core/delivery-workflow/delivery.py --config dev/loome-project.json test select --repo loome --item <alias>`.

不放这里：任何目标仓库运行时需要的东西（按性质放 `core/`、`profiles/`、`practices/`、`install/`、`adapters/`）。

合并进 `main` 之前运行 `sh dev/check.sh`（完整测试套件，必须 PASS，见根目录 `AGENTS.md`）。

运行测试：

```bash
python3 -m unittest discover -s dev/tests -v
```
