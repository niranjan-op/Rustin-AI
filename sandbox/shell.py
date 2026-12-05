import atexit
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional

import psutil

MAX_OUTPUT_CHARS = 16_384

ALLOWED_PROGRAMS = {"python", "python3", "py", "pip", "pip3", "node", "npm", "npx"}
_SHELL_OPERATORS = {"&&", "||", "|", ";", "&", ">", ">>", "<", "2>", "2>&1"}
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")

_BLACKLIST = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bipconfig\b", r"\bping\b", r"\bnetstat\b", r"\bnmap\b", r"\btracert\b",
        r"\bnslookup\b", r"\barp\b", r"\broute\b", r"\bifconfig\b", r"\bcurl\b", r"\bwget\b",
        r"\bshutdown\b", r"\breboot\b", r"\bhalt\b", r"\bpoweroff\b", r"\bdel\b",
        r"\brm\b", r"\bformat\b", r"\bmkfs\b", r"\bfdisk\b", r"\bdiskpart\b",
        r"\breg\b", r"\bschtasks\b", r"\bwhoami\b", r"\bhostname\b", r"\bnetsh\b",
        r"\bsysteminfo\b", r"\btasklist\b", r"\bwmic\b", r"\bvssadmin\b",
        r"%USERNAME%", r"%USERPROFILE%", r"\$USER\b", r"\bprintenv\b", r"\benv\b", r"\bset\b",
    )
]

_project_path_var: ContextVar[Optional[str]] = ContextVar("active_project_path", default=None)
_terminal_access_var: ContextVar[bool] = ContextVar("terminal_access", default=True)
_session_id_var: ContextVar[str] = ContextVar("session_id", default="default")
_use_docker_var: ContextVar[bool] = ContextVar("use_docker_sandbox", default=False)


def set_active_project_context(
    project_path: Optional[str],
    terminal_access: bool = True,
    session_id: Optional[str] = None,
    use_docker: Optional[bool] = None,
) -> None:
    if project_path and project_path not in ("undefined", "null", "None"):
        _project_path_var.set(str(Path(project_path).resolve()))
    else:
        _project_path_var.set(None)
    _terminal_access_var.set(bool(terminal_access))
    if session_id is not None:
        _session_id_var.set(session_id or "default")
    if use_docker is not None:
        _use_docker_var.set(bool(use_docker))


def get_active_project_path() -> Optional[str]:
    return _project_path_var.get()


def is_terminal_access_enabled() -> bool:
    return _terminal_access_var.get()


def is_docker_sandbox_enabled() -> bool:
    return _use_docker_var.get()


def resolve_in_project(project_root: str, rel_path: str) -> Path:
    """Resolve rel_path inside project_root; raise PermissionError on traversal or symlink escape."""
    if not project_root:
        raise PermissionError("No active project root configured.")
    root = Path(project_root).resolve()
    candidate = Path(rel_path)
    if candidate.is_absolute():
        target = candidate.resolve()
    else:
        target = (root / candidate).resolve()
    if not target.is_relative_to(root):
        raise PermissionError(f"Path '{rel_path}' escapes project root.")
    return target


def _program_name(token: str) -> str:
    name = Path(token).name.lower()
    for ext in (".exe", ".cmd", ".bat"):
        if name.endswith(ext):
            name = name[: -len(ext)]
            break
    return name


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _split_command(cmd: str) -> list[str]:
    return [_strip_outer_quotes(t) for t in shlex.split(cmd, posix=False)]


def _is_path_like(value: str) -> bool:
    if not value:
        return False
    return Path(value).is_absolute() or bool(_WIN_ABS_RE.match(value)) or ".." in Path(value).parts


def _check_path_args(project_root: str, args: list[str]) -> Optional[str]:
    for arg in args:
        candidates = [arg]
        if "=" in arg:
            candidates.append(arg.split("=", 1)[1])
        for val in candidates:
            if _is_path_like(val):
                try:
                    resolve_in_project(project_root, val)
                except PermissionError:
                    return f"Argument '{val}' points outside the project root."
    return None


def classify_command(cmd: str, project_root: str) -> tuple[str, list[str] | str | None]:
    """Classify a shell command as allowed, rejected, or needs_approval."""
    try:
        raw_tokens = shlex.split(cmd, posix=False)
    except ValueError:
        return ("rejected", "Could not parse command")

    if not raw_tokens:
        return ("rejected", "Empty command")

    for tok in raw_tokens:
        if not (tok.startswith('"') or tok.startswith("'")):
            if (
                tok in _SHELL_OPERATORS
                or tok.startswith(">")
                or tok.startswith("|")
                or tok.endswith("&&")
            ):
                return (
                    "rejected",
                    "Shell operators (&&, |, ;, >, <) are not allowed. Pass each command as a separate list item.",
                )

    argv = [_strip_outer_quotes(t) for t in raw_tokens]
    prog = argv[0]
    if not prog:
        return ("rejected", "Empty command")

    if _program_name(prog) not in ALLOWED_PROGRAMS:
        return ("needs_approval", None)

    has_sep = "/" in prog or "\\" in prog
    if has_sep and not (Path(prog).is_absolute() or bool(_WIN_ABS_RE.match(prog))):
        try:
            resolve_in_project(project_root, prog)
        except PermissionError as e:
            return ("rejected", str(e))

    arg_err = _check_path_args(project_root, argv[1:])
    if arg_err:
        return ("rejected", arg_err)

    exe = prog if has_sep else (shutil.which(prog) or prog)
    return ("allowed", [exe] + argv[1:])


