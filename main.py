import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


def setup_logging(home_dir):
    try:
        log_file = os.path.join(home_dir, "rustin_ai.log")
        f = open(log_file, "w", encoding="utf-8")
        sys.stdout = f
        sys.stderr = f
    except Exception:
        pass


def get_free_port(preferred_port: int = 8000) -> int:
    """Find an available local port dynamically, prioritizing preferred_port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", preferred_port))
            return preferred_port
        except socket.error:
            pass

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for_port(port: int, host: str = "127.0.0.1", timeout: float = 20.0, interval: float = 0.15) -> bool:
    """Poll until the given TCP port accepts connections or timeout expires."""
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(interval)
            if s.connect_ex((host, port)) == 0:
                return True
        time.sleep(interval)
    return False


def ensure_ico_format(png_path: str) -> str:
    if not os.path.exists(png_path):
        return png_path

    ico_path = png_path.rsplit(".", 1)[0] + ".ico"
    if not os.path.exists(ico_path):
        try:
            from PIL import Image

            img = Image.open(png_path)
            img.save(ico_path, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (32, 32), (16, 16)])
        except Exception:
            return png_path
    return ico_path


def start_chainlit(target_file: str, port: int) -> None:
    from chainlit.cli import run_chainlit
    from chainlit.config import config

    os.environ["CHAINLIT_PORT"] = str(port)
    os.environ["CHAINLIT_HOST"] = "127.0.0.1"

    config.run.headless = True
    config.run.watch = False

    run_chainlit(target_file)


def setup_persistent_workspace():
    if not getattr(sys, "frozen", False):
        return None

    home_dir = Path.home() / ".rustin_ai"
    home_dir.mkdir(parents=True, exist_ok=True)
    meipass = Path(sys._MEIPASS)

    for asset in ("app.py", "chainlit.md", ".chainlit", "public"):
        src = meipass / asset
        dst = home_dir / asset
        if src.exists() and not dst.exists():
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)

    os.chdir(home_dir)
    return home_dir


class DesktopApi:
    """JS-callable desktop bridge exposed as window.pywebview.api."""

    def __init__(self):
        # Prefix with '_' so pywebview's inject_pywebview skips traversing the Window graph.
        self._window = None

    def pick_folder(self) -> str:
        import webview

        win = self._window or (webview.windows[0] if webview.windows else None)
        if not win:
            return ""

        file_dialog = getattr(webview, "FileDialog", None)
        mode = file_dialog.FOLDER if file_dialog else webview.FOLDER_DIALOG
        result = win.create_file_dialog(mode)
        if not result:
            return ""
        selected = result[0] if isinstance(result, (list, tuple)) else result
        return os.path.normpath(str(selected)) if selected else ""


if __name__ == "__main__":
    import webview

    home_dir = setup_persistent_workspace()
    if home_dir:
        setup_logging(home_dir)

    chainlit_script = "app.py"
    port = get_free_port()

    server_thread = threading.Thread(
        target=start_chainlit, args=(chainlit_script, port), daemon=True
    )
    server_thread.start()

    wait_for_port(port, timeout=25.0, interval=0.15)

    icon_path = os.path.abspath(os.path.join("public", "logo_dark.png"))
    if sys.platform.startswith("win"):
        icon_path = ensure_ico_format(icon_path)

    desktop_api = DesktopApi()
    window = webview.create_window(
        title="Rustin AI",
        url=f"http://localhost:{port}",
        js_api=desktop_api,
        width=1000,
        height=750,
        resizable=True,
    )
    desktop_api._window = window

    if sys.platform.startswith("win"):
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("rustin.ai.coding.agent.1.0")
        except Exception:
            pass
    webview.start(private_mode=False, icon=icon_path)
