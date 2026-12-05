import os
from typing import Any, Optional

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

CLOUD_HISTORY_TOKENS = int(os.environ.get("RUSTIN_MAX_CONTEXT_TOKENS", "32000"))
OLLAMA_NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "8192"))
OLLAMA_HISTORY_TOKENS = OLLAMA_NUM_CTX - 2500
MAX_STORED_MESSAGES = int(os.environ.get("RUSTIN_MAX_STORED_MESSAGES", "200"))

TOOL_OUTPUT_TRUNCATE_CHARS = 2000
KEEP_FULL_TOOL_OUTPUTS = 6

_OMISSION_NOTE = HumanMessage(
    content=(
        "[SYSTEM NOTE] Earlier conversation was omitted to fit the context window. "
        "Rely on project memory/timeline for older details."
    )
)


def history_token_budget() -> int:
    """Return the prompt history token budget for the currently active LLM provider."""
    from core import models as md

    if md.get_active_llms().provider == "Ollama (Local)":
        return OLLAMA_HISTORY_TOKENS
    return CLOUD_HISTORY_TOKENS


def _extract_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "\n".join(parts)
    return str(content or "")


def _split_turns(messages: list[AnyMessage]) -> list[list[AnyMessage]]:
    """Group messages into turns starting at each HumanMessage."""
    turns: list[list[AnyMessage]] = []
    current: list[AnyMessage] = []
    for msg in messages:
        if isinstance(msg, HumanMessage) and current:
            turns.append(current)
            current = [msg]
        else:
            current.append(msg)
    if current:
        turns.append(current)
    return turns


def _shrink_tool_outputs(turn: list[AnyMessage]) -> list[AnyMessage]:
    """Truncate older ToolMessage bodies in a turn while keeping all messages intact."""
    tool_indices = [i for i, m in enumerate(turn) if isinstance(m, ToolMessage)]
    if len(tool_indices) <= KEEP_FULL_TOOL_OUTPUTS:
        return list(turn)

    cutoff = len(tool_indices) - KEEP_FULL_TOOL_OUTPUTS
    shrink_set = set(tool_indices[:cutoff])
    result: list[AnyMessage] = []
    for i, msg in enumerate(turn):
        if i in shrink_set and isinstance(msg.content, str) and len(msg.content) > TOOL_OUTPUT_TRUNCATE_CHARS:
            truncated = msg.content[:TOOL_OUTPUT_TRUNCATE_CHARS] + "\n...[truncated]"
            result.append(msg.model_copy(update={"content": truncated}))
        else:
            result.append(msg)
    return result


def trim_for_llm(
    messages: list[AnyMessage],
    budget: Optional[int] = None,
    prefix: Optional[list[AnyMessage]] = None,
) -> list[AnyMessage]:
    """Keep the current turn and as many recent whole turns as fit within the token budget."""
    budget = budget or history_token_budget()
    prefix_msgs = list(prefix or [])
    if not messages:
        return prefix_msgs

    if not any(isinstance(m, HumanMessage) for m in messages):
        tail = list(messages[-20:])
        while tail and isinstance(tail[0], ToolMessage):
            tail.pop(0)
        return prefix_msgs + tail

    turns = _split_turns(messages)
    current_turn = turns[-1]
    older_turns = turns[:-1]

    if count_tokens_approximately(prefix_msgs + current_turn) > budget:
        current_turn = _shrink_tool_outputs(current_turn)

    kept_older_turns: list[list[AnyMessage]] = []
    kept_older_flat: list[AnyMessage] = []
    dropped = False

    for turn in reversed(older_turns):
        candidate = prefix_msgs + turn + kept_older_flat + current_turn
        if count_tokens_approximately(candidate) <= budget:
            kept_older_turns.append(turn)
            kept_older_flat = turn + kept_older_flat
        else:
            dropped = True
            break

    if len(kept_older_turns) < len(older_turns):
        dropped = True

    out = list(prefix_msgs)
    if dropped:
        out.append(_OMISSION_NOTE)
    out.extend(kept_older_flat)
    out.extend(current_turn)
    return out


def compact_history(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Strip tool traces from completed turns and cap stored session history."""
    if not messages:
        return []

    turns = _split_turns(messages)
    compacted: list[AnyMessage] = []

    for turn in turns[:-1]:
        human_msg = turn[0] if isinstance(turn[0], HumanMessage) else None
        if human_msg is not None:
            compacted.append(human_msg)

        last_ai_text: Optional[str] = None
        for msg in reversed(turn):
            if isinstance(msg, AIMessage):
                text = _extract_text(msg.content)
                if text.strip():
                    last_ai_text = text
                    break
        if last_ai_text is not None:
            compacted.append(AIMessage(content=last_ai_text))

    compacted.extend(turns[-1])

    if len(compacted) > MAX_STORED_MESSAGES:
        compacted = compacted[-MAX_STORED_MESSAGES:]

    first_human = next((i for i, m in enumerate(compacted) if isinstance(m, HumanMessage)), None)
    if first_human is None:
        return []
    return compacted[first_human:]
