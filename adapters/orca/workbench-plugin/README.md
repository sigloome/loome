# loome Workbench (`orca-loome-workbench`)

Orca `trusted-worker` plugin providing a live loome delivery cockpit in Orca's sidebar and status bar. `src/wb/` is the canonical tracked source for the plugin's bundled workbench pages and assets.

## Features

- **Status bar item (`loome-status`)**: Live counts (`loome: N 待决策 · N 运行中` or `loome: idle`) updated by `src/worker.ts`; clicking runs `open-workbench` to open the sidebar panel.
- **Workbench views (`src/wb/`)**: 3-tab navigation — `overview.html` (大盘), `decide.html` (待决策, panel entry), and `work-items.html` (工作项, converging list, card, and embedded `graph.html` views using vendored `./vendor/cytoscape.min.js`) — wired through `wb-bridge.js` over `wb.fetch`.
- **Portable server discovery**: `worker.ts` probes `LOOME_WB_URL` (default `http://127.0.0.1:4176`) and, when needed, starts `serve.py` resolved from `LOOME_WB_SERVE_PY`, else `$LOOME_WORKSPACE/local/workbench-proto/serve.py`, else `$HOME/code/loome-workspace/local/workbench-proto/serve.py`.

## Load in Orca

```sh
orca plugin dev load <path-to-loome>/adapters/orca/workbench-plugin
```

## Validate & Test

```sh
orca plugin types .
orca plugin validate . --json
orca plugin test . --json
orca plugin check . --json
```

Set `LOOME_WB_SITE=/path/to/site/wb` when running `orca plugin test . --json` if you also want to verify byte-identity against an external served `wb` directory.
