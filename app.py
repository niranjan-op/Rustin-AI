import asyncio
import base64
import os
import sqlite3
import urllib.parse
from contextvars import ContextVar
from typing import List, Optional

import chainlit as cl
from chainlit.context import get_context
from chainlit.data.sql_alchemy import SQLAlchemyDataLayer
from chainlit.data.storage_clients.base import BaseStorageClient
from chainlit.input_widget import Select, Switch, TextInput
from chainlit.server import app as fastapi_app
from chainlit.types import ThreadDict
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

import api.projects  # noqa: F401 — registers FastAPI routes on import
from agent.graph import app_graph
from agent.nodes import (
    extract_and_save_memory_background,
    fallback_chat_title,
    generate_welcome_tasks,
)
from core import api_key_store
from core import models as md
from core import prompts as prompt
from core.context_window import MAX_STORED_MESSAGES, compact_history
from db.database import init_sqlite_db
from sandbox.docker_sandbox import ensure_image, is_docker_installed, is_docker_running
from sandbox.shell import set_active_project_context, shutdown_all_sessions, shutdown_session

DB_FILE = ".files/test.db"
os.makedirs(".files", exist_ok=True)
init_sqlite_db(DB_FILE)

active_project_var: ContextVar[Optional[str]] = ContextVar("active_project_var", default=None)


def _lookup_project_path(project_id: Optional[str]) -> Optional[str]:
    if not project_id or project_id in ("__none__", "NO_CONTEXT", "undefined", "null", "None"):
        return None
    try:
        conn = sqlite3.connect(DB_FILE)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT path FROM projects WHERE id = ?", (project_id,))
            row = cursor.fetchone()
            return row[0] if row and row[0] else None
        finally:
            conn.close()
    except Exception:
        return None


def _cookie_from_session(session, cookie_name: str = "active_project_id") -> Optional[str]:
    """Read a cookie value from Chainlit WebsocketSession.environ or fallback header dicts."""
    if not session:
        return None
    cookie_sources: list[str] = []
    environ = getattr(session, "environ", None)
    if isinstance(environ, dict):
        for key in ("HTTP_COOKIE", "http_cookie", "cookie", "Cookie"):
            val = environ.get(key)
            if isinstance(val, str) and val:
                cookie_sources.append(val)
        asgi_scope = environ.get("asgi.scope")
        if isinstance(asgi_scope, dict):
            for name, val in asgi_scope.get("headers", []):
                if name == b"cookie" and isinstance(val, (bytes, bytearray)):
                    cookie_sources.append(val.decode("utf-8", errors="ignore"))

    for attr in ("client_headers", "env"):
        headers = getattr(session, attr, None)
        if isinstance(headers, dict):
            for key in ("cookie", "Cookie", "HTTP_COOKIE"):
                val = headers.get(key)
                if isinstance(val, str) and val:
                    cookie_sources.append(val)

    for cookie_str in cookie_sources:
        for cookie in cookie_str.split(";"):
            parts = cookie.strip().split("=")
            if len(parts) >= 2 and parts[0] == cookie_name:
                return urllib.parse.unquote("=".join(parts[1:]))
    return None


def _current_user_id() -> str:
    try:
        user = cl.user_session.get("user")
        if user and getattr(user, "identifier", None):
            return user.identifier
    except Exception:
        pass
    try:
        ctx = get_context()
        if ctx and ctx.session and ctx.session.user:
            return ctx.session.user.identifier
    except Exception:
        pass
    return "1"


def _llm_config_key(settings: Optional[dict]) -> tuple:
    s = settings or {}
    provider = s.get("llm_provider", "Gemini")
    if provider == "Gemini":
        return (
            provider,
            s.get("gemini_model", "gemini-3.5-flash"),
            tuple(
                (s.get(k) or "").strip()
                for k in ("gemini_api_key", "gemini_api_key_2", "gemini_api_key_3", "gemini_api_key_4")
            ),
            "",
        )
    if provider == "OpenRouter":
        return (
            provider,
            s.get("openrouter_model_name", "anthropic/claude-3.5-sonnet"),
            tuple(
                (s.get(k) or "").strip()
                for k in (
                    "openrouter_api_key",
                    "openrouter_api_key_2",
                    "openrouter_api_key_3",
                    "openrouter_api_key_4",
                )
            ),
            "",
        )
    if provider == "Groq":
        return (
            provider,
            s.get("groq_model", "llama-3.3-70b-versatile"),
            ((s.get("groq_api_key") or "").strip(),),
            "",
        )
    return (
        provider,
        s.get("ollama_model", "llama3.2:1b"),
        (),
        s.get("ollama_base_url", "http://127.0.0.1:11434"),
    )


