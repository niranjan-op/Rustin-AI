import datetime
import json
import os as _os
import sqlite3
import uuid

from pathlib import Path
import sys
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate

from agent.states import AgentState
from core import models as md
from core.context_window import trim_for_llm
from core.prompts import (
    coding_node_prompt_text,
    memory_extract_llm_prompt,
    orchestrator_llm_prompt,
    orchestrator_project_llm_prompt,
    planner_node_prompt_text,
    research_node_prompt_text,
)
from sandbox.shell import get_active_project_path, is_terminal_access_enabled, set_active_project_context

_PROJECT_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
DB_PATH = _os.path.join(_PROJECT_ROOT, ".files", "test.db")
MAX_LOG_BYTES = 5 * 1024 * 1024


def debug_log_llm(node_name, result, input_messages=None, metadata=None):
    """Write LLM debug logs only when RUSTIN_DEBUG=1, rotating at 5 MB."""
    if _os.environ.get("RUSTIN_DEBUG") != "1":
        return
    out_file = _os.path.join(_PROJECT_ROOT, "model_run_log.md")
    try:
        if _os.path.exists(out_file) and _os.path.getsize(out_file) > MAX_LOG_BYTES:
            bak = out_file + ".bak"
            if _os.path.exists(bak):
                _os.remove(bak)
            _os.replace(out_file, bak)

        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(out_file, "a", encoding="utf-8") as f:
            f.write(f"## Node: `{node_name}` ({timestamp})\n\n")
            if metadata:
                f.write(f"Metadata: {metadata}\n\n")
            if hasattr(result, "content") and result.content:
                f.write(f"Output:\n```text\n{result.content}\n```\n\n")
            if hasattr(result, "tool_calls") and result.tool_calls:
                f.write(f"Tool Calls: {json.dumps(result.tool_calls, default=str)}\n\n")
            f.write("---\n\n")
    except Exception:
        pass


def _get_directory_tree(path: str, prefix: str = "", max_depth: int = 4, _depth: int = 0) -> str:
    if _depth >= max_depth or not path or not _os.path.exists(path):
        return ""

    ignore_dirs = {".git", "__pycache__", "venv", ".venv", "node_modules", ".files", "build", "dist", ".model"}
    try:
        entries = sorted(_os.listdir(path))
    except Exception:
        return ""

    entries = [e for e in entries if e not in ignore_dirs]
    tree = ""
    for i, entry in enumerate(entries):
        is_last = i == len(entries) - 1
        connector = "`-- " if is_last else "|-- "
        tree += prefix + connector + entry + "\n"
        full_path = _os.path.join(path, entry)
        if _os.path.isdir(full_path):
            extension = "    " if is_last else "|   "
            tree += _get_directory_tree(full_path, prefix=prefix + extension, max_depth=max_depth, _depth=_depth + 1)
    return tree


def _resolve_state_project_path(state: AgentState) -> str | None:
    path = state.get("project_path") or state.get("projet_path") or get_active_project_path()
    if path and path not in ("undefined", "null", "None") and _os.path.exists(path):
        return path
    return None


def _load_project_context(state: AgentState) -> dict:
    """Read project directory tree and .model/ files fresh from project_path."""
    updates: dict = {}
    project_path = _resolve_state_project_path(state)
    if not project_path:
        return updates

    set_active_project_context(project_path, terminal_access=is_terminal_access_enabled())
    updates["project_path"] = project_path
    updates["project_structure"] = _get_directory_tree(project_path)

    model_dir = _os.path.join(project_path, ".model")
    _os.makedirs(model_dir, exist_ok=True)

    file_map = {
        "project_memory": "project_memory.md",
        "pending_tasks": "tasks.md",
        "project_timeline": "project_timeline.md",
    }
    for state_key, filename in file_map.items():
        fpath = Path(model_dir) / filename
        if fpath.exists():
            try:
                content = fpath.read_text(encoding="utf-8", errors="ignore").strip()
                if content:
                    updates[state_key] = content
            except Exception:
                pass

    ll_path = Path(model_dir) / "learned_lessons.md"
    if ll_path.exists():
        try:
            ll_content = ll_path.read_text(encoding="utf-8", errors="ignore").strip()
            if ll_content:
                updates["project_learned_features"] = [ll_content]
        except Exception:
            pass

    return updates


