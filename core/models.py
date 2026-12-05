import os
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from typing import Any, Callable, List, Optional

warnings.filterwarnings("ignore", message="coroutine 'ClientResponse.json' was never awaited")

from dotenv import load_dotenv
from pydantic import BaseModel, Field

from core.context_window import OLLAMA_NUM_CTX

from tools.coding_tools import (
    append_project_timeline,
    coding_tools,
    curl_fetch,
    git_log,
    git_status,
    list_directory,
    non_coding_tools,
    read_file_content,
    route_back_to_thinking,
    route_to_coder_thinking,
    route_to_coding,
    route_to_orchestrator,
    route_to_research,
    route_to_thinking,
    search_in_project,
    web_search,
    write_project_memory,
    write_tasks,
)

load_dotenv()

# Planner tools (single merged planning + spec step; keeps legacy routing tools for compatibility)
planner_tools = [
    route_to_coding,
    route_to_coder_thinking,
    route_back_to_thinking,
    route_to_research,
    git_status,
    git_log,
    list_directory,
    search_in_project,
    read_file_content,
    write_project_memory,
    write_tasks,
    append_project_timeline,
    web_search,
]
thinking_tools = planner_tools
coder_thinking_tools = planner_tools

orchestrator_read_tools = [
    route_to_thinking,
    route_to_research,
]

research_tools = [
    web_search,
    curl_fetch,
    search_in_project,
    read_file_content,
    route_to_orchestrator,
]


class AtomicFact(BaseModel):
    fact_key: str = Field(description="The key of the fact (e.g., name, university)")
    fact_value: str = Field(description="The value of the fact")
    category: str = Field(description="Category of the fact (e.g., user_profile, education)")


class MemoryExtractionResult(BaseModel):
    facts: List[AtomicFact] = Field(description="List of extracted atomic facts from the user's input")


class SessionLLMs:
    """Lazy per-session LLM bundle sharing 1 base client per API key across roles."""

    def __init__(
        self,
        provider: str,
        model_name: str,
        base_llm: Any = None,
        orchestrator_llm: Any = None,
        orchestrator_project_llm: Any = None,
        planner_llm: Any = None,
        thinking_llm: Any = None,
        coder_thinking_llm: Any = None,
        coding_llm: Any = None,
        research_llm: Any = None,
        welcome_message_llm: Any = None,
        memory_update_llm: Any = None,
        title_generator_llm: Any = None,
        client: Any = None,
        _base_factory: Optional[Callable[[], list[Any]]] = None,
    ):
        self.provider = provider
        self.model_name = model_name
        self.client = client
        self._base_factory = _base_factory
        self._lock = threading.RLock()
        self._base_models: Optional[list[Any]] = None
        self._roles: dict[str, Any] = {}
        explicit = {
            "base_llm": base_llm,
            "orchestrator_llm": orchestrator_llm,
            "orchestrator_project_llm": orchestrator_project_llm,
            "planner_llm": planner_llm,
            "thinking_llm": thinking_llm,
            "coder_thinking_llm": coder_thinking_llm,
            "coding_llm": coding_llm,
            "research_llm": research_llm,
            "welcome_message_llm": welcome_message_llm,
            "memory_update_llm": memory_update_llm,
            "title_generator_llm": title_generator_llm,
        }
        for name, val in explicit.items():
            if val is not None:
                self._roles[name] = val

    def _get_base_models(self) -> list[Any]:
        if self._base_models is not None:
            return self._base_models
        with self._lock:
            if self._base_models is None:
                if self._base_factory is None:
                    raise RuntimeError("SessionLLMs has no base factory or explicit role models.")
                self._base_models = self._base_factory()
            return self._base_models

    @staticmethod
    def _wrap_with_fallbacks(models: list[Any], transform: Optional[Callable[[Any], Any]] = None) -> Any:
        wrapped = [transform(m) for m in models] if transform else list(models)
        return wrapped[0].with_fallbacks(wrapped[1:]) if len(wrapped) > 1 else wrapped[0]

    def _get_or_build(self, role: str, transform: Optional[Callable[[Any], Any]] = None) -> Any:
        if role in self._roles:
            return self._roles[role]
        with self._lock:
            if role in self._roles:
                return self._roles[role]
            val = self._wrap_with_fallbacks(self._get_base_models(), transform)
            self._roles[role] = val
            return val

    @property
    def base_llm(self) -> Any:
        return self._get_or_build("base_llm")

    @property
    def orchestrator_llm(self) -> Any:
        return self._get_or_build("orchestrator_llm", lambda m: m.bind_tools(non_coding_tools))

    @property
    def orchestrator_project_llm(self) -> Any:
        return self._get_or_build(
            "orchestrator_project_llm",
            lambda m: m.bind_tools(orchestrator_read_tools + non_coding_tools),
        )

    @property
    def planner_llm(self) -> Any:
        return self._get_or_build("planner_llm", lambda m: m.bind_tools(planner_tools))

    @property
    def thinking_llm(self) -> Any:
        return self._roles["thinking_llm"] if "thinking_llm" in self._roles else self.planner_llm

    @property
    def coder_thinking_llm(self) -> Any:
        return self._roles["coder_thinking_llm"] if "coder_thinking_llm" in self._roles else self.planner_llm

    @property
    def coding_llm(self) -> Any:
        return self._get_or_build("coding_llm", lambda m: m.bind_tools(coding_tools))

    @property
    def research_llm(self) -> Any:
        return self._get_or_build("research_llm", lambda m: m.bind_tools(research_tools))

    @property
    def welcome_message_llm(self) -> Any:
        return self._get_or_build("welcome_message_llm", lambda m: m.bind(temperature=0.7))

    @property
    def memory_update_llm(self) -> Any:
        return self._get_or_build(
            "memory_update_llm",
            lambda m: m.with_structured_output(MemoryExtractionResult),
        )

    @property
    def title_generator_llm(self) -> Any:
        if "title_generator_llm" in self._roles:
            return self._roles["title_generator_llm"]
        if self.provider == "Ollama (Local)":
            return self._get_or_build("title_generator_llm", lambda m: m.bind(temperature=0.0, num_predict=15))
        if self.provider == "Gemini":
            return self._get_or_build(
                "title_generator_llm",
                lambda m: m.bind(temperature=0.0, max_output_tokens=20),
            )
        return self._get_or_build("title_generator_llm", lambda m: m.bind(temperature=0.0, max_tokens=20))