def _ensure_session_llms(settings: Optional[dict] = None) -> md.SessionLLMs:
    if settings is None:
        settings = cl.user_session.get("settings") or {}
    bundle = md.build_session_llms(settings)
    cl.user_session.set("session_llms", bundle)
    md.set_active_llms(bundle)
    return bundle


async def _ensure_session_llms_async(settings: Optional[dict] = None) -> md.SessionLLMs:
    if settings is None:
        settings = cl.user_session.get("settings") or {}
    bundle = await asyncio.to_thread(md.build_session_llms, settings)
    cl.user_session.set("session_llms", bundle)
    md.set_active_llms(bundle)
    return bundle


class ContextVarMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
        if scope["type"] in ("http", "websocket"):
            cookie_header = next(
                (val for name, val in scope.get("headers", []) if name == b"cookie"),
                b"",
            )
            cookie_str = cookie_header.decode("utf-8", errors="ignore")
            project_id = None
            for cookie in cookie_str.split(";"):
                parts = cookie.strip().split("=")
                if len(parts) >= 2 and parts[0] == "active_project_id":
                    project_id = urllib.parse.unquote("=".join(parts[1:]))
                    break

            token_id = active_project_var.set(project_id)
            try:
                await self.app(scope, receive, send)
            finally:
                active_project_var.reset(token_id)
        else:
            await self.app(scope, receive, send)


fastapi_app.add_middleware(ContextVarMiddleware)


@fastapi_app.on_event("shutdown")
def shutdown_event():
    shutdown_all_sessions()


connection_string = f"sqlite+aiosqlite:///./{DB_FILE}"
STORAGE_DIR = os.path.join(os.getcwd(), "public")
os.makedirs(STORAGE_DIR, exist_ok=True)


class LocalBlobClient(BaseStorageClient):
    async def init(self):
        pass

    async def upload_file(
        self,
        object_key: str,
        data: bytes | str = b"",
        mime: str = "application/octet-stream",
        overwrite: bool = True,
        **kwargs,
    ):
        if not data:
            raise ValueError("No file data provided to upload_file")

        file_path = os.path.join(STORAGE_DIR, object_key)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)

        mode = "wb" if isinstance(data, bytes) else "w"
        with open(file_path, mode) as f:
            f.write(data)
        clean_key = object_key.replace("\\", "/")
        return {"object_key": object_key, "url": f"/public/{clean_key}"}

    async def get_read_url(self, object_key: str):
        clean_key = object_key.replace("\\", "/")
        return f"/public/{clean_key}"

    async def delete_file(self, object_key: str):
        file_path = os.path.join(STORAGE_DIR, object_key)
        if os.path.exists(file_path):
            os.remove(file_path)
            return True
        return False

    async def close(self):
        pass


class CustomSQLAlchemyDataLayer(SQLAlchemyDataLayer):
    pending_project_links: dict = {}

    def _get_active_project_id(self) -> str | None:
        project_id = active_project_var.get()
        if project_id is not None:
            return project_id

        try:
            context = get_context()
            if not context or not context.session:
                return "NO_CONTEXT"
            headers = context.session.client_headers
            cookie_str = headers.get("cookie", headers.get("Cookie", ""))
            for cookie in cookie_str.split(";"):
                parts = cookie.strip().split("=")
                if len(parts) >= 2 and parts[0] == "active_project_id":
                    return urllib.parse.unquote("=".join(parts[1:]))
            return _cookie_from_session(context.session, "active_project_id")
        except Exception:
            return "NO_CONTEXT"
        return None

    async def _link_thread_to_project(self, thread_id: str):
        if not thread_id:
            return

        project_id = self.pending_project_links.get(thread_id)
        if project_id is None:
            project_id = self._get_active_project_id()

        if project_id == "NO_CONTEXT":
            return

        db_project_id = project_id if project_id else "__none__"
        try:
            query = "UPDATE threads SET project_id = :project_id WHERE id = :thread_id"
            await self.execute_sql(
                query=query,
                parameters={"project_id": db_project_id, "thread_id": thread_id},
            )
        except Exception:
            pass

    async def update_thread(
        self,
        thread_id: str,
        name: Optional[str] = None,
        user_id: Optional[str] = None,
        metadata: Optional[dict] = None,
        tags: Optional[List[str]] = None,
    ):
        res = await super().update_thread(
            thread_id=thread_id,
            name=name,
            user_id=user_id,
            metadata=metadata,
            tags=tags,
        )
        if thread_id:
            await self._link_thread_to_project(thread_id)
        return res

    async def get_all_user_threads(
        self,
        user_id: Optional[str] = None,
        thread_id: Optional[str] = None,
    ) -> Optional[List[ThreadDict]]:
        if thread_id:
            return await super().get_all_user_threads(user_id=user_id, thread_id=thread_id)

        active_project_id = self._get_active_project_id()
        all_threads: Optional[List[ThreadDict]] = await super().get_all_user_threads(
            user_id=user_id, thread_id=None
        )
        if not isinstance(all_threads, list):
            return all_threads

        try:
            conn = sqlite3.connect(DB_FILE)
            try:
                cursor = conn.cursor()
                if active_project_id and active_project_id != "NO_CONTEXT":
                    cursor.execute(
                        "SELECT id FROM threads WHERE project_id = ?",
                        (active_project_id,),
                    )
                else:
                    cursor.execute(
                        "SELECT id FROM threads WHERE project_id = '__none__' OR project_id IS NULL"
                    )
                matching_ids = {row[0] for row in cursor.fetchall()}
            finally:
                conn.close()
        except Exception:
            matching_ids = {t["id"] for t in all_threads}

        return [t for t in all_threads if t["id"] in matching_ids]