def request_user_approval(cmd: str) -> bool:
    """Prompt the user via Chainlit AskActionMessage when invoked from a worker thread."""
    if threading.current_thread() is threading.main_thread():
        return False
    try:
        import chainlit as cl

        res = cl.run_sync(
            cl.AskActionMessage(
                content=f"Rustin wants to run a command outside the allowlist:\n```\n{cmd}\n```",
                actions=[
                    cl.Action(name="approve", payload={"value": "approve"}, label="Approve"),
                    cl.Action(name="deny", payload={"value": "deny"}, label="Deny"),
                ],
                timeout=120,
            ).send()
        )
        return bool(res) and res.get("payload", {}).get("value") == "approve"
    except Exception:
        return False


class ShellSession:
    """In-process command runner with per-session jailed cwd and background process cleanup."""

    def __init__(
        self,
        project_root: str,
        command_timeout: float = 3.0,
        approver: Optional[Callable[[str], bool]] = None,
    ):
        self.project_root = str(Path(project_root).resolve())
        self.cwd = self.project_root
        self.command_timeout = command_timeout
        self.approver = approver or request_user_approval
        self._bg_procs: list[subprocess.Popen] = []

    def update_root(self, project_root: str) -> None:
        resolved = str(Path(project_root).resolve())
        if resolved != self.project_root:
            self.project_root = resolved
            self.cwd = resolved

    def change_dir(self, target_arg: str) -> tuple[bool, str]:
        arg = (target_arg or "").strip().strip("'\"") or "."
        try:
            new_dir = resolve_in_project(self.cwd, arg)
            if not new_dir.is_relative_to(Path(self.project_root)):
                raise PermissionError("Cannot cd outside project root")
        except PermissionError:
            return False, f"Command blocked: Cannot cd outside project root ({arg})"
        if new_dir.is_dir():
            self.cwd = str(new_dir)
            return True, self.cwd
        return False, f"Directory not found: {arg}"

    def execute_commands(self, commands: list[str] | str) -> str:
        if isinstance(commands, str):
            cmd_list = [commands]
        else:
            cmd_list = list(commands or [])

        if not cmd_list:
            return json.dumps({"success": False, "error": "Missing commands", "output": ""})

        accumulated: list[str] = []

        for raw in cmd_list:
            cmd = (raw or "").strip()
            if not cmd:
                continue

            if any(rx.search(cmd) for rx in _BLACKLIST):
                return json.dumps({
                    "success": False,
                    "error": "Command blocked: Security policy violation.",
                    "output": "\n".join(accumulated).strip(),
                })

            if cmd == "cd" or cmd.startswith("cd "):
                target_arg = cmd[2:].strip().strip("'\"") or "."
                ok_cd, cd_msg = self.change_dir(target_arg)
                if ok_cd:
                    accumulated.append(f"Changed directory to {cd_msg}")
                    continue
                return json.dumps({
                    "success": False,
                    "error": cd_msg,
                    "output": "\n".join(accumulated).strip(),
                })

            kind, info = classify_command(cmd, self.project_root)
            if kind == "rejected":
                return json.dumps({
                    "success": False,
                    "error": f"Command blocked: {info}",
                    "output": "\n".join(accumulated).strip(),
                })

            if kind == "needs_approval":
                if self.approver(cmd):
                    ok, out_text, err_text = self._run_single(cmd, shell=True)
                    header = f"$ {cmd} [approved by user]"
                else:
                    try:
                        prog = _program_name(_split_command(cmd)[0])
                    except Exception:
                        prog = cmd.split()[0]
                    return json.dumps({
                        "success": False,
                        "error": (
                            f"Command blocked: '{prog}' is not in the allowlist "
                            "(python, py, pip, node, npm, npx) and was not approved by the user. "
                            "Prefer the dedicated tools: list_directory, make_directory, move_path, "
                            "copy_path, delete_path, run_script, install_packages."
                        ),
                        "output": "\n".join(accumulated).strip(),
                    })
            else:
                assert isinstance(info, list)
                ok, out_text, err_text = self._run_single(info, shell=False)
                header = f"$ {cmd}"

            if out_text:
                accumulated.append(f"{header}\n{out_text}")
            else:
                accumulated.append(header)

            if not ok:
                return json.dumps({
                    "success": False,
                    "error": err_text,
                    "output": "\n".join(accumulated).strip(),
                })

        return json.dumps({
            "success": True,
            "output": "\n".join(accumulated).strip(),
        })

    def run_argv(self, argv: list[str]) -> str:
        ok, out_text, err_text = self._run_single(argv, shell=False)
        if not ok:
            return json.dumps({"success": False, "error": err_text, "output": out_text})
        return json.dumps({"success": True, "output": out_text})

    def _run_single(self, cmd: str | list[str], shell: bool = False) -> tuple[bool, str, str]:
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=self.cwd,
                shell=shell,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except Exception as e:
            return False, "", str(e)

        out_chunks: list[str] = []
        err_chunks: list[str] = []
        out_len = [0]
        err_len = [0]

        def _drain(stream, bucket, counter):
            try:
                for line in iter(stream.readline, ""):
                    if counter[0] < MAX_OUTPUT_CHARS:
                        take = line[: MAX_OUTPUT_CHARS - counter[0]]
                        bucket.append(take)
                        counter[0] += len(take)
            except Exception:
                pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_chunks, out_len), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_chunks, err_len), daemon=True)
        t_out.start()
        t_err.start()

        try:
            code = proc.wait(timeout=self.command_timeout)
            t_out.join(timeout=0.5)
            t_err.join(timeout=0.5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            stdout_str = "".join(out_chunks)
            stderr_str = "".join(err_chunks)
            if code != 0:
                return False, stdout_str, stderr_str or f"Process exited with code {code}"
            return True, stdout_str, ""
        except subprocess.TimeoutExpired:
            self._bg_procs.append(proc)
            stdout_str = "".join(out_chunks)
            stderr_str = "".join(err_chunks)
            bg_out = f"[Background Process Started]\n{stdout_str}\n{stderr_str}".strip()
            return True, bg_out, ""

    def shutdown(self) -> None:
        while self._bg_procs:
            proc = self._bg_procs.pop()
            try:
                parent = psutil.Process(proc.pid)
                for child in parent.children(recursive=True):
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
                parent.kill()
            except psutil.Error:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            for s in (proc.stdout, proc.stderr):
                if s:
                    try:
                        s.close()
                    except Exception:
                        pass


_sessions: dict[str, object] = {}


def get_shell_session(project_path: Optional[str] = None):
    sid = _session_id_var.get()
    use_docker = _use_docker_var.get()
    root = project_path or _project_path_var.get() or os.getcwd()
    session = _sessions.get(sid)
    if session is not None:
        is_docker_session = type(session).__name__ == "DockerShellSession"
        if is_docker_session != use_docker:
            session.shutdown()
            _sessions.pop(sid, None)
            session = None

    if session is None:
        if use_docker:
            from sandbox.docker_sandbox import DockerShellSession

            session = DockerShellSession(root, session_id=sid)
        else:
            session = ShellSession(root)
        _sessions[sid] = session
    else:
        session.update_root(root)
    return session


def shutdown_session(session_id: str) -> None:
    session = _sessions.pop(session_id, None)
    if session is not None:
        session.shutdown()


def shutdown_all_sessions() -> None:
    for session in list(_sessions.values()):
        session.shutdown()
    _sessions.clear()


atexit.register(shutdown_all_sessions)


def create_file_jailed(project_root: str, content: str, name: str):
    try:
        target = resolve_in_project(project_root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return True
    except Exception as e:
        return str(e)


def append_file_jailed(project_root: str, content: str, name: str):
    try:
        target = resolve_in_project(project_root, name)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:
        return str(e)


def edit_file_jailed(project_root: str, name: str, target_content: str, replacement_content: str):
    try:
        target = resolve_in_project(project_root, name)
        if not target.exists():
            return f"Error: File {name} does not exist."
        content = target.read_text(encoding="utf-8")
        if target_content not in content:
            return f"Error: target_content not found in {name}."
        target.write_text(content.replace(target_content, replacement_content), encoding="utf-8")
        return True
    except Exception as e:
        return str(e)


def read_model_file_jailed(project_root: str, filename: str) -> str:
    try:
        target = resolve_in_project(project_root, os.path.join(".model", filename))
        if target.exists():
            return target.read_text(encoding="utf-8")
        return ""
    except Exception as e:
        return f"Error reading {filename}: {e}"


def write_model_file_jailed(project_root: str, filename: str, content: str):
    try:
        target = resolve_in_project(project_root, os.path.join(".model", filename))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return True
    except Exception as e:
        return str(e)


def append_model_file_jailed(project_root: str, filename: str, content: str):
    try:
        target = resolve_in_project(project_root, os.path.join(".model", filename))
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception as e:
        return str(e)
