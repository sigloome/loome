# macos

Adapter for the macOS platform: machine-state readings and unattended-run plumbing for autopilot (see [docs/design/autopilot-and-hitl-loop.md](../../docs/design/autopilot-and-hitl-loop.md)). Standard library only; nothing is written into host locations.

| Port | What it does |
| --- | --- |
| [`admission/`](admission/reader.py) | `read()` for `core/workflow/admission.py`: free and total disk (`statvfs`), compressed memory (`vm_stat`), RAM and swap in use (`sysctl hw.memsize`, `vm.swapusage`), memory pressure (`kern.memorystatus_vm_pressure_level`: 1 normal, 2 warning, 4 critical). A failed sub-read gives `None` for that key. |
| `notify/` | Desktop notification outlet. Phase 1, added by another change. |
| `trigger/` | launchd job template printed for the owner to install. Phase 1, added by another change. |

Core loads the reader by path: the one installed `adapters/*/admission/reader.py`, or the file named by `LOOME_ADMISSION_READER`.
