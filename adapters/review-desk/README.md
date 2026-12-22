# review-desk

Project-neutral loome plugin providing the interactive PRD-to-prototype review shell, cross-origin overlay badge protocol, Markdown spec builder, anchor sync scanner, offline Markdown reader, and prototype decision bridge.

## Contents

| Path | Purpose |
| --- | --- |
| `plugin.json` | Loome plugin manifest (`id: "review-desk"`, `requires_core: ">=1,<2"`) |
| `config.schema.json` | Configuration schema (`project`, `host`, `port`, `stub_port`, `data_dir`, `surfaces`) |
| `shell/` | Three-column review shell UI (feature tree, live/stub app frame, PRD & decisions rail) |
| `overlay/` | Cross-origin `data-pid` badge & navigation overlay script loaded by local dev apps |
| `stub/` | Self-test stub pages exercising the cross-origin `postMessage` overlay path |
| `data/` | Generic sample surfaces, anchors, attribution, and compiled sample `specs.json` |
| `prd/` | PRD Markdown specification and fictional sample books (`prd/sample/`) |
| `tools/` | Standard-library CLIs: `serve.py`, `build_specs.py`, `check_data.py`, `sync_anchors.py`, `record_decision.py`, `import_sample_specs.py`, `md_reader.py` |
| `tests/` | Unit tests for Python tools and JavaScript shell/overlay logic |

## Configuration

Project-specific settings (loome project slug, real surface URLs, role presets, PRD sources, and synced anchor tables) stay in the consuming workspace, never inside this plugin directory.

Pass project settings via environment variables or CLI flags:

- `REVIEW_DESK_PROJECT` / `--project <slug>`: loome project slug for prototype decision reads and writes (or `review-desk.json` inside `data_dir`).
- `REVIEW_DESK_DATA_DIR` / `--data-dir <path>`: workspace directory containing project `data/` and/or `local/` overrides (`specs.json`, `surfaces.json`, `anchors/*.json`, `attribution.json`).
- `REVIEW_DESK_PORT` (default `4310`) and `REVIEW_DESK_STUB_PORT` (default `4311`): loopback ports for the shell and self-test stub origins.

## Quick start (sample mode)

```bash
python3 adapters/review-desk/tools/build_specs.py
python3 adapters/review-desk/tools/check_data.py
python3 adapters/review-desk/tools/serve.py --host 127.0.0.1 --port 4310 --stub-port 4311
```

Open `http://127.0.0.1:4310/?surfaces=stub` to verify the shell and cross-origin overlay end to end.
