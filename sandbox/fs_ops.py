import datetime
import re
import shutil
from pathlib import Path
from typing import Optional

from sandbox.shell import _check_path_args, resolve_in_project

PROTECTED = {".git", ".model"}
_PKG_RE = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._\-/@=<>~^!*\[\],]*$")


def _is_protected(root_path: Path, target: Path) -> bool:
    try:
        rel_parts = target.relative_to(root_path).parts
    except ValueError:
        return True
    if not rel_parts:
        return True
    return rel_parts[0] in PROTECTED


def list_directory(root: str, path: str = ".", max_entries: int = 200) -> str:
    try:
        target = resolve_in_project(root, path)
    except PermissionError as e:
        return f"Error: {e}"

    if not target.exists():
        return f"Error: Path '{path}' does not exist."
    if not target.is_dir():
        return f"Error: '{path}' is not a directory."

    try:
        entries = sorted(target.iterdir(), key=lambda p: p.name.lower())
    except OSError as e:
        return f"Error listing '{path}': {e}"

    if not entries:
        return f"Directory '{path}' is empty."

    lines: list[str] = []
    for entry in entries[:max_entries]:
        if entry.is_dir():
            lines.append(f"{entry.name}/")
        else:
            try:
                size = entry.stat().st_size
                lines.append(f"{entry.name} ({size} bytes)")
            except OSError:
                lines.append(entry.name)

    if len(entries) > max_entries:
        lines.append(f"...[{len(entries) - max_entries} more entries truncated]")

    return "\n".join(lines)


def make_directory(root: str, path: str) -> str:
    try:
        target = resolve_in_project(root, path)
        target.mkdir(parents=True, exist_ok=True)
        return f"Created directory '{path}'."
    except PermissionError as e:
        return f"Error: {e}"
    except OSError as e:
        return f"Error creating directory '{path}': {e}"


def move_path(root: str, src: str, dst: str) -> str:
    try:
        root_p = Path(root).resolve()
        src_p = resolve_in_project(root, src)
        dst_p = resolve_in_project(root, dst)
    except PermissionError as e:
        return f"Error: {e}"

    if _is_protected(root_p, src_p) or _is_protected(root_p, dst_p):
        return "Error: Cannot move protected path (.git, .model) or project root."
    if not src_p.exists():
        return f"Error: Source '{src}' does not exist."
    if dst_p.exists():
        return f"Error: Destination '{dst}' already exists."

    try:
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_p), str(dst_p))
        return f"Moved '{src}' to '{dst}'."
    except OSError as e:
        return f"Error moving '{src}' to '{dst}': {e}"


def copy_path(root: str, src: str, dst: str) -> str:
    try:
        src_p = resolve_in_project(root, src)
        dst_p = resolve_in_project(root, dst)
    except PermissionError as e:
        return f"Error: {e}"

    if not src_p.exists():
        return f"Error: Source '{src}' does not exist."
    if dst_p.exists():
        return f"Error: Destination '{dst}' already exists."

    try:
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        if src_p.is_dir():
            shutil.copytree(src_p, dst_p)
        else:
            shutil.copy2(src_p, dst_p)
        return f"Copied '{src}' to '{dst}'."
    except OSError as e:
        return f"Error copying '{src}' to '{dst}': {e}"


def delete_path(root: str, path: str) -> str:
    try:
        root_p = Path(root).resolve()
        target = resolve_in_project(root, path)
    except PermissionError as e:
        return f"Error: {e}"

    if _is_protected(root_p, target):
        return "Error: Cannot delete protected path (.git, .model) or project root."
    if not target.exists():
        return f"Error: Path '{path}' does not exist."

    trash_dir = root_p / ".model" / "trash"
    trash_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    base_name = f"{stamp}_{target.name}"
    dest = trash_dir / base_name
    counter = 1
    while dest.exists():
        dest = trash_dir / f"{base_name}_{counter}"
        counter += 1

    try:
        shutil.move(str(target), str(dest))
        return f"Moved '{path}' to .model/trash/{dest.name} (recoverable)."
    except OSError as e:
        return f"Error deleting '{path}': {e}"


def _project_python(root: str) -> str:
    root_p = Path(root).resolve()
    candidates = [
        root_p / "venv" / "Scripts" / "python.exe",
        root_p / ".venv" / "Scripts" / "python.exe",
        root_p / "venv" / "bin" / "python",
        root_p / ".venv" / "bin" / "python",
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return shutil.which("python") or "python"


def build_run_script_argv(
    root: str, path: str, args: Optional[list[str]] = None
) -> tuple[bool, list[str] | str]:
    try:
        target = resolve_in_project(root, path)
    except PermissionError as e:
        return False, f"Error: {e}"

    if not target.exists():
        return False, f"Error: Script '{path}' does not exist."
    if not target.is_file():
        return False, f"Error: '{path}' is not a file."

    ext = target.suffix.lower()
    if ext == ".py":
        base = [_project_python(root), str(target)]
    elif ext in (".js", ".mjs", ".cjs"):
        base = [shutil.which("node") or "node", str(target)]
    else:
        return False, f"Error: Unsupported script extension '{ext}'. Only .py, .js, .mjs, .cjs are supported."

    arg_list = [str(a) for a in (args or [])]
    err = _check_path_args(root, arg_list)
    if err:
        return False, f"Error: {err}"

    return True, base + arg_list


def build_install_argv(
    root: str, manager: str, packages: list[str]
) -> tuple[bool, list[str] | str]:
    mgr = (manager or "").strip().lower()
    if mgr not in ("pip", "npm"):
        return False, "Error: manager must be 'pip' or 'npm'."
    if not packages or not (1 <= len(packages) <= 20):
        return False, "Error: Provide between 1 and 20 package names."

    cleaned: list[str] = []
    for pkg in packages:
        p = str(pkg).strip()
        if not _PKG_RE.fullmatch(p):
            return False, f"Error: Invalid package specification '{pkg}'."
        cleaned.append(p)

    if mgr == "pip":
        return True, [_project_python(root), "-m", "pip", "install", *cleaned]
    return True, [shutil.which("npm") or "npm", "install", *cleaned]