def _build_project_context_block(state: AgentState, updates: dict | None = None) -> str:
    merged = {**state, **(updates or {})}
    parts = []
    if merged.get("implementation_plan"):
        parts.append(f"[IMPLEMENTATION PLAN]:\n{merged['implementation_plan']}")
    if merged.get("project_structure"):
        parts.append(f"[PROJECT DIRECTORY STRUCTURE]:\n{merged['project_structure']}")
    if merged.get("project_memory"):
        parts.append(f"[PROJECT MEMORY]:\n{merged['project_memory']}")
    if merged.get("pending_tasks"):
        parts.append(f"[PENDING TASKS]:\n{merged['pending_tasks']}")
    if merged.get("project_timeline"):
        parts.append(f"[PROJECT TIMELINE]:\n{merged['project_timeline']}")
    if merged.get("project_learned_features"):
        parts.append(f"[LEARNED LESSONS]:\n{merged['project_learned_features']}")
    return "\n\n".join(parts)


async def thinking_node(state: AgentState):
    """Unified Planner & Spec Node (merges old thinking_node and coder_thinking_node)."""
    messages = list(state.get("messages", []))
    ctx_updates = _load_project_context(state)
    context_block = _build_project_context_block(state, ctx_updates)
    system_prompt = planner_node_prompt_text + ("\n\n" + context_block if context_block else "")

    prompt = ChatPromptTemplate.from_messages([
        SystemMessage(content=system_prompt),
        ("placeholder", "{messages}"),
    ])

    llms = md.get_active_llms()
    chain = prompt | llms.planner_llm
    result = await chain.ainvoke({"messages": trim_for_llm(messages)})
    debug_log_llm("thinking_node", result, input_messages=messages)

    target_phase = None
    if hasattr(result, "tool_calls") and result.tool_calls:
        for call in result.tool_calls:
            if call["name"] in ("route_to_coding", "route_to_coder_thinking"):
                target_phase = "coding"
                break
            elif call["name"] == "route_to_research":
                target_phase = "research"
                break
            elif call["name"] == "route_back_to_thinking":
                target_phase = "thinking"
                break

    out = {
        **ctx_updates,
        "messages": [result],
        "response": result.content,
    }
    if result.content:
        out["implementation_plan"] = result.content
    if target_phase:
        out["current_phase"] = target_phase
    return out


planner_node = thinking_node
coder_thinking_node = thinking_node


async def coding_node(state: AgentState):
    messages = list(state.get("messages", []))
    ctx_updates = _load_project_context(state)
    context_block = _build_project_context_block(state, ctx_updates)

    # Fold completed-tools status check into the single top SystemMessage
    completed_tools = [m.name or "unknown_tool" for m in messages if isinstance(m, ToolMessage)]
    has_recent_tool_results = any(isinstance(m, ToolMessage) for m in messages[-10:])

    status_section = ""
    if has_recent_tool_results:
        completed_summary = ", ".join(completed_tools) if completed_tools else "none yet"
        status_section = (
            f"\n\n[STATUS CHECK] Tools already executed so far in this task: [{completed_summary}]. "
            "Identify which steps are DONE and execute ALL remaining independent tools for the next phase in THIS response. "
            "Do NOT repeat tools that are already done. "
            "If all phases are complete, call write_project_memory + append_project_timeline + write_tasks + git_add_and_commit together, then send a final summary."
        )

    system_prompt = (
        coding_node_prompt_text
        + ("\n\n" + context_block if context_block else "")
        + status_section
    )

    prompt = ChatPromptTemplate.from_messages([
        SystemMessage(content=system_prompt),
        ("placeholder", "{messages}"),
    ])

    llms = md.get_active_llms()
    chain = prompt | llms.coding_llm
    result = await chain.ainvoke({"messages": trim_for_llm(messages)})
    debug_log_llm("coding_node", result, input_messages=messages)

    tool_calls = getattr(result, "tool_calls", None) or []
    target_phase = None
    for call in tool_calls:
        if call["name"] in ("route_to_coder_thinking", "route_back_to_thinking"):
            target_phase = "thinking"
            break

    # When coding finishes (no tool calls), reset phase to orchestrating so next user message doesn't get stuck in coding
    if not tool_calls:
        target_phase = "orchestrating"

    out = {**ctx_updates, "messages": [result], "response": result.content}
    if target_phase:
        out["current_phase"] = target_phase
    return out


