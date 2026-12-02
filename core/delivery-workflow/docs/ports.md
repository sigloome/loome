# Dev server ports and leases

Several sessions, and several business repos of one project, run dev servers on the same machine. Their default ports collide (two web projects that both default to 8080), and some ports are fixed elsewhere (a shell page that embeds another app from a hard-coded `:8080`, a dev proxy that forwards a path to a hard-coded `:8081`). The project declares which ports each of its dev servers may use; `delivery.py ports` checks before a server starts; leases guard the servers that may run only once per machine.

## Declaring ports

In the project config (`.loome/config/project.json`), `delivery.ports.services` maps a service name to:

| Key | Meaning |
| --- | --- |
| `ports` | the ports this service may use, in order of preference; required |
| `singleton` | `true` for a service that runs once per machine (its port is fixed elsewhere, or a device or another app points at it): exactly one port, guarded by a lease |
| `lease` | a singleton's lease name; default `port-<service>` |
| `command` | the words that start it, run in the current directory; `{port}` is the chosen port |
| `env` | variables added when it starts; `{port}` likewise |
| `repo` | the logical repo it belongs to, from the project's registry |
| `note` | why the ports are what they are |

`{port:<service>}` in `command` or `env` is another service's port; it must name a singleton, whose port is fixed (for example a proxy target).

**Every port belongs to one service.** A port listed by two services is a config error, so two servers of the project are never told to use the same port. Declare a fixed port that something else depends on as a singleton service of its own, even when loome never starts it (no `command`): that reserves it. A service's default port that clashes with another one's is simply left out of its list, and its `command` passes the chosen port.

Example, in generic names: an app's web server and an admin site both default to 8080, the admin site must keep 8080 because a shell page embeds it from there, and the app's dev proxy forwards `/student` to 8081, which is also the admin site's own default dev port:

```json
{"delivery": {"ports": {"services": {
  "admin-web": {"repo": "admin", "ports": [8080], "singleton": true,
                "command": ["npm", "run", "dev", "--", "--port", "{port}"],
                "note": "the shell page embeds http://localhost:8080"},
  "app-proxy-target": {"repo": "app", "ports": [8081], "singleton": true,
                       "note": "the app's dev proxy forwards /student to :8081"},
  "app-web": {"repo": "app", "ports": [8090, 8091, 8092],
              "command": ["npm", "run", "start:web", "--", "--port", "{port}"]}
}}}}
```

The admin site's default 8081 is never used, because its command passes `--port 8080`; the app's web server never takes 8080, because 8080 belongs to `admin-web`.

## Before a dev server starts

```bash
python3 -B <loome>/core/delivery-workflow/delivery.py ports list
python3 -B <loome>/core/delivery-workflow/delivery.py ports preflight <service> [--holder <session>]
python3 -B <loome>/core/delivery-workflow/delivery.py ports run <service> [--holder <session>]
```

- `list` validates the declaration and shows each service's ports and which are in use now.
- `preflight` returns the first free port of the service, with its command and env filled in, and the `url`. It writes nothing but the lock file of an existing lease directory, which taking its lock creates when missing.
- `run` does the same and then replaces itself with the service's command; the preflight result goes to stderr, since the server owns stdout. For a singleton it also needs the caller (`--holder`) to hold the service's live lease, so two sessions cannot both pass the check and start it: `lease acquire port-<service> --holder <you> --task <task> --ttl <minutes it will run>` first. A host's launch configuration should start dev servers through `ports run`, so the check cannot be skipped.

Both refuse with the codes below; `lease_held` and `lease_needed` exit 3 (conflict, like `lease` busy), the others 1:
- `port_busy`: every port of the service is in use. For a singleton this usually means it is already running: use the running one at its URL; never start a second copy (a second copy can clear the first one's caches before it fails on the port).
- `lease_held`: the singleton's lease is held by another session (or by `user` during a person's manual test). Do not start, stop or restart it; ask the holder or wait.
- `lease_needed` (`run` only): take the singleton's lease first.
- `probe_denied`: this process may not check the port (a sandbox that forbids loopback connections). It is never read as free: run the preflight where it may connect to loopback ports.

