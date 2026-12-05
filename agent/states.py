import operator
from typing import Annotated, Optional, TypedDict

from langchain_core.messages import AnyMessage


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], operator.add]
    user_request: str
    user_profile: str
    learned_features: list
    response: str
    elements: list[dict]
    is_project: bool
    project_id: Optional[str]
    project_path: Optional[str]
    projet_path: Optional[str]  # legacy alias kept for backwards compatibility
    welcome_context: Optional[str]
    project_structure: Optional[str]
    plan_approved: bool
    current_phase: Optional[str]
    project_memory: Optional[str]
    pending_tasks: Optional[str]
    project_timeline: Optional[str]
    project_learned_features: Optional[list]
    enriched_user_prompt: Optional[str]
    implementation_plan: Optional[str]
    search_results: Optional[str]