async def generate_welcome_tasks(user_id: str) -> str:
    return "Welcome back. What shall we work on today?"


def fallback_chat_title(text: str, max_words: int = 6) -> str:
    """Fast deterministic fallback title from the first words of the user's message."""
    cleaned = " ".join((text or "").replace("\n", " ").replace("#", "").replace("`", "").split()).strip()
    if not cleaned:
        return "New Chat"
    words = cleaned.split()[:max_words]
    return " ".join(words)[:60].strip(".,:;!?\"'") or "New Chat"


def _fetch_user_facts(user_id: str, db_path: str = DB_PATH) -> list[dict]:
    if not _os.path.exists(db_path):
        return []
    conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT fact_key, fact_value, category FROM atomic_facts WHERE user_id = ?",
            (user_id,),
        )
        return [{"fact_key": r[0], "fact_value": r[1], "category": r[2]} for r in cursor.fetchall()]
    except Exception:
        return []
    finally:
        conn.close()


async def extract_and_save_memory_background(user_id: str, messages: list, db_path: str = DB_PATH) -> None:
    """Background task to extract user profile facts after the reply finishes streaming."""
    if not messages or not _os.path.exists(db_path):
        return

    existing_memories = _fetch_user_facts(user_id, db_path=db_path)
    recent_messages = messages[-5:]
    chat_context = ""
    for m in recent_messages:
        role = "User" if isinstance(m, HumanMessage) else "AI"
        content = getattr(m, "content", "")
        if isinstance(content, str) and content.strip():
            chat_context += f"{role}: {content[:500]}\n\n"

    if not chat_context.strip():
        return

    combined_input = f"Existing memories:\n{existing_memories}\n\nRecent Conversation Context:\n{chat_context}"
    llms = md.get_active_llms()
    chain = memory_extract_llm_prompt | llms.memory_update_llm

    try:
        result = await chain.ainvoke({"memories": [HumanMessage(content=combined_input)]})
        debug_log_llm("memory_update_background", result)
        facts = getattr(result, "facts", []) or []
        if not facts:
            return

        conn = sqlite3.connect(db_path, timeout=10.0)
        try:
            cursor = conn.cursor()
            sql = """
            INSERT INTO atomic_facts (id, user_id, fact_key, fact_value, category)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id, fact_key) DO UPDATE SET
                fact_value=excluded.fact_value,
                category=excluded.category,
                last_updated=CURRENT_TIMESTAMP
            """
            data = [(str(uuid.uuid4()), user_id, f.fact_key, f.fact_value, f.category) for f in facts]
            cursor.executemany(sql, data)
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


async def memory_update_node(state: AgentState):
    """Fast non-blocking pass that loads existing user facts from SQLite (<1ms, 0 LLM calls)."""
    user_id = "1"
    if "chainlit" in sys.modules:
        try:
            from chainlit.context import context

            if context and context.session and context.session.user:
                user_id = context.session.user.identifier
        except Exception:
            pass

    existing_memories = _fetch_user_facts(user_id)
    state_updates: dict = {"learned_features": existing_memories}

    if state.get("current_phase") == "coding" and state.get("user_request"):
        state_updates["current_phase"] = "thinking"

    return state_updates


