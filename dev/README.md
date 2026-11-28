# dev

loome 自身的开发工具与测试，永远不安装进目标仓库。

放这里：测试（`tests/`）、开发辅助脚本、评测配置（`bench/stubs/`: connector stub fixtures for the benchmark）。

不放这里：任何目标仓库运行时需要的东西（按性质放 `core/`、`profiles/`、`practices/`、`install/`、`adapters/`）。

运行测试：

```bash
python3 -m unittest discover -s dev/tests -v
```
