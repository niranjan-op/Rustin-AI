import os
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from agent.nodes import (
    coding_node,
    memory_update_node,
    orchestrator_llm_node,
    research_node,
    thinking_node,
)
from agent.states import AgentState
from core.models import orchestrator_read_tools, planner_tools, research_tools
from tools import coding_tools, non_coding_tools

# Per-phase ToolNodes so tool boundaries are enforced at runtime
orchestrator_tool_node = ToolNode(orchestrator_read_tools + non_coding_tools)
thinking_tool_node = ToolNode(planner_tools)
coding_tool_node = ToolNode(coding_tools)
research_tool_node = ToolNode(research_tools)

workflow = StateGraph(AgentState)

workflow.add_node("memory_update_node", memory_update_node)
workflow.add_node("orchestrator_llm", orchestrator_llm_node)
workflow.add_node("thinking_node", thinking_node)
workflow.add_node("coding_node", coding_node)
workflow.add_node("research_node", research_node)

workflow.add_node("orchestrator_tools", orchestrator_tool_node)
workflow.add_node("thinking_tools_node", thinking_tool_node)
workflow.add_node("coding_tools_node", coding_tool_node)
workflow.add_node("research_tools_node", research_tool_node)


def log_routing(msg: str) -> None:
    if os.environ.get("RUSTIN_DEBUG") != "1":
        return
    try:
        with open("router_debug.log", "a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass


_PHASE_TO_NODE = {
    "thinking": "thinking_node",
    "coder_thinking": "thinking_node",
    "coding": "coding_node",
    "research": "research_node",
    "orchestrating": "orchestrator_llm",
}


def route_from_memory(state: AgentState) -> str:
    phase = state.get("current_phase")
    return _PHASE_TO_NODE.get(phase, "orchestrator_llm")


def _make_llm_router(node_name: str, tool_node_name: str):
    def _router(state: AgentState) -> str:
        messages = state.get("messages", [])
        if messages:
            last_message = messages[-1]
            if getattr(last_message, "tool_calls", None):
                log_routing(f"{node_name} -> {tool_node_name} (phase={state.get('current_phase')})")
                return tool_node_name
        return END

    return _router


def _make_after_tools_router(default_node: str):
    def _router(state: AgentState) -> str:
        phase = state.get("current_phase")
        target = _PHASE_TO_NODE.get(phase, default_node)
        log_routing(f"tools({default_node}) -> {target}")
        return target

    return _router


workflow.add_edge(START, "memory_update_node")
workflow.add_conditional_edges("memory_update_node", route_from_memory)

workflow.add_conditional_edges("orchestrator_llm", _make_llm_router("orchestrator_llm", "orchestrator_tools"))
workflow.add_conditional_edges("orchestrator_tools", _make_after_tools_router("orchestrator_llm"))

workflow.add_conditional_edges("thinking_node", _make_llm_router("thinking_node", "thinking_tools_node"))
workflow.add_conditional_edges("thinking_tools_node", _make_after_tools_router("thinking_node"))

workflow.add_conditional_edges("coding_node", _make_llm_router("coding_node", "coding_tools_node"))
workflow.add_conditional_edges("coding_tools_node", _make_after_tools_router("coding_node"))

workflow.add_conditional_edges("research_node", _make_llm_router("research_node", "research_tools_node"))
workflow.add_conditional_edges("research_tools_node", _make_after_tools_router("research_node"))

app_graph = workflow.compile()
