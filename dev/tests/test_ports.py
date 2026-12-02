"""Dev server ports and leases (core/delivery-workflow/docs/ports.md).

Drives `delivery.py ports …` and `delivery.py lease …` through subprocess with a fake HOME,
a temporary project config and lease directory, and real listening sockets on loopback.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLI = REPO / "core" / "delivery-workflow" / "delivery.py"
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

import ports  # noqa: E402


def free_port_or(default: int) -> int:
    try:
        return free_port()
    except PermissionError:
        return default


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PortsCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="loome-ports-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "home").mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if k not in ("LEASE_DIR", "LEASE_HOLDER", "LOOME_PROJECT_CONFIG", "LOOME_STATE_ROOT")}
        self.env.update(HOME=str(self.tmp / "home"), LEASE_DIR=str(self.tmp / "leases"))
        self.config = self.tmp / "project.json"
        self.listeners = []

    def listen(self, port: int, family=socket.AF_INET, host="127.0.0.1") -> None:
        s = socket.socket(family, socket.SOCK_STREAM)
        s.bind((host, port))
        s.listen()
        self.listeners.append(s)
        self.addCleanup(s.close)

    def declare(self, services: dict) -> None:
        self.config.write_text(json.dumps({"delivery": {"project": "demo", "ports": {"services": services}}}))

    def cli(self, *args, expect=0, env=None):
        proc = subprocess.run([sys.executable, "-B", str(CLI), "--config", str(self.config), *args],
                              capture_output=True, text=True, env={**self.env, **(env or {})}, cwd=self.tmp)
        self.assertEqual(proc.returncode, expect, f"{args}: {proc.stdout}\n{proc.stderr}")
        return proc

    def data(self, *args, **kw):
        out = json.loads(self.cli(*args, **kw).stdout)
        return out["data"] if out["ok"] else out["error"]


class ConfigTests(unittest.TestCase):
    """The two clashes the port lists exist for, in generic names: an app's web server and an
    admin site both defaulting to 8080, and the admin's dev default 8081 being the port the
    app's dev proxy forwards a path to."""

    BASE = {
        "admin-web": {"repo": "admin", "ports": [8080], "singleton": True,
                      "note": "the shell's iframe points at :8080"},
        "app-proxy-target": {"repo": "app", "ports": [8081], "singleton": True,
                             "note": "the app's dev proxy forwards /web/student here"},
        "app-web": {"repo": "app", "ports": [8090, 8091, 8092],
                    "command": ["npm", "run", "start:web", "--", "--port", "{port}"]},
    }

    def load(self, services):
        return ports.load({"ports": {"services": services}})

    def test_known_clashes_cannot_be_declared(self):
        spec = self.load(self.BASE)
        self.assertEqual(spec["services"]["admin-web"]["lease"], "port-admin-web")
        self.assertIsNone(spec["services"]["app-web"]["lease"])
        clash_8080 = {**self.BASE, "app-web": {**self.BASE["app-web"], "ports": [8080, 8090]}}
        with self.assertRaises(ports.PortsError) as err:
            self.load(clash_8080)
        self.assertIn("port 8080 is declared by both admin-web and app-web", str(err.exception))
        clash_8081 = {**self.BASE, "admin-dev": {"repo": "admin", "ports": [8081]}}
        with self.assertRaisesRegex(ports.PortsError, "8081 is declared by both app-proxy-target and admin-dev"):
            self.load(clash_8081)

    def test_invalid_declarations(self):
        for bad, words in (
                ({"a": {"ports": []}}, "non-empty list"),
                ({"a": {"ports": [8080, 8080]}}, "twice"),
                ({"a": {"ports": [70000]}}, "port numbers"),
                ({"a": {"ports": [1, 2], "singleton": True}}, "exactly one port"),
                ({"a": {"ports": [1], "lease": "x"}}, "only a singleton"),
                ({"a": {"ports": [1], "cmd": ["x"]}}, "unknown keys cmd"),
                ({"A": {"ports": [1]}}, "service name"),
                ({"a": {"ports": [1], "command": ["x", "{port:b}"]}, "b": {"ports": [2]}}, "singleton service"),
                ({"a": {"ports": [1], "env": {"X": "{port:nope}"}}}, "singleton service")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ports.PortsError, words):
                self.load(bad)
        self.assertEqual(ports.load({}), {"services": {}})

    def test_render_fills_own_and_singleton_ports(self):
        spec = self.load({**self.BASE, "app-web": {
            **self.BASE["app-web"], "env": {"STUDENT": "http://127.0.0.1:{port:app-proxy-target}"}}})
        out = ports.preflight(spec, "app-web", None, None, probe=lambda p: p == 8090)
        self.assertEqual((out["port"], out["skipped_busy"]), (8091, [8090]))
        self.assertEqual(out["command"][-1], "8091")
        self.assertEqual(out["env"], {"STUDENT": "http://127.0.0.1:8081"})