"In use" means something accepts connections on the port on the IPv4 or IPv6 loopback, or binding it is refused as "address in use". "Free" means connections were refused and the port could be bound. Anything else (a sandbox that forbids the connect or the bind) is "unknown", reported as `in_use: null` by `list` and refused by the preflight.

## Leases

```bash
python3 -B <loome>/core/delivery-workflow/delivery.py lease acquire <resource> --holder <session> --task <task> [--ttl 30] [--max-hold 60] [--restore "<how to restore it>"]
python3 -B <loome>/core/delivery-workflow/delivery.py lease renew|release|check|status <resource> --holder <session>
python3 -B <loome>/core/delivery-workflow/delivery.py lease release-all --holder <session>
python3 -B <loome>/core/delivery-workflow/delivery.py lease preempt <resource> --holder <session> --task <task> --confirmed-by-user
python3 -B <loome>/core/delivery-workflow/delivery.py lease migrate --from <old lease dir> [--confirmed-by-user]
```

A lease is advisory: it is how sessions agree who may change a shared resource, such as stopping or restarting a singleton dev server, a run slot, a shared test device or a test environment. Waiters queue in order (re-queued holders first, then `urgent` before `normal`, then first come) and must retry `acquire` at least every 30 minutes or drop out; an expired lease goes to the head of the queue. Renewing past `--max-hold` is refused while others wait. Preempting needs `urgent`, the user's confirmation, a holder past its first 10 minutes and a grace period. A person holding a resource by hand is recorded as `--holder user`.

The lease directory is `--lease-dir`, then `$LEASE_DIR`, then `<state-root>/runtime/leases`. `--holder` defaults to `$LEASE_HOLDER` for `ports`. Every command prints the usual envelope; `busy` (exit 3, like other conflicts) means held, queued or not permitted; bad usage exits 2 and other errors 1. A caller that guards a resource tests for exit 3.

## Checks

| ID | Passes when | When | Level |
| --- | --- | --- | --- |
| PT-01 | every dev server the agent starts for the project is declared in `delivery.ports` and started through `ports run`, or after a `ports preflight` that passed, on the port it returned | starting a dev server | must |
| PT-02 | a port something else depends on (an iframe, a proxy target, a device's `adb reverse`) is declared as a singleton service | declaring ports | must |
| PT-03 | before starting, stopping or restarting a singleton, the agent holds its lease | starting or changing a singleton | must |
| PT-04 | on `port_busy` for a singleton, the agent uses the running server instead of starting another | preflight refused | must |

## Migrating a project's own slot and lease tools

A project that already runs its own tools (run slots that start a set of services with ports `base + slot × stride + offset`, a lease tool, a commit guard) moves in steps; nothing has to switch at once:

1. Declare the project's dev servers in `delivery.ports`, the fixed ports as singletons. Slot ports may be declared too (one service per slot holding that slot's ports), so no other service takes them.
2. Leases: `delivery.py lease` keeps the same file format (`<resource>.json`, `<resource>.queue.jsonl`, `history.jsonl`). Point both tools at one directory (`LEASE_DIR`) while the project's own copy is still in use, and replace its calls with `delivery.py lease` as they are next touched; then retire the copy. `lease migrate --from <old dir>` copies the old store's live leases and queue entries into loome's store once (entries already there win, expired ones are skipped, re-running adds nothing); it refuses with exit 3 while an old lease is still held (one already copied here, same holder and start time, does not count) unless `--confirmed-by-user`. Run it after the project's own copy is reduced to a stub (so nothing writes the old store any more), then once for the leases left; `doctor` warns while the old store still holds live leases or a non-stub copy remains. Old copies exited 2 for busy; callers must switch to 3.
3. The slot runner (starting and stopping a whole slot under a process supervisor) and the commit guard stay project tools; they are not part of this.