@cl.data_layer
def get_data_layer():
    return CustomSQLAlchemyDataLayer(
        conninfo=connection_string, storage_provider=LocalBlobClient()
    )


@cl.password_auth_callback
async def auth_callback(username: str, password: str):
    user = cl.User(identifier=username)
    await get_data_layer().create_user(user)
    return user


async def update_settings_widgets(is_project: bool, current_settings: dict = None):
    settings_list = []

    if current_settings is None:
        current_settings = cl.user_session.get("settings") or {}

    if is_project:
        initial_terminal = current_settings.get("terminal_access", True)
        settings_list.append(
            Switch(
                id="terminal_access",
                label="Terminal Access to Agent",
                initial=initial_terminal,
            )
        )
        current_settings["terminal_access"] = initial_terminal
    else:
        current_settings["terminal_access"] = False

    if is_docker_installed():
        initial_docker = bool(current_settings.get("use_docker_sandbox", False))
        settings_list.append(
            Switch(
                id="use_docker_sandbox",
                label="Use Docker Sandbox (Strict Isolation)",
                initial=initial_docker,
            )
        )
        current_settings["use_docker_sandbox"] = initial_docker
    else:
        current_settings["use_docker_sandbox"] = False

    provider = current_settings.get("llm_provider", "Gemini")
    providers = ["Gemini", "OpenRouter", "Groq", "Ollama (Local)"]
    settings_list.append(
        Select(
            id="llm_provider",
            label="LLM Provider",
            values=providers,
            initial_index=providers.index(provider) if provider in providers else 0,
        )
    )

    if provider == "Gemini":
        for idx, key_id in enumerate(
            ("gemini_api_key", "gemini_api_key_2", "gemini_api_key_3", "gemini_api_key_4"), start=1
        ):
            settings_list.append(
                TextInput(
                    id=key_id,
                    label=f"Gemini API Key {idx}",
                    initial=current_settings.get(key_id, ""),
                )
            )
        models = current_settings.get(
            "gemini_model_options",
            ["gemini-3.5-flash", "gemini-3.1-pro", "gemini-3.1-flash-lite"],
        )
        current_model = current_settings.get("gemini_model", "gemini-3.5-flash")
        settings_list.append(
            Select(
                id="gemini_model",
                label="Gemini Model",
                values=models,
                initial_index=models.index(current_model) if current_model in models else 0,
            )
        )
    elif provider == "OpenRouter":
        for idx, key_id in enumerate(
            ("openrouter_api_key", "openrouter_api_key_2", "openrouter_api_key_3", "openrouter_api_key_4"),
            start=1,
        ):
            settings_list.append(
                TextInput(
                    id=key_id,
                    label=f"OpenRouter API Key {idx}",
                    initial=current_settings.get(key_id, ""),
                )
            )
        settings_list.append(
            TextInput(
                id="openrouter_model_name",
                label="OpenRouter Model",
                initial=current_settings.get("openrouter_model_name", "anthropic/claude-3.5-sonnet"),
            )
        )
    elif provider == "Groq":
        settings_list.append(
            TextInput(
                id="groq_api_key",
                label="Groq API Key",
                initial=current_settings.get("groq_api_key", ""),
            )
        )
        groq_models = current_settings.get(
            "groq_model_options",
            [
                "llama-3.3-70b-versatile",
                "llama-3.1-8b-instant",
                "gemma2-9b-it",
                "mixtral-8x7b-32768",
            ],
        )
        current_groq_model = current_settings.get("groq_model", "llama-3.3-70b-versatile")
        settings_list.append(
            Select(
                id="groq_model",
                label="Groq Model",
                values=groq_models,
                initial_index=groq_models.index(current_groq_model) if current_groq_model in groq_models else 0,
            )
        )
    elif provider == "Ollama (Local)":
        settings_list.append(
            TextInput(
                id="ollama_base_url",
                label="Ollama Server URL",
                initial=current_settings.get("ollama_base_url", "http://127.0.0.1:11434"),
            )
        )
        settings_list.append(
            TextInput(
                id="ollama_model",
                label="Ollama Model Name",
                initial=current_settings.get("ollama_model", "llama3.2:1b"),
            )
        )
        settings_list.append(
            Switch(
                id="ollama_auto_start",
                label="Auto-start Ollama server",
                initial=current_settings.get("ollama_auto_start", True),
            )
        )

    settings = await cl.ChatSettings(settings_list).send()
    if isinstance(settings, dict):
        current_settings.update(settings)

    cl.user_session.set("settings", current_settings)
    return current_settings