class ProbeTests(PortsCase):
    def test_a_port_that_cannot_be_checked_is_never_free(self):
        spec = ports.load({"ports": {"services": {"web": {"ports": [8090, 8091]}}}})
        with self.assertRaises(ports.PortsError) as err:
            ports.preflight(spec, "web", None, None, probe=lambda p: None if p == 8090 else True)
        self.assertEqual((err.exception.code, err.exception.extra["ports"]), ("probe_denied", [8090]))
        out = ports.preflight(spec, "web", None, None, probe=lambda p: None if p == 8090 else False)
        self.assertEqual((out["port"], out["skipped_unknown"]), (8091, [8090]))
        # The real probe gives True, False or None (None where a sandbox forbids loopback access).
        self.assertIn(ports.in_use(free_port_or(8099)), (True, False, None))

    def test_reading_leases_creates_nothing(self):
        self.declare({})
        missing = self.tmp / "no-leases"
        self.assertEqual(self.data("lease", "status", "--lease-dir", str(missing))["resources"], [])
        self.data("lease", "check", "x", "--holder", "h", "--lease-dir", str(missing))
        self.assertFalse(missing.exists())


class PreflightTests(PortsCase):
    def setUp(self):
        super().setUp()
        try:
            free_port()
        except PermissionError:
            self.skipTest("binding a loopback port is not permitted here (a sandbox); "
                          "run outside it, or allow local binding")

    def test_picks_the_first_free_port_and_refuses_when_none_is(self):
        a, b = free_port(), free_port()
        self.declare({"web": {"ports": [a, b]}})
        self.assertEqual(self.data("ports", "preflight", "web")["port"], a)
        self.listen(a)
        out = self.data("ports", "preflight", "web")
        self.assertEqual((out["port"], out["skipped_busy"]), (b, [a]))
        self.listen(b, socket.AF_INET6, "::1")  # a server on the IPv6 loopback counts too
        err = self.data("ports", "preflight", "web", expect=1)
        self.assertEqual((err["code"], err["ports"]), ("port_busy", [a, b]))
        listed = {p["port"]: p["in_use"] for p in self.data("ports", "list")[0]["ports"]}
        self.assertEqual(listed, {a: True, b: True})
        self.assertEqual(self.data("ports", "preflight", "nope", expect=1)["code"], "unknown_service")

    def test_singleton_running_is_used_not_started_again(self):
        port = free_port()
        self.declare({"admin-web": {"ports": [port], "singleton": True}})
        self.listen(port)
        err = self.data("ports", "preflight", "admin-web", expect=1)
        self.assertEqual(err["code"], "port_busy")
        self.assertIn("instead of starting another", err["message"])

    def test_singleton_lease_held_by_another_session_refuses(self):
        port = free_port()
        self.declare({"admin-web": {"ports": [port], "singleton": True}})
        self.data("lease", "acquire", "port-admin-web", "--holder", "alice", "--task", "demo", "--ttl", "60")
        err = self.data("ports", "preflight", "admin-web", "--holder", "bob", expect=3)
        self.assertEqual((err["code"], err["holder"]), ("lease_held", "alice"))
        self.assertEqual(self.data("ports", "preflight", "admin-web", expect=3)["code"], "lease_held")
        ok = self.data("ports", "preflight", "admin-web", env={"LEASE_HOLDER": "alice"})
        self.assertEqual(ok["port"], port)
        self.data("lease", "release", "port-admin-web", "--holder", "alice")
        self.assertEqual(self.data("ports", "preflight", "admin-web", "--holder", "bob")["port"], port)

    def test_run_starts_the_command_with_the_port(self):
        a, fixed = free_port(), free_port()
        script = "import os, sys; print(sys.argv[1], os.environ['TARGET'])"
        self.declare({"web": {"ports": [a], "command": [sys.executable, "-c", script, "{port}"],
                              "env": {"TARGET": "http://127.0.0.1:{port:target}"}},
                      "target": {"ports": [fixed], "singleton": True}})
        proc = self.cli("ports", "run", "web")
        self.assertEqual(proc.stdout.strip(), f"{a} http://127.0.0.1:{fixed}")
        self.assertEqual(json.loads(proc.stderr)["data"]["port"], a)
        self.listen(a)
        self.assertIn("port_busy", self.cli("ports", "run", "web", expect=1).stdout)  # never started
        self.assertEqual(self.data("ports", "run", "target", expect=3)["code"], "lease_needed")
        self.data("lease", "acquire", "port-target", "--holder", "me", "--task", "t")
        self.assertEqual(self.data("ports", "run", "target", "--holder", "me", expect=2)["code"],
                         "usage")  # held, free, but declares no command

    def test_run_starts_a_singleton_only_for_its_lease_holder(self):
        port = free_port()
        self.declare({"admin": {"ports": [port], "singleton": True,
                                "command": [sys.executable, "-c", "print('started')"]}})
        self.assertEqual(self.data("ports", "run", "admin", "--holder", "me", expect=3)["code"], "lease_needed")
        self.data("lease", "acquire", "port-admin", "--holder", "other", "--task", "t")
        self.assertEqual(self.data("ports", "run", "admin", "--holder", "me", expect=3)["code"], "lease_held")
        self.data("lease", "release", "port-admin", "--holder", "other")
        self.data("lease", "acquire", "port-admin", "--holder", "me", "--task", "t")
        self.assertEqual(self.cli("ports", "run", "admin", "--holder", "me").stdout.strip(), "started")


