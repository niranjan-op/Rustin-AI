import json
import sys
import tempfile
import unittest
from pathlib import Path

from sandbox.fs_ops import (
    build_install_argv,
    delete_path,
    list_directory,
    make_directory,
    move_path,
)
from sandbox.shell import ShellSession, classify_command, set_active_project_context
from tools.coding_tools import run_script


class TestSafeOps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = str(Path(self.tmp.name).resolve())

    def tearDown(self):
        self.tmp.cleanup()

    def test_classify_command_rules(self):
        kind, _ = classify_command("cd .. && dir", self.root)
        self.assertEqual(kind, "rejected")

        kind, _ = classify_command("python a.py | more", self.root)
        self.assertEqual(kind, "rejected")

        kind, _ = classify_command(r"type C:\Windows\win.ini", self.root)
        self.assertEqual(kind, "needs_approval")

        kind, _ = classify_command(r"python C:\Windows\x.py", self.root)
        self.assertEqual(kind, "rejected")

        kind, _ = classify_command(r"python ..\x.py", self.root)
        self.assertEqual(kind, "rejected")

        kind, argv = classify_command(f'"{sys.executable}" -c "print(1)"', self.root)
        self.assertEqual(kind, "allowed")
        self.assertIsInstance(argv, list)

    def test_shell_session_approver(self):
        session_deny = ShellSession(self.root, approver=lambda c: False)
        denied = session_deny.execute_commands(["dir"])
        self.assertIn("blocked", denied.lower())

        session_allow = ShellSession(self.root, approver=lambda c: True)
        allowed = json.loads(session_allow.execute_commands(["echo hi"]))
        self.assertTrue(allowed["success"])
        self.assertIn("hi", allowed["output"].lower())

    def test_fs_ops_and_trash(self):
        sample = Path(self.root) / "a.txt"
        sample.write_text("hello", encoding="utf-8")

        res = delete_path(self.root, "a.txt")
        self.assertIn(".model/trash/", res)
        self.assertFalse(sample.exists())
        trash_items = list((Path(self.root) / ".model" / "trash").iterdir())
        self.assertEqual(len(trash_items), 1)

        self.assertTrue(delete_path(self.root, ".git").startswith("Error:"))
        self.assertTrue(delete_path(self.root, ".").startswith("Error:"))

        sample2 = Path(self.root) / "a.txt"
        sample2.write_text("hello", encoding="utf-8")
        self.assertTrue(move_path(self.root, "a.txt", "../a.txt").startswith("Error:"))

        self.assertIn("Created directory", make_directory(self.root, "sub"))
        self.assertIn("sub/", list_directory(self.root, "."))

        ok_bad, msg_bad = build_install_argv(self.root, "pip", ["-r", "x"])
        self.assertFalse(ok_bad)
        self.assertTrue(str(msg_bad).startswith("Error:"))

        ok_good, argv = build_install_argv(self.root, "pip", ["requests"])
        self.assertTrue(ok_good)
        self.assertEqual(argv[-4:], ["-m", "pip", "install", "requests"])

    def test_run_script_tool(self):
        script = Path(self.root) / "hello.py"
        script.write_text('print("hi")', encoding="utf-8")
        set_active_project_context(self.root, terminal_access=True, session_id="safe_ops")
        res = json.loads(run_script.invoke({"path": "hello.py"}))
        self.assertTrue(res["success"])
        self.assertIn("hi", res["output"])


if __name__ == "__main__":
    unittest.main()