@cl.on_chat_start
async def on_start_chat():
    is_project_initial = False
    project_path = None
    thread_id = "default"
    try:
        context = get_context()
        if context and context.session:
            thread_id = context.session.thread_id or "default"
            data_layer = cl.data._data_layer
            if hasattr(data_layer, "_get_active_project_id"):
            data_layer = cl.data.get_data_layer() or getattr(cl.data, "_data_layer", None)
            project_id = None
            if data_layer and hasattr(data_layer, "_get_active_project_id"):
                project_id = data_layer._get_active_project_id()
                if project_id and project_id not in ("NO_CONTEXT", "__none__"):
                    is_project_initial = True
            if not project_id or project_id == "NO_CONTEXT":
                project_id = _cookie_from_session(context.session, "active_project_id")
            if project_id and project_id not in ("NO_CONTEXT", "__none__"):
                is_project_initial = True
                if data_layer and hasattr(data_layer, "pending_project_links"):
                    data_layer.pending_project_links[thread_id] = project_id
                    project_path = _lookup_project_path(project_id)
                project_path = _lookup_project_path(project_id)
    except Exception:
        pass

    user_id = _current_user_id()
    saved_settings = api_key_store.load_all_saved_settings(user_id)
    settings = await update_settings_widgets(is_project_initial, saved_settings)
    await _ensure_session_llms_async(settings)

    set_active_project_context(
        project_path,
        terminal_access=settings.get("terminal_access", is_project_initial),
        session_id=thread_id,
        use_docker=bool(settings.get("use_docker_sandbox", False)) if is_project_initial else False,
    )
    cl.user_session.set("project_path", project_path)

    welcome_msg = await generate_welcome_tasks(user_id)
    cl.user_session.set("welcome_context", welcome_msg)


@cl.on_chat_end
async def on_end_chat():
    try:
        context = get_context()
        if context and context.session and context.session.thread_id:
            shutdown_session(context.session.thread_id)
    except Exception:
        pass


@cl.on_chat_resume
async def on_chat_resume(thread: ThreadDict):
    thread_id = thread.get("id") or "default"
    is_project_initial = False
    project_path = None
    try:
        conn = sqlite3.connect(DB_FILE)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT project_id FROM threads WHERE id = ?", (thread_id,))
            row = cursor.fetchone()
            if row and row[0] and row[0] != "__none__":
                is_project_initial = True
                project_path = _lookup_project_path(row[0])
        finally:
            conn.close()
    except Exception:
        pass

    user_id = _current_user_id()
    saved_settings = api_key_store.load_all_saved_settings(user_id)
    settings = await update_settings_widgets(is_project_initial, saved_settings)
    await _ensure_session_llms_async(settings)

    set_active_project_context(
        project_path,
        terminal_access=settings.get("terminal_access", is_project_initial),
        session_id=thread_id,
        use_docker=bool(settings.get("use_docker_sandbox", False)) if is_project_initial else False,
    )
    cl.user_session.set("project_path", project_path)

    history = []
    for step in thread["steps"]:
        elements_info = []
        if "elements" in step and step["elements"]:
            for el in step["elements"]:
                elements_info.append({
                    "name": el.get("name"),
                    "url": el.get("url"),
                    "type": el.get("type"),
                    "description": el.get("description"),
                })

        content = step["output"]
        if elements_info:
            content += f"\n\n[Attached Elements: {elements_info}]"

        if step["type"] == "user_message":
            history.append(HumanMessage(content=content))
        elif step["type"] == "assistant_message":
            history.append(AIMessage(content=content))

    cl.user_session.set("chat_history", compact_history(history))