class LeaseTests(PortsCase):
    def test_lease_round_trip_in_the_shared_file_format(self):
        self.declare({})
        got = self.data("lease", "acquire", "slot-1", "--holder", "s1", "--task", "t1", "--ttl", "240")
        self.assertEqual((got["action"], got["lease"]["holder"]), ("acquire", "s1"))
        stored = json.loads((self.tmp / "leases" / "slot-1.json").read_text())
        self.assertEqual(set(stored), {"resource", "holder", "task", "priority", "reason", "acquired_at",
                                       "renewed_at", "ttl_min", "max_hold_min", "restore"})
        busy = self.data("lease", "acquire", "slot-1", "--holder", "s2", "--task", "t2", expect=3)
        self.assertEqual((busy["code"], busy["queue_position"]), ("busy", 1))
        self.assertEqual(self.data("lease", "check", "slot-1", "--holder", "s2", expect=3)["holder"], "s1")
        self.data("lease", "check", "slot-1", "--holder", "s1")
        status = self.data("lease", "status", "slot-1")["resources"][0]
        self.assertEqual([e["holder"] for e in status["queue"]], ["s2"])
        self.assertEqual(self.data("lease", "release", "slot-1", "--holder", "s2", expect=3)["code"], "busy")
        self.data("lease", "release", "slot-1", "--holder", "s1")
        self.assertEqual(self.data("lease", "acquire", "slot-1", "--holder", "s2", "--task", "t2")["action"],
                         "acquire")
        self.assertEqual(self.data("lease", "check", "Bad Name", expect=1)["code"], "invalid")
        released = self.data("lease", "release-all", "--holder", "s2")
        self.assertEqual([r["resource"] for r in released["released"]], ["slot-1"])

    def test_busy_exits_3_and_usage_errors_2_LM1_AC1(self):
        """[LM1.AC1] held, queued and not-permitted leases exit 3; bad input 1; missing directory 2."""
        self.declare({})
        self.data("lease", "acquire", "r", "--holder", "a", "--task", "t")
        for args in (("acquire", "r", "--holder", "b", "--task", "t"), ("check", "r", "--holder", "b"),
                     ("renew", "r", "--holder", "b"), ("preempt", "r", "--holder", "b", "--task", "t")):
            self.assertEqual(self.data("lease", *args, expect=3)["code"], "busy", args)
        self.assertEqual(self.data("lease", "check", "r", expect=3)["code"], "busy")
        self.data("lease", "check", "r", "--holder", "a")  # free for the holder: 0
        self.assertEqual(self.data("lease", "renew", "none", "--holder", "a", expect=1)["code"], "invalid")
        env = {k: v for k, v in self.env.items() if k != "LEASE_DIR"}  # no lease directory: usage
        proc = subprocess.run([sys.executable, "-B", str(CLI), "--config", str(self.config), "lease", "check", "r"],
                              capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(proc.returncode, 2, proc.stdout)

    def _store(self, name):
        d = self.tmp / name
        d.mkdir(exist_ok=True)
        return d

    def _put(self, d, r, holder, minutes_left=30, queue=()):
        now = datetime.now().astimezone()
        if holder:
            (d / f"{r}.json").write_text(json.dumps({
                "resource": r, "holder": holder, "task": "t", "priority": "normal", "reason": "",
                "acquired_at": now.isoformat(timespec="seconds"),
                "renewed_at": (now + timedelta(minutes=minutes_left - 30)).isoformat(timespec="seconds"),
                "ttl_min": 30, "max_hold_min": 60, "restore": ""}))
        if queue:
            (d / f"{r}.queue.jsonl").write_text("".join(json.dumps({
                "holder": h, "task": "t", "priority": "normal", "reason": "",
                "queued_at": now.isoformat(timespec="seconds"),
                "seen_at": now.isoformat(timespec="seconds")}) + "\n" for h in queue))

    def test_migrate_copies_live_entries_once_LM1_AC2(self):
        """[LM1.AC2] copies live leases and queue entries, skips expired, existing win, idempotent."""
        self.declare({})
        old, new = self._store("old"), self._store("leases")
        self._put(old, "slot-0", "user", queue=("w1",))
        self._put(old, "slot-1", "ghost", minutes_left=-120)  # expired
        self._put(old, "slot-2", "mine")
        self._put(new, "slot-2", "other")  # exists in the new store: the new one wins
        args = ("lease", "migrate", "--from", str(old), "--confirmed-by-user")
        out = self.data(*args)
        self.assertEqual([x["resource"] for x in out["copied"]["leases"]], ["slot-0"])
        self.assertEqual(out["copied"]["queue"], [{"resource": "slot-0", "holder": "w1"}])
        self.assertEqual({(x["resource"], x["reason"]) for x in out["skipped"]},
                         {("slot-1", "expired"), ("slot-2", "exists")})
        self.assertEqual(json.loads((new / "slot-0.json").read_text())["holder"], "user")
        self.assertEqual(json.loads((new / "slot-2.json").read_text())["holder"], "other")
        self.assertFalse((new / "slot-1.json").exists())
        again = self.data(*args)
        self.assertEqual(again["copied"], {"leases": [], "queue": []})
        self.assertEqual(len((new / "slot-0.queue.jsonl").read_text().splitlines()), 1)

    def test_migrate_reruns_and_replaces_expired_LM1_AC2(self):
        """[LM1.AC2] a re-run without the flag passes once copied; an expired destination lease is replaced;
        the destination holder's own queue entry is not copied."""
        self.declare({})
        old, new = self._store("old"), self._store("leases")
        self._put(old, "slot-0", "user", queue=("user", "w1"))
        self._put(old, "slot-3", "live")
        self._put(new, "slot-3", "stale", minutes_left=-120)
        out = self.data("lease", "migrate", "--from", str(old), "--confirmed-by-user")
        self.assertEqual({x["resource"] for x in out["copied"]["leases"]}, {"slot-0", "slot-3"})
        self.assertEqual([x["holder"] for x in out["copied"]["queue"]], ["w1"])
        self.assertEqual(json.loads((new / "slot-3.json").read_text())["holder"], "live")
        again = self.data("lease", "migrate", "--from", str(old))  # no flag: already copied, not "held"
        self.assertEqual(again["copied"], {"leases": [], "queue": []})

    def test_doctor_warns_about_old_lease_leftovers_LM1_AC7(self):
        """[LM1.AC7] doctor flags live leases in a project's old store and a non-stub lease.py."""
        sys.path.insert(0, str(REPO / "install"))
        from loome_install import doctor
        from loome_install.common import Scope
        proj = self.tmp / "proj"
        scope = Scope("repo", proj, proj / ".loome")
        self.assertEqual(doctor.old_lease_warnings(scope), [])
        old = proj / "local" / "runtime" / "leases"
        old.mkdir(parents=True)
        self._put(old, "slot-0", "user")
        tool = proj / "modules" / "m" / "parallel"
        tool.mkdir(parents=True)
        (tool / "lease.py").write_text("#!/usr/bin/env python3\n" + "x = 1\n" * 400)
        got = doctor.old_lease_warnings(scope)
        self.assertEqual(len(got), 2, got)
        (tool / "lease.py").write_text("# stub: use delivery.py lease\n")
        self.assertEqual(len(doctor.old_lease_warnings(scope)), 1)

    def test_migrate_refuses_while_held_without_confirmation_LM1_AC3(self):
        """[LM1.AC3] a live old lease blocks migration with exit 3 and copies nothing."""
        self.declare({})
        old = self._store("old")
        self._put(old, "slot-0", "user")
        err = self.data("lease", "migrate", "--from", str(old), expect=3)
        self.assertEqual((err["code"], err["held"][0]["holder"]), ("busy", "user"))
        self.assertFalse((self.tmp / "leases" / "slot-0.json").exists())
        self._put(self._store("old2"), "slot-9", None, queue=("w",))  # no live lease: no confirmation needed
        self.assertEqual(self.data("lease", "migrate", "--from", str(self.tmp / "old2"))["copied"]["queue"][0]["holder"], "w")
        self.assertEqual(self.data("lease", "migrate", "--from", str(self.tmp / "nope"), expect=1)["code"], "invalid")

    def test_lease_dir_comes_from_the_flag_or_the_environment(self):
        self.declare({})
        other = self.tmp / "other-leases"
        self.data("lease", "acquire", "x", "--holder", "h", "--task", "t", "--lease-dir", str(other))
        self.assertTrue((other / "x.json").is_file())
        # No flag, no LEASE_DIR and no loome install for this directory: say how to name one.
        env = {k: v for k, v in self.env.items() if k != "LEASE_DIR"}
        proc = subprocess.run([sys.executable, "-B", str(CLI), "--config", str(self.config), "lease", "status"],
                              capture_output=True, text=True, env=env, cwd=self.tmp)
        self.assertEqual(proc.returncode, 2, proc.stdout)
        self.assertIn("--lease-dir", json.loads(proc.stdout)["error"]["message"])

if __name__ == "__main__":
    unittest.main()
