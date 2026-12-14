# macos

Adapter for the macOS platform: machine-state readings and unattended-run plumbing for autopilot (see [docs/design/autopilot-and-hitl-loop.md](../../docs/design/autopilot-and-hitl-loop.md)). Standard library only; nothing is written into host locations.

| Port | What it does |
| --- | --- |
| [`admission/`](admission/reader.py) | `read()` for `core/workflow/admission.py`: free and total disk (`statvfs`), compressed memory (`vm_stat`), RAM and swap in use (`sysctl hw.memsize`, `vm.swapusage`), memory pressure (`kern.memorystatus_vm_pressure_level`: 1 normal, 2 warning, 4 critical). A failed sub-read gives `None` for that key. The reader module also offers `boot_time()` (`sysctl kern.bootsessionuuid`, the boot identity), which core's liveness check loads by path. |
| `notify/` | Desktop notification outlet. Phase 1, added by another change. |
| [`trigger/`](trigger/launchd.plist.template) | launchd job template (`QueueDirectories` on the wake dir, `StartInterval` 300, `AbandonProcessGroup`) printed by `delivery.py autopilot trigger --print` for the owner to install; loome never installs it. Core uses the single installed `adapters/*/trigger/*.template`, or `LOOME_AUTOPILOT_TRIGGER`. |

The reader also offers `process_rss(pids)` (resident bytes of each pid's process tree and group, from one `ps -A -o pid=,ppid=,pgid=,rss=`), which core's auto slot sizing uses to measure run memory; core works without it.

Core loads the reader by path: the one installed `adapters/*/admission/reader.py`, or the file named by `LOOME_ADMISSION_READER`.