_BUNDLE_CACHE: dict[tuple, SessionLLMs] = {}
_MAX_CACHE_SIZE = 16


def _build_clients_parallel(factory, items: list) -> list[Any]:
    if len(items) <= 1:
        return [factory(items[0])]
    with ThreadPoolExecutor(max_workers=len(items)) as pool:
        return list(pool.map(factory, items))


def build_session_llms(settings: Optional[dict] = None) -> SessionLLMs:
    """Build (or reuse cached) lazy SessionLLMs sharing 1 base client per API key."""
    s = settings or {}
    provider = s.get("llm_provider", "Gemini")

    if provider == "OpenRouter":
        keys = [
            s.get("openrouter_api_key"),
            s.get("openrouter_api_key_2"),
            s.get("openrouter_api_key_3"),
            s.get("openrouter_api_key_4"),
        ]
        valid_keys = [k.strip() for k in keys if k and k.strip()]
        if not valid_keys and os.environ.get("OPENROUTER_API_KEY"):
            valid_keys = [os.environ["OPENROUTER_API_KEY"].strip()]
        model_name = s.get("openrouter_model_name", "anthropic/claude-3.5-sonnet")
        url = "https://openrouter.ai/api/v1"

        cache_key = (provider, model_name, tuple(valid_keys), url)
        cached = _BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached

        def _make_openrouter():
            from langchain_openai import ChatOpenAI

            client_keys = valid_keys or ["missing-key"]
            return _build_clients_parallel(
                lambda k: ChatOpenAI(
                    model=model_name,
                    temperature=0.5,
                    api_key=k,
                    base_url=url,
                    stream_chunk_timeout=None,
                    max_retries=1,
                ),
                client_keys,
            )

        bundle = SessionLLMs(provider=provider, model_name=model_name, _base_factory=_make_openrouter)

    elif provider == "Groq":
        key = (s.get("groq_api_key") or os.environ.get("GROQ_API_KEY", "")).strip()
        valid_keys = [key] if key else []
        model_name = s.get("groq_model", "llama-3.3-70b-versatile")
        url = "https://api.groq.com/openai/v1"

        cache_key = (provider, model_name, tuple(valid_keys), url)
        cached = _BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached

        def _make_groq():
            from langchain_openai import ChatOpenAI

            client_keys = valid_keys or ["missing-key"]
            return _build_clients_parallel(
                lambda k: ChatOpenAI(
                    model=model_name,
                    temperature=0.5,
                    api_key=k,
                    base_url=url,
                    stream_chunk_timeout=None,
                    max_retries=1,
                ),
                client_keys,
            )

        bundle = SessionLLMs(provider=provider, model_name=model_name, _base_factory=_make_groq)

    elif provider == "Ollama (Local)":
        base_url = s.get("ollama_base_url", "http://127.0.0.1:11434")
        model_name = s.get("ollama_model", "llama3.2:1b")

        cache_key = (provider, model_name, (), base_url)
        cached = _BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached

        def _make_ollama():
            from langchain_ollama import ChatOllama

            return [
                ChatOllama(
                    model=model_name,
                    temperature=0.5,
                    base_url=base_url,
                    num_ctx=OLLAMA_NUM_CTX,
                )
            ]

        bundle = SessionLLMs(provider=provider, model_name=model_name, _base_factory=_make_ollama)

    else:
        keys = [
            s.get("gemini_api_key"),
            s.get("gemini_api_key_2"),
            s.get("gemini_api_key_3"),
            s.get("gemini_api_key_4"),
        ]
        valid_keys = [k.strip() for k in keys if k and k.strip()]
        if not valid_keys and os.environ.get("GOOGLE_API_KEY"):
            valid_keys = [os.environ["GOOGLE_API_KEY"].strip()]
        model_name = s.get("gemini_model", "gemini-3.1-flash-lite")

        cache_key = ("Gemini", model_name, tuple(valid_keys), "")
        cached = _BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cached

        def _make_gemini():
            from langchain_google_genai import ChatGoogleGenerativeAI

            if valid_keys:
                return _build_clients_parallel(
                    lambda k: ChatGoogleGenerativeAI(
                        model=model_name,
                        temperature=0.5,
                        google_api_key=k,
                        max_retries=1,
                    ),
                    valid_keys,
                )
            return [ChatGoogleGenerativeAI(model=model_name, temperature=0.5, max_retries=1)]

        bundle = SessionLLMs(provider="Gemini", model_name=model_name, _base_factory=_make_gemini)

    if len(_BUNDLE_CACHE) >= _MAX_CACHE_SIZE:
        _BUNDLE_CACHE.pop(next(iter(_BUNDLE_CACHE)), None)
    _BUNDLE_CACHE[cache_key] = bundle
    return bundle


