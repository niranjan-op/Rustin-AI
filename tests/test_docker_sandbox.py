import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import api_key_store
from db.database import init_sqlite_db
from sandbox.docker_sandbox import (
    DockerShellSession,
    is_docker_installed,
    is_docker_running,
    translate_argv_for_docker,
)
from sandbox.shell import (
    ShellSession,
    get_shell_session,
    is_docker_sandbox_enabled,
    set_active_project_context,
    shutdown_session,
)


class TestDockerSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = str(Path(self.tmp.name).resolve())
        (Path(self.root) / "sub").mkdir()

    def tearDown(self):
        shutdown_session("switch_test")
        self.tmp.cleanup()

    def test_is_docker_installed(self):
        with patch("sandbox.docker_sandbox.shutil.which", return_value=r"C:\Program Files\Docker\docker.exe"):
            self.assertTrue(is_docker_installed())
        with patch("sandbox.docker_sandbox.shutil.which", return_value=None):
            self.assertFalse(is_docker_installed())

    def test_is_docker_running(self):
        ok_proc = MagicMock(returncode=0, stdout="27.0.3\n", stderr="")
        with patch("sandbox.docker_sandbox.is_docker_installed", return_value=True), patch(
            "sandbox.docker_sandbox.subprocess.run", return_value=ok_proc
        ):
            ok, ver = is_docker_running()
            self.assertTrue(ok)
            self.assertEqual(ver, "27.0.3")

        fail_proc = MagicMock(returncode=1, stdout="", stderr="daemon not running")
        with patch("sandbox.docker_sandbox.is_docker_installed", return_value=True), patch(
            "sandbox.docker_sandbox.subprocess.run", return_value=fail_proc
        ):
            ok, msg = is_docker_running()
            self.assertFalse(ok)
            self.assertIn("daemon not running", msg)

    def test_translate_argv_for_docker(self):
        script = str(Path(self.root) / "sub" / "hello.py")
        out = translate_argv_for_docker([r"C:\Python313\python.exe", script, "--flag", "arg"], self.root)
        self.assertEqual(out, ["python3", "/workspace/sub/hello.py", "--flag", "arg"])

        self.assertEqual(
            translate_argv_for_docker([r"C:\Program Files\nodejs\npm.cmd", "install", "zod"], self.root),
            ["npm", "install", "zod"],
        )
        self.assertEqual(
            translate_argv_for_docker([r"C:\venv\Scripts\pip.exe", "install", "requests"], self.root),
            ["pip", "install", "requests"],
        )

    def test_docker_session_change_dir_jailed(self):
        session = DockerShellSession(self.root, session_id="cd_test")
        ok, _ = session.change_dir("sub")
        self.assertTrue(ok)
        self.assertEqual(session._container_cwd(), "/workspace/sub")

        ok_bad, err = session.change_dir("..")
        self.assertFalse(ok_bad)
        self.assertIn("blocked", err.lower())

    def test_docker_session_run_and_exec_hardening_flags(self):
        session = DockerShellSession(self.root, session_id="hardening_test")
        run_calls = []

        def fake_run(cmd, **kwargs):
            run_calls.append(cmd)
            return MagicMock(returncode=0, stdout="cid123\n", stderr="")

        def fake_popen(cmd, **kwargs):
            proc = MagicMock()
            proc.stdout = io.StringIO("ok\n")
            proc.stderr = io.StringIO("")
            proc.wait.return_value = 0
            fake_popen.calls.append(cmd)
            return proc

        fake_popen.calls = []

        with patch("sandbox.docker_sandbox.is_docker_running", return_value=(True, "27.0")), patch(
            "sandbox.docker_sandbox.ensure_image", return_value=(True, "rustin-sandbox:latest")
        ), patch("sandbox.docker_sandbox.subprocess.run", side_effect=fake_run), patch(
            "sandbox.docker_sandbox.subprocess.Popen", side_effect=fake_popen
        ):
            res1 = json.loads(session.execute_commands(["echo ok"]))
            self.assertTrue(res1["success"])
            self.assertIn("ok", res1["output"])

            script = str(Path(self.root) / "a.py")
            res2 = json.loads(session.run_argv([sys.executable, script]))
            self.assertTrue(res2["success"])

            session.shutdown()

        docker_run_cmds = [c for c in run_calls if len(c) >= 2 and c[:2] == ["docker", "run"]]
        self.assertEqual(len(docker_run_cmds), 1)
        rcmd = docker_run_cmds[0]
        self.assertIn("--cap-drop=ALL", rcmd)
        self.assertIn("--security-opt=no-new-privileges:true", rcmd)
        self.assertIn("--memory=1g", rcmd)
        self.assertIn("--cpus=2", rcmd)
        self.assertIn("--pids-limit=256", rcmd)
        self.assertIn(f"{self.root}:/workspace", rcmd)
        self.assertIn("-w", rcmd)
        self.assertIn("/workspace", rcmd)

        self.assertEqual(len(fake_popen.calls), 2)
        self.assertEqual(fake_popen.calls[0][:4], ["docker", "exec", "-w", "/workspace"])
        self.assertEqual(fake_popen.calls[1][-2:], ["python3", "/workspace/a.py"])

        rm_cmds = [c for c in run_calls if len(c) >= 3 and c[:3] == ["docker", "rm", "-f"]]
        self.assertGreaterEqual(len(rm_cmds), 2)

    def test_get_shell_session_switches_between_local_and_docker(self):
        set_active_project_context(self.root, terminal_access=True, session_id="switch_test", use_docker=False)
        local_sess = get_shell_session()
        self.assertIsInstance(local_sess, ShellSession)
        self.assertFalse(is_docker_sandbox_enabled())

        # Calling without use_docker must preserve existing use_docker=False
        set_active_project_context(self.root, terminal_access=True)
        self.assertFalse(is_docker_sandbox_enabled())

        set_active_project_context(self.root, terminal_access=True, session_id="switch_test", use_docker=True)
        self.assertTrue(is_docker_sandbox_enabled())
        with patch.object(local_sess, "shutdown") as mock_local_shutdown:
            docker_sess = get_shell_session()
            mock_local_shutdown.assert_called_once()
        self.assertIsInstance(docker_sess, DockerShellSession)

        # Calling without use_docker must preserve use_docker=True
        set_active_project_context(self.root, terminal_access=True)
        self.assertTrue(is_docker_sandbox_enabled())

        set_active_project_context(self.root, terminal_access=True, session_id="switch_test", use_docker=False)
        with patch.object(docker_sess, "shutdown") as mock_docker_shutdown:
            local_sess2 = get_shell_session()
            mock_docker_shutdown.assert_called_once()
        self.assertIsInstance(local_sess2, ShellSession)

    def test_api_key_store_persists_use_docker_sandbox(self):
        db_path = str(Path(self.root) / "settings.db")
        init_sqlite_db(db_path)
        orig_db = api_key_store.DB_PATH
        api_key_store.DB_PATH = db_path
        try:
            api_key_store.save_settings_dict(
                "docker_user",
                {
                    "llm_provider": "Gemini",
                    "terminal_access": True,
                    "use_docker_sandbox": True,
                },
            )
            loaded = api_key_store.load_all_saved_settings("docker_user")
            self.assertTrue(loaded.get("use_docker_sandbox"))
        finally:
            api_key_store.DB_PATH = orig_db


if __name__ == "__main__":
    unittest.main()
