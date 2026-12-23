# macos

Adapter for the macOS platform: machine-state readings and unattended-run plumbing for autopilot (see [docs/design/autopilot-and-hitl-loop.md](../../docs/design/autopilot-and-hitl-loop.md)). Standard library only; nothing is written into host locations unless explicitly opted in.

| Port | What it does |
| --- | --- |
| [`admission/`](admission/reader.py) | `read()` for `core/workflow/admission.py`: free and total disk (`statvfs`), compressed memory (`vm_stat`), RAM and swap in use (`sysctl hw.memsize`, `vm.swapusage`), memory pressure (`kern.memorystatus_vm_pressure_level`: 1 normal, 2 warning, 4 critical). A failed sub-read gives `None` for that key. The reader module also offers `boot_time()` (`sysctl kern.bootsessionuuid`, the boot identity), which core's liveness check loads by path. |
| [`notify/`](notify/outlet.py) | Desktop notification outlet via `osascript`. |
| [`trigger/`](trigger/launchd.plist.template) | launchd job template (`QueueDirectories` on the wake dir, `StartInterval` 300, `AbandonProcessGroup`) printed by `delivery.py autopilot trigger --print`, plus [`trigger/manager.py`](trigger/manager.py) for opt-in managed lifecycle (`--install`, `--status`, `--uninstall`), `loome doctor` orphan/stale checks, and `loome uninstall --user` cleanup (`launchctl bootout` + removing `~/Library/LaunchAgents/com.loome.*.plist` without ever touching non-loome plists). Core uses the single installed `adapters/*/trigger/*.template` (`LOOME_AUTOPILOT_TRIGGER` overrides) and `adapters/*/trigger/manager.py`. |
| [`queue/`](queue/pueue_runner.py) | Background execution QoS (`/usr/sbin/taskpolicy -b`, opt-out via `LOOME_NO_TASKPOLICY=1`), serialized heavy-check queue via `pueue` group `tests` (with direct `flock` fallback when `pueued` is unreachable or `LOOME_NO_PUEUE=1`), and process-group orphan reaping (`SIGTERM` → grace → `SIGKILL`). Core loads `adapters/*/queue/*.py` (override: `LOOME_EXEC_QUEUE_RUNNER`). |
| [`sysmon/`](sysmon/collector.py) | Pluggable zero-daemon system resource monitor (`plugin.json`, `config.schema.json`). Reuses `admission/reader.py`, samples `top`/`ioreg`/`ps` on tick or lazily on `delivery.py metrics` / Workbench polls, retains rolling samples in `<state-root>/telemetry/sysmon-samples.jsonl`, attributes processes to active loome run trees, agent hosts, external interferers (e.g. `mds_stores`), and orphans, and emits cooldown-gated `sysmon_anomaly` signals for `bucket=telemetry`. Override with `LOOME_SYSMON_PLUGIN`. |

The reader also offers `process_rss(pids)` (resident bytes of each pid's process tree and group, from one `ps -A -o pid=,ppid=,pgid=,rss=`), which core's auto slot sizing uses to measure run memory; core works without it.

Core loads the reader by path: the one installed `adapters/*/admission/reader.py`, or the file named by `LOOME_ADMISSION_READER`.