@cl.on_settings_update
async def setup_agent(settings):
    user_id = _current_user_id()
    prev_settings = cl.user_session.get("settings") or {}
    prev_docker = bool(prev_settings.get("use_docker_sandbox", False))
    prev_provider = prev_settings.get("llm_provider", "Gemini")
    prev_llm_key = _llm_config_key(prev_settings)

    merged = {**prev_settings, **(settings or {})}
    cl.user_session.set("settings", merged)

    project_path = cl.user_session.get("project_path")
    prev_is_project = bool(project_path) or bool(prev_settings.get("terminal_access", False))
    is_project = bool(project_path) or bool(merged.get("terminal_access", False))
    if project_path:
        set_active_project_context(
            project_path,
            terminal_access=bool(merged.get("terminal_access", True)),
            use_docker=bool(merged.get("use_docker_sandbox", False)),
        )

    await asyncio.to_thread(api_key_store.save_settings_dict, user_id, merged)

    new_provider = merged.get("llm_provider", "Gemini")
    new_llm_key = _llm_config_key(merged)

    if new_provider != prev_provider or is_project != prev_is_project:
        await update_settings_widgets(is_project, merged)

    if new_llm_key != prev_llm_key or cl.user_session.get("session_llms") is None:
        bundle = await _ensure_session_llms_async(merged)
    else:
        bundle = cl.user_session.get("session_llms")

    if merged.get("use_docker_sandbox") and not prev_docker:
        asyncio.create_task(_validate_docker_sandbox(merged))

    if new_llm_key != prev_llm_key:
        asyncio.create_task(run_validation(merged, bundle))


async def _validate_docker_sandbox(settings: dict):
    async def _fallback(reason: str):
        settings["use_docker_sandbox"] = False
        cl.user_session.set("settings", settings)
        await asyncio.to_thread(api_key_store.save_settings_dict, _current_user_id(), settings)
        project_path = cl.user_session.get("project_path")
        set_active_project_context(
            project_path,
            terminal_access=bool(settings.get("terminal_access", True)) if project_path else False,
            use_docker=False,
        )
        await update_settings_widgets(bool(project_path), settings)
        await cl.Message(content=reason).send()

    async with cl.Step(name="Initializing Docker Sandbox...", type="run") as step:
        ok, msg = await asyncio.to_thread(is_docker_running)
        if not ok:
            step.output = f"Docker daemon is not running: {msg}"
            step.status = "FAILED"
            await step.update()
            await _fallback(
                f"Docker Desktop/daemon does not appear to be running ({msg}). "
                "Fell back to local restricted execution."
            )
            return

        step.output = f"Docker running (v{msg}). Checking sandbox image..."
        await step.update()
        ok_img, img_msg = await asyncio.to_thread(ensure_image)
        if not ok_img:
            step.output = f"Docker image unavailable: {img_msg}"
            step.status = "FAILED"
            await step.update()
            await _fallback(
                f"Docker sandbox image check/build failed ({img_msg}). "
                "Fell back to local restricted execution."
            )
            return

        step.output = f"Docker Sandbox ready ({img_msg})"
        step.status = "SUCCESS"
        await step.update()


def _validate_provider_http(
    provider: str,
    api_key: str,
    base_url: str = "",
    model_name: str = "",
) -> tuple[bool, str, list[str]]:
    """Fast REST check for provider credentials/connectivity without instantiating heavy SDKs."""
    import requests

    try:
        if provider == "Gemini":
            resp = requests.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"key": api_key, "pageSize": 50},
                timeout=8,
            )
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}", []
            data = resp.json()
            available = [
                m["name"].removeprefix("models/")
                for m in data.get("models", [])
                if "gemini" in m.get("name", "").lower()
            ][:50]
            return True, "OK", available

        if provider == "OpenRouter":
            resp = requests.get(
                "https://openrouter.ai/api/v1/auth/key",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=8,
            )
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}", []
            return True, "OK", []

        if provider == "Groq":
            resp = requests.get(
                "https://api.groq.com/openai/v1/models",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=8,
            )
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}", []
            data = resp.json()
            available = [m["id"] for m in data.get("data", []) if m.get("id")][:50]
            return True, "OK", available

        if provider == "Ollama (Local)":
            url = f"{(base_url or 'http://127.0.0.1:11434').rstrip('/')}/api/tags"
            resp = requests.get(url, timeout=5)
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}", []
            data = resp.json()
            available = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
            return True, "OK", available

        return False, f"Unsupported provider: {provider}", []
    except Exception as e:
        return False, str(e), []


