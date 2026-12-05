import datetime
import os
import sqlite3
import urllib.parse
from pathlib import Path
from typing import Optional

from langchain_core.tools import tool

from sandbox.fs_ops import (
    build_install_argv,
    build_run_script_argv,
    copy_path as fs_copy_path,
    delete_path as fs_delete_path,
    list_directory as fs_list_directory,
    make_directory as fs_make_directory,
    move_path as fs_move_path,
)
from sandbox.shell import (
    append_file_jailed,
    append_model_file_jailed,
    create_file_jailed,
    edit_file_jailed,
    get_active_project_path,
    get_shell_session,
    is_terminal_access_enabled,
     resolve_in_project,
    set_active_project_context,
    write_model_file_jailed,
)
from services.git_manager import GitManager


async def search_db(query: str, k: int) -> str:
    """Search the long-term memory database for user preferences and technical context."""
    from core.memory import query_long_term_memory

    return await query_long_term_memory(query, k)


def _update_active_project_path() -> str:
    """Resolve the active project path from ContextVar or DB lookup by project_id."""
    ctx_path = get_active_project_path()
    if ctx_path and ctx_path not in ("undefined", "null", "None"):
        return ctx_path

    project_id = None
    try:
        from chainlit.context import get_context

        context = get_context()
        if context and context.session:
            headers = getattr(context.session, "client_headers", {}) or getattr(context.session, "env", {}) or {}
            cookie_str = headers.get("cookie", headers.get("Cookie", ""))
            environ = getattr(context.session, "environ", None) or {}
            headers = (
                environ
                or getattr(context.session, "client_headers", None)
                or getattr(context.session, "env", None)
                or {}
            )
            cookie_str = (
                headers.get("HTTP_COOKIE")
                or headers.get("http_cookie")
                or headers.get("cookie")
                or headers.get("Cookie")
                or ""
            )
            for cookie in cookie_str.split(";"):
                parts = cookie.strip().split("=")
                if len(parts) >= 2 and parts[0] == "active_project_id":
                    project_id = urllib.parse.unquote("=".join(parts[1:]))
                    break

            if project_id and project_id not in ("__none__", "undefined", "null", "None"):
                conn = sqlite3.connect(".files/test.db")
                try:
                    cursor = conn.cursor()
                    cursor.execute("SELECT path FROM projects WHERE id = ?", (project_id,))
                    row = cursor.fetchone()
                    if row and row[0]:
                        set_active_project_context(row[0], terminal_access=is_terminal_access_enabled())
                        return get_active_project_path() or row[0]
                finally:
                    conn.close()
    except Exception:
        pass

    return os.getcwd()


def mask_paths(text: str) -> str:
    """Mask absolute project paths and user home paths in the given text for privacy."""
    if not text or not isinstance(text, str):
        return text

    path = _update_active_project_path()
    if path and path not in ("undefined", "null", "None"):
        text = text.replace(path, "[PROJECT_ROOT]")
        text = text.replace(path.replace("\\", "/"), "[PROJECT_ROOT]")
        text = text.replace(path.replace("/", "\\"), "[PROJECT_ROOT]")

    home_dir = os.path.expanduser("~")
    if home_dir and len(home_dir) > 3:
        text = text.replace(home_dir, "[HOME]")
        text = text.replace(home_dir.replace("\\", "/"), "[HOME]")
        text = text.replace(home_dir.replace("/", "\\"), "[HOME]")

    return text


@tool
def git_init() -> str:
    """Initialize a new git repository."""
    repo_path = _update_active_project_path()
    return GitManager(repo_path).init()


@tool
def git_status() -> str:
    """Get repository status."""
    repo_path = _update_active_project_path()
    return mask_paths(GitManager(repo_path).status())


@tool
def git_add_and_commit(message: str) -> str:
    """
    Stage and commit all changes in the current project.
    Input format: message: str (e.g. 'Initial commit' or 'Fixed login bug')
    """
    repo_path = _update_active_project_path()
    return mask_paths(GitManager(repo_path).add_and_commit(message))


@tool
def git_log(max_entries: int = 10) -> str:
    """View the git commit history for the current project."""
    repo_path = _update_active_project_path()
    return mask_paths(GitManager(repo_path).log(max_entries))