_active_llms_var: ContextVar[Optional[SessionLLMs]] = ContextVar("active_llms", default=None)
_default_llms: Optional[SessionLLMs] = None


def set_active_llms(bundle: SessionLLMs) -> None:
    global _default_llms
    _active_llms_var.set(bundle)
    if _default_llms is None:
        _default_llms = bundle


def get_active_llms() -> SessionLLMs:
    global _default_llms
    bundle = _active_llms_var.get()
    if bundle is not None:
        return bundle
    if _default_llms is None:
        _default_llms = build_session_llms({})
    return _default_llms


def update_gemini_models(api_keys, model_name: str) -> SessionLLMs:
    keys = [api_keys] if isinstance(api_keys, str) else list(api_keys or [])
    if keys and keys[0]:
        os.environ["GOOGLE_API_KEY"] = keys[0]
    settings = {
        "llm_provider": "Gemini",
        "gemini_model": model_name,
        "gemini_api_key": keys[0] if len(keys) > 0 else "",
        "gemini_api_key_2": keys[1] if len(keys) > 1 else "",
        "gemini_api_key_3": keys[2] if len(keys) > 2 else "",
        "gemini_api_key_4": keys[3] if len(keys) > 3 else "",
    }
    bundle = build_session_llms(settings)
    set_active_llms(bundle)
    global _default_llms
    _default_llms = bundle
    return bundle


def update_openrouter_models(api_keys, model_name: str) -> SessionLLMs:
    keys = [api_keys] if isinstance(api_keys, str) else list(api_keys or [])
    if keys and keys[0]:
        os.environ["OPENROUTER_API_KEY"] = keys[0]
    settings = {
        "llm_provider": "OpenRouter",
        "openrouter_model_name": model_name,
        "openrouter_api_key": keys[0] if len(keys) > 0 else "",
        "openrouter_api_key_2": keys[1] if len(keys) > 1 else "",
        "openrouter_api_key_3": keys[2] if len(keys) > 2 else "",
        "openrouter_api_key_4": keys[3] if len(keys) > 3 else "",
    }
    bundle = build_session_llms(settings)
    set_active_llms(bundle)
    global _default_llms
    _default_llms = bundle
    return bundle


def update_groq_models(api_key: str, model_name: str) -> SessionLLMs:
    if api_key:
        os.environ["GROQ_API_KEY"] = api_key
    bundle = build_session_llms({
        "llm_provider": "Groq",
        "groq_api_key": api_key,
        "groq_model": model_name,
    })
    set_active_llms(bundle)
    global _default_llms
    _default_llms = bundle
    return bundle


def update_ollama_models(base_url: str, model_name: str) -> SessionLLMs:
    bundle = build_session_llms({
        "llm_provider": "Ollama (Local)",
        "ollama_base_url": base_url,
        "ollama_model": model_name,
    })
    set_active_llms(bundle)
    global _default_llms
    _default_llms = bundle
    return bundle


_LLM_ATTRS = {
    "base_llm",
    "orchestrator_llm",
    "orchestrator_project_llm",
    "planner_llm",
    "thinking_llm",
    "coder_thinking_llm",
    "coding_llm",
    "research_llm",
    "welcome_message_llm",
    "memory_update_llm",
    "title_generator_llm",
    "client",
}


def __getattr__(name: str):
    if name in _LLM_ATTRS:
        return getattr(get_active_llms(), name)
    if name == "fast_llm":
        return get_active_llms().base_llm
    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")
