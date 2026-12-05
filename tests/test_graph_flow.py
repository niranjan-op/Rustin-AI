import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableLambda

from agent import graph as ag
from agent import nodes as an
from core import models as md


class TestGraphFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = str(Path(self.tmp.name).resolve())
        model_dir = Path(self.root) / ".model"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "project_memory.md").write_text("# Memory: Flask App", encoding="utf-8")
        (model_dir / "tasks.md").write_text("- [ ] Add /health route", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tool_nodes_enforce_per_phase_tool_restrictions(self):
        orch_tools = set(ag.orchestrator_tool_node.tools_by_name.keys())
        plan_tools = set(ag.thinking_tool_node.tools_by_name.keys())
        code_tools = set(ag.coding_tool_node.tools_by_name.keys())

        self.assertNotIn("create_file_to_wkng_dir", orch_tools)
        self.assertNotIn("execute_commands_terminal", orch_tools)
        self.assertNotIn("create_file_to_wkng_dir", plan_tools)
        self.assertIn("write_tasks", plan_tools)
        self.assertIn("create_file_to_wkng_dir", code_tools)

    def test_orchestrator_loads_project_context_from_project_path(self):
        captured_inputs = []

        def fake_orch(prompt_val):
            msgs = prompt_val.to_messages() if hasattr(prompt_val, "to_messages") else list(prompt_val)
            captured_inputs.extend(msgs)
            return AIMessage(content="Hello from orchestrator")

        dummy_bundle = md.SessionLLMs(
            provider="Test",
            model_name="test",
            base_llm=RunnableLambda(fake_orch),
            orchestrator_llm=RunnableLambda(fake_orch),
            orchestrator_project_llm=RunnableLambda(fake_orch),
            planner_llm=RunnableLambda(fake_orch),
            thinking_llm=RunnableLambda(fake_orch),
            coder_thinking_llm=RunnableLambda(fake_orch),
            coding_llm=RunnableLambda(fake_orch),
            research_llm=RunnableLambda(fake_orch),
            welcome_message_llm=RunnableLambda(fake_orch),
            memory_update_llm=RunnableLambda(fake_orch),
            title_generator_llm=RunnableLambda(fake_orch),
        )
        md.set_active_llms(dummy_bundle)

        state = {
            "messages": [HumanMessage(content="What tasks are pending?")],
            "user_request": "What tasks are pending?",
            "is_project": True,
            "project_path": self.root,
        }
        out = asyncio.run(an.orchestrator_llm_node(state))
        self.assertIn("Flask App", out.get("project_memory", ""))
        self.assertIn("Add /health route", out.get("pending_tasks", ""))

    def test_coding_node_folds_status_check_into_top_system_message_and_resets_phase(self):
        captured_msgs = []

        def fake_coder(prompt_val):
            msgs = prompt_val.to_messages() if hasattr(prompt_val, "to_messages") else list(prompt_val)
            captured_msgs.extend(msgs)
            return AIMessage(content="All tasks complete!")

        dummy_bundle = md.SessionLLMs(
            provider="Test",
            model_name="test",
            base_llm=RunnableLambda(fake_coder),
            orchestrator_llm=RunnableLambda(fake_coder),
            orchestrator_project_llm=RunnableLambda(fake_coder),
            planner_llm=RunnableLambda(fake_coder),
            thinking_llm=RunnableLambda(fake_coder),
            coder_thinking_llm=RunnableLambda(fake_coder),
            coding_llm=RunnableLambda(fake_coder),
            research_llm=RunnableLambda(fake_coder),
            welcome_message_llm=RunnableLambda(fake_coder),
            memory_update_llm=RunnableLambda(fake_coder),
            title_generator_llm=RunnableLambda(fake_coder),
        )
        md.set_active_llms(dummy_bundle)

        state = {
            "messages": [
                HumanMessage(content="Build it"),
                AIMessage(
                    content="",
                    tool_calls=[{"name": "create_file_to_wkng_dir", "args": {"name": "a.py", "content": "1"}, "id": "c1"}],
                ),
                ToolMessage(content="Successfully created a.py", name="create_file_to_wkng_dir", tool_call_id="c1"),
            ],
            "current_phase": "coding",
            "project_path": self.root,
        }
        out = asyncio.run(an.coding_node(state))
        # Must reset phase to orchestrating when done (no tool calls)
        self.assertEqual(out.get("current_phase"), "orchestrating")
        # Only the first message should be a SystemMessage (no trailing SystemMessage after ToolMessage)
        sys_indices = [i for i, m in enumerate(captured_msgs) if isinstance(m, SystemMessage)]
        self.assertEqual(sys_indices, [0])
        self.assertIn("[STATUS CHECK]", captured_msgs[0].content)

    def test_end_to_end_3_hop_flow_orchestrator_planner_coder(self):
        calls = []

        def fake_orch(_):
            calls.append("orchestrator")
            return AIMessage(
                content="",
                tool_calls=[{"name": "route_to_thinking", "args": {"reason": "Plan health endpoint"}, "id": "t1"}],
            )

        def fake_planner(_):
            calls.append("planner")
            return AIMessage(
                content="Blueprint: add /health",
                tool_calls=[{"name": "route_to_coding", "args": {"reason": "Ready to code"}, "id": "t2"}],
            )

        def fake_coder(_):
            calls.append("coder")
            return AIMessage(content="Implemented /health endpoint.")

        dummy_bundle = md.SessionLLMs(
            provider="Test",
            model_name="test",
            base_llm=RunnableLambda(fake_orch),
            orchestrator_llm=RunnableLambda(fake_orch),
            orchestrator_project_llm=RunnableLambda(fake_orch),
            planner_llm=RunnableLambda(fake_planner),
            thinking_llm=RunnableLambda(fake_planner),
            coder_thinking_llm=RunnableLambda(fake_planner),
            coding_llm=RunnableLambda(fake_coder),
            research_llm=RunnableLambda(fake_orch),
            welcome_message_llm=RunnableLambda(fake_orch),
            memory_update_llm=RunnableLambda(fake_orch),
            title_generator_llm=RunnableLambda(fake_orch),
        )
        md.set_active_llms(dummy_bundle)

        initial_state = {
            "messages": [HumanMessage(content="Add /health route")],
            "user_request": "Add /health route",
            "is_project": True,
            "project_path": self.root,
        }
        final_state = asyncio.run(ag.app_graph.ainvoke(initial_state))
        self.assertEqual(calls, ["orchestrator", "planner", "coder"])
        self.assertEqual(final_state.get("current_phase"), "orchestrating")


if __name__ == "__main__":
    unittest.main()
