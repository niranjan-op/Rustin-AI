import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Optional

from sandbox.shell import MAX_OUTPUT_CHARS, _program_name, resolve_in_project

DEFAULT_DOCKER_IMAGE = os.environ.get("RUSTIN_DOCKER_IMAGE", "rustin-sandbox:latest")
DOCKER_NETWORK = os.environ.get("RUSTIN_DOCKER_NETWORK", "bridge")
DOCKER_MEMORY = os.environ.get("RUSTIN_DOCKER_MEMORY", "1g")
DOCKER_CPUS = os.environ.get("RUSTIN_DOCKER_CPUS", "2")
DOCKER_PIDS_LIMIT = os.environ.get("RUSTIN_DOCKER_PIDS_LIMIT", "256")
_REPO_ROOT = Path(__file__).resolve().parent.parent


def is_docker_installed() -> bool:
    return shutil.which("docker") is not None


def is_docker_running(timeout: float = 3.0) -> tuple[bool, str]:
    if not is_docker_installed():
        return False, "Docker CLI is not installed."
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0:
            return True, (proc.stdout or "").strip() or "running"
        msg = (proc.stderr or proc.stdout or "Docker daemon is not running.").strip()
        return False, msg
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)


def ensure_image(
    image: str = DEFAULT_DOCKER_IMAGE,
    dockerfile_dir: Optional[str] = None,
) -> tuple[bool, str]:
    try:
        inspect = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if inspect.returncode == 0:
            return True, image
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, str(e)

    build_dir = Path(dockerfile_dir) if dockerfile_dir else _REPO_ROOT
    if (build_dir / "Dockerfile").is_file() and image == DEFAULT_DOCKER_IMAGE:
        try:
            proc = subprocess.run(
                ["docker", "build", "-t", image, str(build_dir)],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode == 0:
                return True, image
            return False, (proc.stderr or proc.stdout or "docker build failed").strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)

    return False, f"Docker image '{image}' not found locally and no Dockerfile available to build it."


def _rewrite_path_to_workspace(arg: str, root_p: Path) -> str:
    p = Path(arg)
    root_str = str(root_p)
    is_candidate = p.is_absolute() or arg.lower().startswith(root_str.lower())
    if not is_candidate:
        return arg
    try:
        rel = p.resolve().relative_to(root_p)
        return "/workspace" if rel == Path(".") else f"/workspace/{rel.as_posix()}"
    except (OSError, ValueError):
        return arg


def translate_argv_for_docker(argv: list[str], project_root: str) -> list[str]:
    if not argv:
        return []

    root_p = Path(project_root).resolve()
    prog = _program_name(argv[0])
    if prog in ("python", "python3", "py"):
        cmd0 = "python3"
    elif prog in ("pip", "pip3"):
        cmd0 = "pip"
    elif prog in ("node", "npm", "npx"):
        cmd0 = prog
    else:
        cmd0 = _rewrite_path_to_workspace(argv[0], root_p)

    translated_args = [_rewrite_path_to_workspace(str(a), root_p) for a in argv[1:]]
    return [cmd0] + translated_args


class DockerShellSession:
    """Container-isolated command runner mounting only the active project at /workspace."""

    def __init__(
        self,
        project_root: str,
        session_id: str = "default",
        command_timeout: float = 15.0,
        image: str = DEFAULT_DOCKER_IMAGE,
    ):
        self.project_root = str(Path(project_root).resolve())
        self.cwd = self.project_root
        self.command_timeout = command_timeout
        self.image = image
        safe_id = re.sub(r"[^a-zA-Z0-9_-]", "-", session_id or "default")[:36].strip("-") or "default"
        self.container_name = f"rustin-sbx-{safe_id}"
        self._container_started = False
        self._bg_procs: list[subprocess.Popen] = []

    def _container_cwd(self) -> str:
        rel = Path(self.cwd).resolve().relative_to(Path(self.project_root).resolve())
        return "/workspace" if rel == Path(".") else f"/workspace/{rel.as_posix()}"

    def _ensure_container(self) -> tuple[bool, str]:
        if self._container_started:
            return True, ""

        ok, msg = is_docker_running()
        if not ok:
            return False, f"Docker daemon unavailable: {msg}"

        ok_img, img_msg = ensure_image(self.image)
        if not ok_img:
            return False, f"Docker image error: {img_msg}"

        try:
            subprocess.run(
                ["docker", "rm", "-f", self.container_name],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            pass

        run_cmd = [
            "docker", "run", "-d",
            "--name", self.container_name,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            f"--memory={DOCKER_MEMORY}",
            f"--cpus={DOCKER_CPUS}",
            f"--pids-limit={DOCKER_PIDS_LIMIT}",
            f"--network={DOCKER_NETWORK}",
            "-v", f"{self.project_root}:/workspace",
            "-w", "/workspace",
            self.image,
            "tail", "-f", "/dev/null",
        ]
        try:
            proc = subprocess.run(run_cmd, capture_output=True, text=True, timeout=30)
            if proc.returncode != 0:
                return False, (proc.stderr or proc.stdout or "Failed to start Docker container").strip()
            self._container_started = True
            return True, ""
        except (OSError, subprocess.TimeoutExpired) as e:
            return False, str(e)

    def update_root(self, project_root: str) -> None:
        resolved = str(Path(project_root).resolve())
        if resolved != self.project_root:
            self.shutdown()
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

    def _exec_in_container(self, inner_argv: list[str]) -> tuple[bool, str, str]:
        ok, err = self._ensure_container()
        if not ok:
            return False, "", err

        docker_cmd = [
            "docker", "exec",
            "-w", self._container_cwd(),
            self.container_name,
            *inner_argv,
        ]
        try:
            proc = subprocess.Popen(
                docker_cmd,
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

            ok, out_text, err_text = self._exec_in_container(["sh", "-c", cmd])
            if out_text:
                accumulated.append(f"$ {cmd}\n{out_text}")
            else:
                accumulated.append(f"$ {cmd}")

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
        translated = translate_argv_for_docker(argv, self.project_root)
        ok, out_text, err_text = self._exec_in_container(translated)
        if not ok:
            return json.dumps({"success": False, "error": err_text, "output": out_text})
        return json.dumps({"success": True, "output": out_text})

    def shutdown(self) -> None:
        while self._bg_procs:
            proc = self._bg_procs.pop()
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

        if self._container_started:
            try:
                subprocess.run(
                    ["docker", "rm", "-f", self.container_name],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                pass
            self._container_started = False
