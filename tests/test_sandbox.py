import os
import sys
import tempfile
import unittest
from pathlib import Path

from sandbox.shell import (
    ShellSession,
    get_shell_session,
    resolve_in_project,
    set_active_project_context,
    get_active_project_path,
    is_terminal_access_enabled,
)


class TestPathJailAndShell(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = str(Path(self.tmp.name).resolve())

    def tearDown(self):
        self.tmp.cleanup()

    def test_resolve_in_project_allows_valid_relative_paths(self):
        p = resolve_in_project(self.root, "sub/dir/file.py")
        self.assertTrue(str(p).startswith(self.root))
        self.assertEqual(p.name, "file.py")

    def test_resolve_in_project_blocks_parent_traversal(self):
        with self.assertRaises(PermissionError):
            resolve_in_project(self.root, "../../outside.txt")

    def test_resolve_in_project_blocks_outside_absolute_path(self):
        outside = Path(self.root).parent / "outside_secret.txt"
        with self.assertRaises(PermissionError):
            resolve_in_project(self.root, str(outside))

    def test_shell_executes_command_and_persists_cwd_inside_jail(self):
        sub = Path(self.root) / "subdir"
        sub.mkdir()
        session = ShellSession(self.root)
        out = session.execute_commands(["cd subdir", f'"{sys.executable}" -c "import os; print(os.getcwd())"'])
        self.assertIn("Changed directory to", out)
        self.assertIn("subdir", out)

    def test_shell_blocks_cd_outside_project_root(self):
        session = ShellSession(self.root)
        out = session.execute_commands(["cd .."])
        self.assertIn("blocked", out.lower())
        self.assertEqual(Path(session.cwd), Path(self.root))

    def test_shell_blocks_blacklisted_commands(self):
        session = ShellSession(self.root)
        out = session.execute_commands(["whoami"])
        self.assertIn("blocked", out.lower())

    def test_shell_background_process_returns_within_timeout(self):
        session = ShellSession(self.root, command_timeout=1.0)
        try:
            out = session.execute_commands([f'"{sys.executable}" -c "import time; time.sleep(10)"'])
            self.assertIn("[Background Process Started]", out)
        finally:
            session.shutdown()

    def test_context_vars_store_project_path_and_terminal_access(self):
        set_active_project_context(self.root, terminal_access=False, session_id="s1")
        self.assertEqual(get_active_project_path(), self.root)
        self.assertFalse(is_terminal_access_enabled())
        s1 = get_shell_session()
        self.assertEqual(Path(s1.project_root), Path(self.root))


if __name__ == "__main__":
    unittest.main()