async def orchestrator_llm_node(state: AgentState):
    is_project = state.get("is_project", False)
    user_profile = state.get("learned_features", [])
    welcome_context = state.get("welcome_context", "")

    state_updates: dict = {}
    context_parts = []

    if is_project:
        state_updates = _load_project_context(state)
        merged = {**state, **state_updates}
        if merged.get("project_structure"):
            context_parts.append(
                f"[PROJECT DIRECTORY STRUCTURE]:\n{merged['project_structure']}\n(Use this to understand the current files without needing to run ls)"
            )
        if merged.get("project_memory"):
            context_parts.append(f"[PROJECT MEMORY]:\n{merged['project_memory']}")
        if merged.get("pending_tasks"):
            context_parts.append(
                f"[PENDING TASKS - NOTIFY USER]:\n{merged['pending_tasks']}\nIMPORTANT: Mention pending tasks from the previous session."
            )
        if merged.get("project_timeline"):
            context_parts.append(f"[PROJECT TIMELINE]:\n{merged['project_timeline']}")
        if merged.get("project_learned_features"):
            context_parts.append(f"[LEARNED LESSONS]:\n{merged['project_learned_features']}")

    if user_profile:
        context_parts.append(f"[USER PROFILE MEMORIES]:\n{user_profile}")

    profile_msg = [HumanMessage(content="[SYSTEM CONTEXT]\n" + "\n\n".join(context_parts))] if context_parts else []
    welcome_msg_list = [AIMessage(content=welcome_context)] if welcome_context else []

    terminal_access = is_terminal_access_enabled()
    if "chainlit" in sys.modules:
        try:
            import chainlit as cl

            settings = cl.user_session.get("settings")
            if isinstance(settings, dict) and "terminal_access" in settings:
                terminal_access = bool(settings["terminal_access"])
        except Exception:
            pass

    llms = md.get_active_llms()
    user_query = state.get("user_request", "")
    messages = state.get("messages", [])
    invocation_messages = trim_for_llm(messages, prefix=profile_msg + welcome_msg_list)

    if is_project and terminal_access:
        chain = orchestrator_project_llm_prompt | llms.orchestrator_project_llm
        result = await chain.ainvoke({"user_query": user_query, "messages": invocation_messages})
        debug_log_llm("orchestrator_project_llm_node", result, input_messages=invocation_messages)
    else:
        chain = orchestrator_llm_prompt | llms.orchestrator_llm
        result = await chain.ainvoke({"user_query": user_query, "messages": invocation_messages})
        debug_log_llm("orchestrator_llm_node", result, input_messages=invocation_messages)

    target_phase = None
    if hasattr(result, "tool_calls") and result.tool_calls:
        for call in result.tool_calls:
            if call["name"] == "route_to_thinking":
                target_phase = "thinking"
                break
            elif call["name"] == "route_to_research":
                target_phase = "research"
                break

    out = {**state_updates, "messages": [result], "response": result.content}
    if target_phase:
        out["current_phase"] = target_phase
    return out


async def research_node(state: AgentState):
    messages = list(state.get("messages", []))
    ctx_updates = _load_project_context(state)
    merged = {**state, **ctx_updates}

    context_parts = []
    if merged.get("search_results"):
        context_parts.append(f"[SEARCH RESULTS]:\n{merged['search_results']}")
    if merged.get("project_structure"):
        context_parts.append(f"[PROJECT DIRECTORY STRUCTURE]:\n{merged['project_structure']}")

    context_block = "\n\n".join(context_parts) if context_parts else ""
    system_prompt = research_node_prompt_text + ("\n\n" + context_block if context_block else "")

    prompt = ChatPromptTemplate.from_messages([
        SystemMessage(content=system_prompt),
        ("placeholder", "{messages}"),
    ])

    llms = md.get_active_llms()
    chain = prompt | llms.research_llm
    result = await chain.ainvoke({"messages": trim_for_llm(messages)})
    debug_log_llm("research_node", result, input_messages=messages)

    target_phase = None
    state_updates = {**ctx_updates, "messages": [result], "response": result.content}

    if hasattr(result, "tool_calls") and result.tool_calls:
        for call in result.tool_calls:
            if call["name"] == "route_to_orchestrator":
                target_phase = "orchestrating"
                reason = call["args"].get("reason", "")
                if reason:
                    state_updates["search_results"] = reason
                break

    if target_phase:
        state_updates["current_phase"] = target_phase

    return state_updates
