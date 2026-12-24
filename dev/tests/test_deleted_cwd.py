"""Regression tests for WI-b0b0798b: loome CLI and config must handle a deleted cwd."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DELIVERY_DIR = ROOT / "core" / "delivery-workflow"
DELIVERY_PY = DELIVERY_DIR / "delivery.py"
INSTALL_DIR = ROOT / "install"


def _make_fake_home(base: Path) -> Path:
    home = base / "home"
    loome_dir = home / ".loome"
    (loome_dir / "local").mkdir(parents=True)
    (loome_dir / "install-ledger.json").write_text("{}", encoding="utf-8")
    return home


def _env_for(home: Path) -> dict[str, str]:
    env = {**os.environ, "HOME": str(home), "PYTHONDONTWRITEBYTECODE": "1"}
    for key in ("LOOME_STATE_ROOT", "LOOME_DATA_DB", "LOOME_PROJECT_CONFIG"):
        env.pop(key, None)
    return env


def _run_from_deleted_cwd(script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    wrapper = (
        "import os, shutil, tempfile\n"
        "d = tempfile.mkdtemp()\n"
        "os.chdir(d)\n"
        "shutil.rmtree(d)\n"
        + script
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", wrapper],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


class DeletedCwdTests(unittest.TestCase):
    def test_WI_b0b0798b_active_scope_handles_none_and_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = _make_fake_home(Path(tmp))
            missing = Path(tmp) / "does-not-exist"
            script = (
                f"import sys\n"
                f"from pathlib import Path\n"
                f"sys.path.insert(0, {str(INSTALL_DIR)!r})\n"
                f"from loome_install.common import active_scope\n"
                f"s_none = active_scope(None)\n"
                f"s_missing = active_scope(Path({str(missing)!r}))\n"
                f"assert s_none is not None and s_none.kind == 'user'\n"
                f"assert s_missing is not None and s_missing.kind == 'user'\n"
                f"print('OK')\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", script],
                env=_env_for(home),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("OK", proc.stdout)

    def test_WI_b0b0798b_config_state_root_and_load_survive_deleted_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = _make_fake_home(Path(tmp))
            script = (
                f"import sys\n"
                f"from pathlib import Path\n"
                f"sys.path.insert(0, {str(DELIVERY_DIR)!r})\n"
                f"import config\n"
                f"sr = config.state_root()\n"
                f"assert sr is not None and sr == Path({str((home / '.loome' / 'local').resolve())!r})\n"
                f"conf = config.load()\n"
                f"assert conf.path is None\n"
                f"assert conf.root == Path({str(home)!r}) or conf.root == Path({str(home.resolve())!r})\n"
                f"print('OK')\n"
            )
            proc = _run_from_deleted_cwd(script, _env_for(home))
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("OK", proc.stdout)

    def test_WI_b0b0798b_config_load_explicit_config_survives_deleted_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = _make_fake_home(base)
            cfg_file = base / "project.json"
            cfg_file.write_text('{"delivery": {"project": "demo"}}', encoding="utf-8")
            script = (
                f"import sys\n"
                f"from pathlib import Path\n"
                f"sys.path.insert(0, {str(DELIVERY_DIR)!r})\n"
                f"import config\n"
                f"conf = config.load({str(cfg_file)!r})\n"
                f"assert conf.project == 'demo'\n"
                f"assert conf.path == Path({str(cfg_file.resolve())!r})\n"
                f"print('OK')\n"
            )
            proc = _run_from_deleted_cwd(script, _env_for(home))
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("OK", proc.stdout)

    def test_WI_b0b0798b_delivery_hitl_list_survives_deleted_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = _make_fake_home(Path(tmp))
            script = (
                f"import runpy, sys\n"
                f"sys.argv = [{str(DELIVERY_PY)!r}, 'hitl', 'list']\n"
                f"try:\n"
                f"    runpy.run_path({str(DELIVERY_PY)!r}, run_name='__main__')\n"
                f"except SystemExit as exc:\n"
                f"    raise SystemExit(exc.code)\n"
            )
            proc = _run_from_deleted_cwd(script, _env_for(home))
            self.assertEqual(proc.returncode, 0, msg=f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertNotIn("FileNotFoundError", proc.stderr)


if __name__ == "__main__":
    unittest.main()
