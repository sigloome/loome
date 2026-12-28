"""Tests for run/forwarder.mjs, the trial's only way to the owner's proxy. Local listeners only: the
"upstream proxy" and the "database" are sockets of this test. Run: python3 dev/bench/run/test_forwarder.py
"""
import base64
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import confine  # noqa: E402
import run_matrix as rm  # noqa: E402


class Upstream:
    """A fake proxy: records request heads, answers `status`, then echoes."""

    def __init__(self, status="200 OK"):
        self.status, self.heads = status, []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def serve(self, c):
        data = b""
        with c:
            try:
                while b"\r\n\r\n" not in data:
                    more = c.recv(4096)
                    if not more:
                        return
                    data += more
                head, rest = data.split(b"\r\n\r\n", 1)
                self.heads.append(head.decode())
                c.sendall(f"HTTP/1.1 {self.status}\r\n\r\n".encode() + rest)
                while more := c.recv(4096):
                    c.sendall(more)
            except OSError:
                pass


def listening(port):
    with socket.socket() as s:
        s.settimeout(2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def port_problem():
    """Why this process cannot open a local port, or None. A sandboxed shell may forbid it."""
    try:
        socket.create_server(("127.0.0.1", 0)).close()
    except OSError as e:
        return f"proxy forwarder not exercised: local ports cannot be opened here ({os.strerror(e.errno)})"
    return None


@unittest.skipUnless(shutil.which("node"), "needs node")
@unittest.skipIf(port_problem(), port_problem() or "")
class Forwarder(unittest.TestCase):
    def command(self, env):
        js = (f"import {{forwardProxy}} from {json.dumps((HERE / 'forwarder.mjs').as_uri())}; const env = {json.dumps(env)};"
              "try { const port = await forwardProxy(env); console.log(JSON.stringify({port, env})); }"
              "catch (e) { console.log(JSON.stringify({error: e.message})); process.exit(0); } setInterval(() => {}, 1000);")
        return ["node", "--input-type=module", "-e", js]

    def start(self, **env):
        p = subprocess.Popen(self.command(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close(), p.stderr.close()))
        return p, json.loads(p.stdout.readline())

    def upstream(self, **kw):
        u = Upstream(**kw)
        self.addCleanup(u.sock.close)
        return u

    def ask(self, port, request):
        """All bytes the forwarder answers until it closes or falls silent."""
        out = b""
        with socket.create_connection(("127.0.0.1", port), 5) as s:
            s.settimeout(1)
            try:
                s.sendall(request)
                while more := s.recv(4096):
                    out += more
            except (socket.timeout, ConnectionResetError, BrokenPipeError):
                pass
        return out

    def test_only_connect_to_443_passes(self):
        up, db = self.upstream(), self.upstream()
        url = f"http://127.0.0.1:{up.port}"
        p, got = self.start(HTTPS_PROXY=url, http_proxy=url)
        self.assertNotIn(got["port"], (None, up.port))
        for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            self.assertEqual(got["env"][k], f"http://127.0.0.1:{got['port']}")
        ok = self.ask(got["port"], b"CONNECT api.example.test:443 HTTP/1.1\r\nHost: x\r\nX-Private: v\r\n\r\nping")
        self.assertTrue(ok.startswith(b"HTTP/1.1 200"), ok)
        self.assertTrue(ok.endswith(b"ping"), ok)
        self.assertEqual(len(up.heads), 1)
        self.assertTrue(up.heads[0].startswith("CONNECT api.example.test:443 HTTP/1.1"), up.heads)
        self.assertNotIn("X-Private", up.heads[0])
        target = f"127.0.0.1:{db.port}".encode()
        for req in (b"CONNECT " + target + b" HTTP/1.1\r\nHost: a:443\r\n\r\n",
                    b"CONNECT db.example.test:3306 HTTP/1.1\r\nHost: a\r\n\r\n",
                    b"CONNECT a:443@" + target + b" HTTP/1.1\r\nHost: a\r\n\r\n",
                    b"CONNECT a:4430 HTTP/1.1\r\nHost: a\r\n\r\n", b"CONNECT a HTTP/1.1\r\nHost: a\r\n\r\n",
                    b"GET http://" + target + b"/ HTTP/1.1\r\nHost: a\r\n\r\n",
                    b"POST http://a:443/ HTTP/1.1\r\nHost: a\r\nContent-Length: 0\r\n\r\n",
                    b"GET / HTTP/1.1\r\nHost: a\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n",
                    b"\x05\x01\x00", b"nonsense\r\n\r\n"):
            self.assertNotIn(b" 200", self.ask(got["port"], req)[:20], req)
        self.assertEqual((len(up.heads), db.heads), (1, []))
        p.kill()
        self.assertEqual((p.stdout.read(), p.stderr.read()), ("", ""), "nothing about the requests is logged")

    def test_a_refused_tunnel_cannot_be_reused(self):
        up = self.upstream(status="403 Forbidden")
        _, got = self.start(HTTPS_PROXY=f"http://127.0.0.1:{up.port}")
        res = self.ask(got["port"], b"CONNECT a.example.test:443 HTTP/1.1\r\nHost: a\r\n\r\n"
                                    b"CONNECT db.example.test:3306 HTTP/1.1\r\nHost: a\r\n\r\n")
        self.assertNotIn(b" 200", res[:20])
        self.assertNotIn(b"3306", res)
        self.assertEqual(len(up.heads), 1)

    def test_upstream_login_is_sent_but_not_shown_to_the_trial(self):
        up = self.upstream()
        _, got = self.start(HTTPS_PROXY=f"http://user:pa%20ss@127.0.0.1:{up.port}", ALL_PROXY=f"socks5://127.0.0.1:{up.port}")
        self.ask(got["port"], b"CONNECT a.example.test:443 HTTP/1.1\r\nHost: a\r\n\r\n")
        self.assertIn("proxy-authorization: basic " + base64.b64encode(b"user:pa ss").decode().lower(), up.heads[0].lower())
        self.assertNotIn("pa%20ss", json.dumps(got["env"]))
        self.assertNotIn("ALL_PROXY", got["env"])

    def test_start_failures_and_no_proxy(self):
        self.assertEqual(self.start(PATH="x")[1], {"port": None, "env": {"PATH": "x"}})
        for url in ("https://127.0.0.1:1", "socks5://127.0.0.1:1", "private-nonsense"):
            self.assertNotIn("private", self.start(HTTPS_PROXY=url)[1]["error"])

    def test_stops_with_a_hung_or_interrupted_runner(self):
        up = self.upstream()
        cmd = self.command({"HTTPS_PROXY": f"http://127.0.0.1:{up.port}"})
        with tempfile.TemporaryDirectory() as t:
            log = Path(t) / "timeout.log"
            self.assertTrue(rm.run_group(cmd, 3, log))
            self.assertFalse(listening(json.loads(log.read_text())["port"]), "after a timeout")
            log = Path(t) / "interrupt.log"
            # [WI-07f11d35] Restore default SIGINT handler (background/non-interactive shells may leave SIG_IGN)
            # and keep run_group timeout well above batch.wait so a timeout exit cannot masquerade as SIGINT.
            batch = subprocess.Popen([sys.executable, "-B", "-c", "import signal, sys; "
                                      "signal.signal(signal.SIGINT, signal.default_int_handler); "
                                      "sys.path.insert(0, sys.argv[1]); "
                                      "import run_matrix as rm; rm.run_group(sys.argv[3:], 180, sys.argv[2])",
                                      str(HERE), str(log), *cmd], stderr=subprocess.DEVNULL)
            self.addCleanup(lambda: (batch.kill(), batch.wait()) if batch.poll() is None else None)
            for _ in range(100):
                if log.exists() and log.read_text().endswith("\n"):
                    break
                time.sleep(0.1)
            port = json.loads(log.read_text())["port"]
            self.assertTrue(listening(port))
            batch.send_signal(signal.SIGINT)  # Ctrl-C
            batch.wait(20)
            self.assertNotEqual(batch.returncode, 0, "expected SIGINT interruption, not clean timeout exit")
            self.assertFalse(listening(port), "after Ctrl-C")

    @unittest.skipUnless(confine.available() is None, "a macOS sandbox cannot be applied here (not macOS, or already sandboxed)")
    def test_trial_reaches_the_forwarder_but_not_the_upstream(self):
        """The real runner with a fake SDK and a fake CLI, which the runner starts in its sandbox."""
        up, db = self.upstream(), self.upstream()
        t = Path(tempfile.mkdtemp(prefix="fwd-")).resolve()
        self.addCleanup(shutil.rmtree, t, True)
        arm, task, sdk = t / "arm", t / "task", t / "nm/@anthropic-ai/claude-agent-sdk"
        for d in (arm / "home", task, sdk):
            d.mkdir(parents=True)
        cli = arm / "cli"

        def connect(target):
            return f"printf 'CONNECT {target} HTTP/1.1\\r\\nHost: a\\r\\n\\r\\n' | /usr/bin/nc -w 2 127.0.0.1 $port | head -1"
        cli.write_text("#!/bin/sh\nport=${HTTPS_PROXY##*:}\nexec > out 2>&1\n"
                       f"echo \"api $({connect('api.example.test:443')})\"\necho \"db $({connect(f'127.0.0.1:{db.port}')})\"\n"
                       f"for p in {up.port} {db.port}; do /usr/bin/nc -z -w 2 127.0.0.1 $p && echo REACHED $p; done\necho port $port\n")
        cli.chmod(0o755)
        (task / "task.toml").write_text('id = "x"\ntimeout_s = 30\n')
        (task / "instruction.md").write_text("x")
        (t / "dummy-login").write_text("CLAUDE_CODE_OAUTH_TOKEN=dummy-value-for-test\n")
        env_json = {"cwd": str(arm), "arm": "loome", "claude_bin": str(cli), "env": {
            "HOME": str(arm / "home"), "PATH": os.environ["PATH"], "HTTPS_PROXY": f"http://127.0.0.1:{up.port}"}}
        (sdk / "package.json").write_text('{"type":"module","main":"i.js","version":"9.9.9"}')
        (sdk / "i.js").write_text(
            "import {spawn} from 'node:child_process';\nexport async function* query({options}) {\n"
            "  await new Promise((r) => spawn(options.pathToClaudeCodeExecutable, [], {env: options.env, cwd: options.cwd}).on('exit', r));\n"
            "  yield {type: 'result', subtype: 'success', is_error: false, result: 'x', session_id: 's'};\n}\n")

        def trial():
            (arm / "env.json").write_text(json.dumps(env_json))
            p = subprocess.run(["node", str(HERE / "run_trial.mjs"), "--env", str(arm / "env.json"), "--task", str(task), "--out",
                                str(t / "trial"), "--model", "m", "--k", "1", "--secrets-env", str(t / "dummy-login")],
                               capture_output=True, text=True, env={**os.environ, "NODE_PATH": str(t / "nm")}, timeout=60)
            return json.loads((t / "trial/trial.json").read_text()), p.stderr
        rec, err = trial()
        self.assertEqual(rec["exit"], "ok", (rec["error"], err))
        out = (arm / "out").read_text()
        self.assertIn("api HTTP/1.1 200", out)
        self.assertIn("db HTTP/1.1 403", out)
        self.assertNotIn("REACHED", out)
        self.assertEqual((len(up.heads), db.heads), (1, []))
        self.assertFalse(listening(int(out.split("port ")[1])), "the forwarder ends with the runner")
        (arm / "out").unlink()
        env_json["env"]["HTTPS_PROXY"] = "socks5://127.0.0.1:1"
        rec, _ = trial()
        self.assertEqual(rec["exit"], "env_error")
        self.assertIn("forwarder", rec["error"])
        self.assertFalse((arm / "out").exists(), "the CLI must not start")


if __name__ == "__main__":
    unittest.main(verbosity=2)
