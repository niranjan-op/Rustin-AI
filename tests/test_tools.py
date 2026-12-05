import sys
import tempfile
import unittest
from pathlib import Path

from sandbox.shell import set_active_project_context
from tools.coding_tools import (
    append_file_to_wkng_dir,
    append_project_timeline,
    coding_tools,
    create_file_to_wkng_dir,
    edit_file_in_wkng_dir,
    execute_commands_terminal,
    read_file_content,
    search_in_project,
    write_project_memory,
    write_tasks,
)


class TestCodingToolsJailed(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = str(Path(self.tmp.name).resolve())
        set_active_project_context(self.root, terminal_access=True, session_id="test_tools")

    def tearDown(self):
        self.tmp.cleanup()

    def test_file_tools_create_append_edit_read_search_inside_jail(self):
        res1 = create_file_to_wkng_dir.invoke({"name": "hello.py", "content": "x = 1\n"})
        self.assertIn("Successfully created", res1)

        res2 = append_file_to_wkng_dir.invoke({"name": "hello.py", "content": "y = 2\n"})
        self.assertIn("Successfully appended", res2)

        res3 = edit_file_in_wkng_dir.invoke({
            "name": "hello.py",
            "target_content": "x = 1",
            "replacement_content": "x = 42",
        })
        self.assertIn("Successfully edited", res3)

        read_out = read_file_content.invoke({"name": "hello.py", "start_line": 1, "end_line": 0})
        self.assertIn("x = 42", read_out)
        self.assertIn("y = 2", read_out)

        search_out = search_in_project.invoke({"keyword": "42", "file_extension": ".py"})
        self.assertIn("hello.py", search_out)

    def test_file_tools_block_path_traversal(self):
        res_create = create_file_to_wkng_dir.invoke({"name": "../escape.py", "content": "bad"})
        self.assertIn("Failed", res_create)
        self.assertIn("escapes project root", res_create)

        res_read = read_file_content.invoke({"name": "../escape.py"})
        self.assertIn("Error", res_read)
        self.assertIn("escapes project root", res_read)

        res_edit = edit_file_in_wkng_dir.invoke({
            "name": "../escape.py",
            "target_content": "a",
            "replacement_content": "b",
        })
        self.assertIn("Failed", res_edit)

    def test_model_memory_tools_write_to_active_project(self):
        self.assertEqual(write_project_memory.invoke({"content": "# Architecture"}), "Project memory updated.")
        self.assertEqual(write_tasks.invoke({"content": "- [ ] Task 1"}), "Tasks updated.")
        self.assertEqual(append_project_timeline.invoke({"entry": "Init"}), "Timeline updated.")
        self.assertTrue((Path(self.root) / ".model" / "project_memory.md").exists())
        self.assertTrue((Path(self.root) / ".model" / "tasks.md").exists())
        self.assertTrue((Path(self.root) / ".model" / "project_timeline.md").exists())

    def test_execute_commands_terminal_enforces_terminal_access_flag(self):
        set_active_project_context(self.root, terminal_access=False, session_id="test_tools")
        denied = execute_commands_terminal.invoke({"commands": ["echo hi"]})
        self.assertIn("disabled", denied.lower())

        set_active_project_context(self.root, terminal_access=True, session_id="test_tools")
        allowed = execute_commands_terminal.invoke({
            "commands": [f'"{sys.executable}" -c "print(12345)"']
        })
        self.assertIn("12345", allowed)

    def test_stop_node_server_removed_from_coding_tools(self):
        tool_names = {t.name for t in coding_tools}
        self.assertNotIn("stop_node_server", tool_names)


if __name__ == "__main__":
    unittest.main()