@tool
def git_reset(commit_hash: str = "HEAD") -> str:
    """
    Revert the workspace to a previously committed version.
    Use 'HEAD' to discard uncommitted changes, or provide a specific commit hash.
    Input format: commit_hash: str
    """
    repo_path = _update_active_project_path()
    return mask_paths(GitManager(repo_path).reset(commit_hash))


@tool
def execute_commands_terminal(commands: list[str]) -> str:
    """
    Execute a list of commands sequentially inside the active project workspace (one program per list item).
    Only allowlisted programs (python, python3, py, pip, pip3, node, npm, npx) run directly without shell operators (&&, |, ;, >).
    Other commands require explicit user approval in the UI. Prefer the dedicated tools:
    list_directory, make_directory, move_path, copy_path, delete_path, change_directory, run_script, install_packages.
    """
    if not is_terminal_access_enabled():
        return "Error: Terminal access is disabled in settings."

    path = _update_active_project_path()
    session = get_shell_session(path)
    result = session.execute_commands(commands)
    return mask_paths(result or "")


@tool
def change_directory(path: str) -> str:
    """
    Change the current working directory for subsequent terminal commands in this session.
    The target path is jailed to the active project root and only affects later terminal commands.
    Input format: path: str (relative path inside the project, e.g. 'src' or '.')
    """
    if not is_terminal_access_enabled():
        return "Error: Terminal access is disabled in settings."

    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."

    ok, msg = get_shell_session(root).change_dir(path)
    return mask_paths(f"Changed directory to {msg}" if ok else msg)


@tool
def list_directory(path: str = ".") -> str:
    """
    List files and subdirectories inside a project directory (jailed to project root).
    Input format: path: str (relative path, defaults to '.')
    """
    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."
    return mask_paths(fs_list_directory(root, path))


@tool
def make_directory(path: str) -> str:
    """
    Create a directory (and any missing parent directories) inside the active project root.
    Input format: path: str
    """
    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."
    return mask_paths(fs_make_directory(root, path))


@tool
def move_path(source: str, destination: str) -> str:
    """
    Move or rename a file or directory inside the active project root.
    Protected paths (.git, .model, project root) cannot be moved.
    Input format: source: str, destination: str
    """
    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."
    return mask_paths(fs_move_path(root, source, destination))


@tool
def copy_path(source: str, destination: str) -> str:
    """
    Copy a file or directory inside the active project root.
    Input format: source: str, destination: str
    """
    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."
    return mask_paths(fs_copy_path(root, source, destination))


@tool
def delete_path(path: str) -> str:
    """
    Safely delete a file or directory inside the project by moving it to .model/trash/ (recoverable).
    Protected paths (.git, .model, project root) cannot be deleted.
    Input format: path: str
    """
    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."
    return mask_paths(fs_delete_path(root, path))


@tool
def run_script(path: str, cli_args: Optional[list[str]] = None) -> str:
    """
    Run a .py, .js, .mjs, or .cjs script inside the active project without invoking a shell.
    Automatically uses the project's venv/Python when available. Long-running scripts move to the background after 3 seconds.
    Input format: path: str, cli_args: list[str] (optional CLI arguments; path-like args must stay within the project root)
    """
    if not is_terminal_access_enabled():
        return "Error: Terminal access is disabled in settings."

    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."

    ok, argv_or_err = build_run_script_argv(root, path, cli_args)
    if not ok:
        return mask_paths(str(argv_or_err))

    assert isinstance(argv_or_err, list)
    return mask_paths(get_shell_session(root).run_argv(argv_or_err))


@tool
def install_packages(manager: str, packages: list[str]) -> str:
    """
    Install 1 to 20 packages using 'pip' or 'npm' without invoking a shell.
    Flags starting with '-' are rejected; pass package names or version specifiers only.
    Input format: manager: str ('pip' or 'npm'), packages: list[str]
    """
    if not is_terminal_access_enabled():
        return "Error: Terminal access is disabled in settings."

    root = _update_active_project_path()
    if not root:
        return "Error: No active project path."

    ok, argv_or_err = build_install_argv(root, manager, packages)
    if not ok:
        return mask_paths(str(argv_or_err))

    assert isinstance(argv_or_err, list)
    return mask_paths(get_shell_session(root).run_argv(argv_or_err))