async def run_validation(settings: dict, bundle: Optional[md.SessionLLMs] = None):
    provider = settings.get("llm_provider", "Gemini")
    if bundle is None:
        bundle = cl.user_session.get("session_llms") or _ensure_session_llms(settings)

    def _warmup_bundle():
        try:
            _ = bundle.base_llm
        except Exception:
            pass

    if provider == "Gemini":
        keys = [
            settings.get("gemini_api_key"),
            settings.get("gemini_api_key_2"),
            settings.get("gemini_api_key_3"),
            settings.get("gemini_api_key_4"),
        ]
        valid_keys = [k.strip() for k in keys if k and k.strip()]
        model_name = settings.get("gemini_model")
        if not valid_keys or not model_name:
            return

        async with cl.Step(name="Validating API Key...", type="run") as step:
            step.output = "Testing connection to Gemini..."
            await step.update()
            ok, err, available = await asyncio.to_thread(
                _validate_provider_http, "Gemini", valid_keys[0], model_name=model_name
            )
            if not ok:
                step.output = f"API call failed: {err}"
                step.status = "FAILED"
                await step.update()
                await cl.ErrorMessage(content=f"API call failed: {err}").send()
                return

            step.output = "Validation successful."
            step.status = "SUCCESS"
            await step.update()

            if available and available != settings.get("gemini_model_options"):
                settings["gemini_model_options"] = available
                cl.user_session.set("settings", settings)
                await asyncio.to_thread(api_key_store.save_settings_dict, _current_user_id(), settings)
                await update_settings_widgets(bool(cl.user_session.get("project_path")), settings)
            await cl.Message(content=f"Setup successful using {model_name}").send()
            asyncio.create_task(asyncio.to_thread(_warmup_bundle))

    elif provider == "OpenRouter":
        keys = [
            settings.get("openrouter_api_key"),
            settings.get("openrouter_api_key_2"),
            settings.get("openrouter_api_key_3"),
            settings.get("openrouter_api_key_4"),
        ]
        valid_keys = [k.strip() for k in keys if k and k.strip()]
        model_name = settings.get("openrouter_model_name")
        if not valid_keys or not model_name:
            return

        async with cl.Step(name="Validating OpenRouter API Key...", type="run") as step:
            step.output = "Testing connection to OpenRouter..."
            await step.update()
            ok, err, _ = await asyncio.to_thread(
                _validate_provider_http, "OpenRouter", valid_keys[0], model_name=model_name
            )
            if not ok:
                step.output = f"API call failed: {err}"
                step.status = "FAILED"
                await step.update()
                await cl.ErrorMessage(content=f"API call failed: {err}").send()
                return

            step.output = "Validation successful."
            step.status = "SUCCESS"
            await step.update()
            await cl.Message(content=f"Setup successful using {model_name}").send()
            asyncio.create_task(asyncio.to_thread(_warmup_bundle))

    elif provider == "Groq":
        api_key = settings.get("groq_api_key", "").strip()
        model_name = settings.get("groq_model")
        if not api_key or not model_name:
            return

        async with cl.Step(name="Validating Groq API Key...", type="run") as step:
            step.output = "Testing connection to Groq..."
            await step.update()
            ok, err, available = await asyncio.to_thread(
                _validate_provider_http, "Groq", api_key, model_name=model_name
            )
            if not ok:
                step.output = f"Groq API call failed: {err}"
                step.status = "FAILED"
                await step.update()
                await cl.ErrorMessage(content=f"Groq API failed: {err}").send()
                return

            step.output = "Validation successful."
            step.status = "SUCCESS"
            await step.update()
            if available and available != settings.get("groq_model_options"):
                settings["groq_model_options"] = available
                cl.user_session.set("settings", settings)
                await asyncio.to_thread(api_key_store.save_settings_dict, _current_user_id(), settings)
                await update_settings_widgets(bool(cl.user_session.get("project_path")), settings)
            await cl.Message(content=f"Setup successful using Groq {model_name}").send()
            asyncio.create_task(asyncio.to_thread(_warmup_bundle))

    elif provider == "Ollama (Local)":
        base_url = settings.get("ollama_base_url", "http://127.0.0.1:11434")
        model_name = settings.get("ollama_model", "llama3.2:1b")
        auto_start = settings.get("ollama_auto_start", True)
        if not model_name:
            return

        from services.ollama_manager import _start_server, is_ollama_running

        async with cl.Step(name="Connecting to Ollama...", type="run") as step:
            if auto_start and not is_ollama_running():
                step.output = "Starting Ollama server..."
                await step.update()
                _start_server()
                for _ in range(20):
                    await asyncio.sleep(0.25)
                    if is_ollama_running():
                        break

            ok, err, _ = await asyncio.to_thread(
                _validate_provider_http, "Ollama (Local)", "", base_url=base_url, model_name=model_name
            )
            if not ok:
                step.output = f"Ollama connection failed: {err}"
                step.status = "FAILED"
                await step.update()
                await cl.ErrorMessage(content=f"Could not connect to Ollama at {base_url}: {err}").send()
                return

            step.output = f"Connected to Ollama ({model_name})"
            step.status = "SUCCESS"
            await step.update()
            await cl.Message(content=f"Setup successful using Ollama {model_name}").send()
            asyncio.create_task(asyncio.to_thread(_warmup_bundle))