@tool
def route_to_thinking(reason: str) -> str:
    """
    Route the user's coding request to the planning and specification node.
    Input format: reason: str (brief summary of what to plan)
    """
    return "Redirecting to thinking node for plan generation."


@tool
def route_back_to_thinking(reason: str) -> str:
    """
    Return to the planning node if the current plan needs revision or if errors require root-cause analysis.
    Input format: reason: str
    """
    return f"Routing back to thinking node: {reason}"


@tool
def route_to_coding(reason: str) -> str:
    """
    Call this tool when the plan and specification are finalized and ready for implementation by the coding node.
    Input format: reason: str
    """
    return f"Routing to coding node: {reason}"


@tool
def route_to_coder_thinking(reason: str) -> str:
    """
    Route to the planning/specification node for root-cause error analysis or spec refinement.
    Input format: reason: str
    """
    return f"Routing to coder thinking node: {reason}"


@tool
def route_to_research(reason: str) -> str:
    """
    Call this tool to route to the Research Agent for deep web research or codebase feasibility studies.
    Input format: reason: str (detailed reason and topic for research)
    """
    return f"Routing to research node: {reason}"


@tool
def route_to_orchestrator(reason: str) -> str:
    """
    Call this tool to route back to the Orchestrator Manager when research or tasks are fully complete.
    Input format: reason: str
    """
    return f"Routing to orchestrator node: {reason}"


@tool
def create_file_to_wkng_dir(name: str, content: str) -> str:
    """
    Create a new file in the current project directory with the given content.
    Input format: name: str (e.g. 'script.py'), content: str (the code)
    """
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."

    res = create_file_jailed(path, content, name)
    return f"Successfully created {name}" if res is True else f"Failed to create {name}. Error: {res}"


@tool
def append_file_to_wkng_dir(name: str, content: str) -> str:
    """
    Append text content to an existing file in the current project directory.
    Input format: name: str (e.g. 'script.py'), content: str (the code)
    """
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."

    res = append_file_jailed(path, content, name)
    return f"Successfully appended to {name}" if res is True else f"Failed to append to {name}. Error: {res}"


@tool
def edit_file_in_wkng_dir(name: str, target_content: str, replacement_content: str) -> str:
    """
    Edit an existing file in the current project directory by replacing a specific block of text.
    target_content must EXACTLY match the file's current content, including whitespace and indentation.
    Input format: name: str, target_content: str, replacement_content: str
    """
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."

    res = edit_file_jailed(path, name, target_content, replacement_content)
    return f"Successfully edited {name}" if res is True else f"Failed to edit {name}. Error: {res}"


@tool
def write_project_memory(content: str) -> str:
    """Overwrite .model/project_memory.md with updated project knowledge."""
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."
    res = write_model_file_jailed(path, "project_memory.md", content)
    return "Project memory updated." if res is True else f"Failed: {res}"


@tool
def write_tasks(content: str) -> str:
    """Overwrite .model/tasks.md with the current task list using - [ ] / - [x] checkboxes."""
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."
    res = write_model_file_jailed(path, "tasks.md", content)
    return "Tasks updated." if res is True else f"Failed: {res}"


@tool
def append_project_timeline(entry: str) -> str:
    """Append a timestamped entry to .model/project_timeline.md."""
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."
    timestamped = f'\n## {datetime.datetime.now().strftime("%Y-%m-%d %H:%M")}\n{entry}\n'
    res = append_model_file_jailed(path, "project_timeline.md", timestamped)
    return "Timeline updated." if res is True else f"Failed: {res}"


@tool
def search_in_project(keyword: str, file_extension: str = "") -> str:
    """
    Search for a keyword across all files in the current project directory.
    Returns matching file names, line numbers, and line content.
    """
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."

    try:
        root_path = resolve_in_project(path, ".")
    except PermissionError as e:
        return f"Error: {e}"

    results = []
    skip_dirs = {".git", "__pycache__", "node_modules", "venv", ".venv", ".model", ".env"}
    max_results = 50

    for root, dirs, files in os.walk(root_path):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fname in files:
            if file_extension and not fname.endswith(file_extension):
                continue
            fpath = os.path.join(root, fname)
            try:
                resolved_file = resolve_in_project(str(root_path), os.path.relpath(fpath, root_path))
            except PermissionError:
                continue
            rel_path = os.path.relpath(resolved_file, root_path)
            try:
                with open(resolved_file, "r", encoding="utf-8", errors="ignore") as f:
                    for line_num, line in enumerate(f, 1):
                        if keyword.lower() in line.lower():
                            results.append(f"{rel_path}:{line_num}: {line.rstrip()}")
                            if len(results) >= max_results:
                                break
            except (PermissionError, OSError):
                continue
            if len(results) >= max_results:
                break
        if len(results) >= max_results:
            break

    if not results:
        return f"No matches found for '{keyword}'{' in *' + file_extension + ' files' if file_extension else ''}."
    return f"Found {len(results)} match(es) for '{keyword}':\n" + "\n".join(results)