def encode_image(image_path: str) -> str:
    with open(image_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def _extract_text(content) -> str:
    if not content:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type") == "text":
                parts.append(part.get("text", ""))
        return "".join(parts)
    return str(content)


async def _generate_and_set_title(msg_content: str, thread_id: str, data_layer, ctx, session_llms: md.SessionLLMs):
    if not thread_id:
        return
    title = ""
    try:
        chain = prompt.title_generator_llm_prompt | session_llms.title_generator_llm
        truncated = (msg_content or "")[:200]
        res = await chain.ainvoke({"user_query": truncated, "messages": []})
        raw = _extract_text(getattr(res, "content", ""))
        title = raw.strip().strip('"').strip("'").split("\n")[0].strip()
    except Exception:
        title = ""

    if not title:
        title = fallback_chat_title(msg_content)

    try:
        await data_layer.update_thread(thread_id=thread_id, name=title)
        await ctx.emitter.emit("first_interaction", {"interaction": title, "thread_id": thread_id})
    except Exception:
        pass


@cl.on_message
async def on_message(message: cl.Message):
    settings = cl.user_session.get("settings") or {}
    session_llms = cl.user_session.get("session_llms") or _ensure_session_llms(settings)
    md.set_active_llms(session_llms)

    elements_data = []
    if message.elements:
        for el in message.elements:
            element_info = {
                "name": el.name,
                "path": getattr(el, "path", None),
                "url": getattr(el, "url", None),
                "mime": getattr(el, "mime", None),
            }
            if el.mime and "image" in el.mime and el.path:
                try:
                    element_info["base64"] = encode_image(el.path)
                except Exception:
                    pass
            elements_data.append(element_info)

    history = cl.user_session.get("chat_history", [])
    is_first_turn = not history
    data_layer = cl.data._data_layer
    data_layer = cl.data.get_data_layer() or getattr(cl.data, "_data_layer", None)
    project_id = None
    thread_id = None
    context = None

    try:
        context = get_context()
        thread_id = context.session.thread_id
        if thread_id:
            conn = sqlite3.connect(DB_FILE)
            try:
                cursor = conn.cursor()
                cursor.execute("SELECT project_id FROM threads WHERE id = ?", (thread_id,))
                row = cursor.fetchone()
                if row and row[0]:
                    project_id = row[0]
            finally:
                conn.close()

        if not project_id and hasattr(data_layer, "_get_active_project_id"):
        if not project_id and data_layer and hasattr(data_layer, "_get_active_project_id"):
            project_id = data_layer._get_active_project_id()
        if (not project_id or project_id == "NO_CONTEXT") and context and context.session:
            project_id = _cookie_from_session(context.session, "active_project_id")
    except Exception:
        pass

    is_project = bool(project_id and project_id not in ("NO_CONTEXT", "__none__"))
    project_path = _lookup_project_path(project_id) if is_project else None
    cl.user_session.set("project_path", project_path)

    set_active_project_context(
        project_path,
        terminal_access=settings.get("terminal_access", True) if is_project else False,
        session_id=thread_id or "default",
        use_docker=bool(settings.get("use_docker_sandbox", False)) if is_project else False,
    )

    image_parts = [
        {
            "type": "image_url",
            "image_url": {"url": f"data:{el['mime']};base64,{el['base64']}"},
        }
        for el in elements_data
        if el.get("base64") and el.get("mime")
    ]
    human_msg_content = (
        [{"type": "text", "text": message.content}] + image_parts if image_parts else message.content
    )

    welcome_context = cl.user_session.get("welcome_context", "")
    if welcome_context:
        cl.user_session.set("welcome_context", "")

    state = {
        "messages": history + [HumanMessage(content=human_msg_content)],
        "user_request": message.content,
        "elements": elements_data,
        "is_project": is_project,
        "project_id": project_id if is_project else None,
        "project_path": project_path,
        "welcome_context": welcome_context,
        "current_phase": cl.user_session.get("current_phase"),
    }

    msg = cl.Message(content="")
    await msg.send()

    assistant_msg = ""
    final_state = None

    try:
        active_steps = {}
        main_thinking_step = cl.Step(name="Thinking...", type="run")
        await main_thinking_step.send()

        async for event in app_graph.astream_events(
            state, config={"recursion_limit": 200}, version="v2"
        ):
            kind = event.get("event")
            name = event.get("name")
            run_id = event.get("run_id")

            if kind == "on_tool_start":
                tool_step = cl.Step(name=f"Tool: {name}", type="tool", parent_id=main_thinking_step.id)
                tool_step.input = event.get("data", {}).get("input")
                await tool_step.send()
                active_steps[run_id] = tool_step

            elif kind == "on_tool_end":
                tool_step = active_steps.pop(run_id, None)
                if tool_step:
                    out_data = event.get("data", {}).get("output")
                    tool_step.output = out_data.content if hasattr(out_data, "content") else str(out_data)
                    await tool_step.update()

            elif kind == "on_chat_model_stream":
                node_name = event.get("metadata", {}).get("langgraph_node", "")
                if node_name == "memory_update_node":
                    continue
                chunk = event.get("data", {}).get("chunk")
                if chunk is None:
                    continue
                text = _extract_text(getattr(chunk, "content", None))
                if text:
                    await msg.stream_token(text)
                    assistant_msg += text

            elif kind == "on_chain_end":
                output = event.get("data", {}).get("output")
                if isinstance(output, dict) and "messages" in output:
                    final_state = output

        if final_state:
            final_messages = final_state.get("messages", [])
            if not assistant_msg.strip():
                for m_item in reversed(final_messages):
                    if isinstance(m_item, AIMessage) or getattr(m_item, "type", None) == "ai":
                        text = _extract_text(m_item.content)
                        if text.strip():
                            assistant_msg = text
                            break

            if not assistant_msg.strip():
                tool_summaries = [
                    f"**{getattr(m_item, 'name', None) or 'tool'}** result:\n```\n{m_item.content or '(no output)'}\n```"
                    for m_item in final_messages
                    if isinstance(m_item, ToolMessage)
                ]
                assistant_msg = (
                    "Here are the results from the sandbox:\n\n" + "\n\n".join(tool_summaries)
                    if tool_summaries
                    else "Agent processed the request but returned no response."
                )

            cl.user_session.set("chat_history", compact_history(final_messages))
            new_phase = final_state.get("current_phase")
            if new_phase:
                cl.user_session.set("current_phase", new_phase)

            # Background memory extraction & first-turn title generation (off critical path)
            user_id = _current_user_id()
            asyncio.create_task(extract_and_save_memory_background(user_id, final_messages))
            if is_first_turn and thread_id and context:
                asyncio.create_task(
                    _generate_and_set_title(message.content, thread_id, data_layer, context, session_llms)
                )
        else:
            if not assistant_msg:
                assistant_msg = "Agent processed the request but returned no specific response."
            new_history = compact_history(
                history
                + [
                    HumanMessage(content=message.content),
                    AIMessage(content=assistant_msg),
                ]
            )
            cl.user_session.set("chat_history", new_history)

    except Exception as e:
        import traceback

        traceback.print_exc()
        assistant_msg = f"Agent Error: {e}"

    if not isinstance(assistant_msg, str):
        assistant_msg = _extract_text(assistant_msg)
    if not assistant_msg.strip():
        assistant_msg = "Agent completed but produced no visible output."

    if "main_thinking_step" in locals():
        await main_thinking_step.update()

    msg.content = assistant_msg
    await msg.update()