@tool
def read_file_content(name: str, start_line: int = 1, end_line: int = 0) -> str:
    """
    Read the content of a file in the current project directory.
    Input format: name: str (relative path), start_line: int (1-indexed), end_line: int (0 = entire file)
    """
    path = _update_active_project_path()
    if not path:
        return "Error: No active project path."

    try:
        target = resolve_in_project(path, name)
    except PermissionError as e:
        return f"Error: {e}"

    if not target.exists():
        return f"Error: File '{name}' does not exist."
    try:
        with open(target, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.readlines()
        total = len(lines)
        if end_line <= 0:
            end_line = total
        start_line = max(1, start_line)
        end_line = min(total, end_line)
        selected = lines[start_line - 1 : end_line]
        header = f"File: {name} (lines {start_line}-{end_line} of {total})\n"
        numbered = "".join(f"{i}: {line}" for i, line in enumerate(selected, start_line))
        return header + numbered
    except Exception as e:
        return f"Error reading file: {e}"


coding_tools = [
    execute_commands_terminal,
    change_directory,
    list_directory,
    make_directory,
    move_path,
    copy_path,
    delete_path,
    run_script,
    install_packages,
    create_file_to_wkng_dir,
    append_file_to_wkng_dir,
    git_init,
    git_add_and_commit,
    git_log,
    git_status,
    git_reset,
    route_to_thinking,
    route_back_to_thinking,
    route_to_coding,
    route_to_coder_thinking,
    edit_file_in_wkng_dir,
    search_in_project,
    read_file_content,
    write_project_memory,
    write_tasks,
    append_project_timeline,
]


@tool
def web_search(queries: list[str]) -> str:
    """
    Search the web using DuckDuckGo. Pass 2-3 queries to gather enough info.
    Input format: queries: list[str]
    """
    try:
        import concurrent.futures
        import json
        from ddgs import DDGS

        all_results = []

        def fetch_query(q):
            with DDGS() as ddgs:
                return list(ddgs.text(q, max_results=10))

        with concurrent.futures.ThreadPoolExecutor() as executor:
            future_to_query = {executor.submit(fetch_query, q): q for q in queries}
            for future in concurrent.futures.as_completed(future_to_query):
                res = future.result()
                if res:
                    for r in res:
                        if not any(existing.get("href") == r.get("href") for existing in all_results):
                            all_results.append({
                                "title": r.get("title", ""),
                                "snippet": r.get("body", ""),
                                "href": r.get("href", ""),
                            })
        return json.dumps(all_results, indent=2)
    except ImportError:
        return "Error: ddgs package is not installed."
    except Exception as e:
        return f"Error during web search: {e}"


@tool
def curl_fetch(urls: list[str]) -> str:
    """
    Fetch full text content from a list of URLs.
    Input format: urls: list[str]
    """
    import concurrent.futures
    import json
    import requests
    from bs4 import BeautifulSoup

    results = {}

    def fetch_url(url):
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
            soup = BeautifulSoup(resp.text, "html.parser")
            for script in soup(["script", "style"]):
                script.extract()
            text = soup.get_text(separator=" ", strip=True)
            return text[:15000]
        except Exception as e:
            return f"Failed to fetch: {e}"

    with concurrent.futures.ThreadPoolExecutor() as executor:
        future_to_url = {executor.submit(fetch_url, url): url for url in urls}
        for future in concurrent.futures.as_completed(future_to_url):
            url = future_to_url[future]
            results[url] = future.result()

    return json.dumps(results, indent=2)


non_coding_tools = [web_search, curl_fetch]
tools = coding_tools + non_coding_tools
