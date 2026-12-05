import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import api.projects as projects_api
import app as rustin_app
import main as rustin_main


class TestProjectPickerAndDockerWidget(unittest.TestCase):
    def test_pick_directory_endpoint_selected_and_cancelled(self):
        with patch("api.projects._open_native_folder_dialog", return_value=r"C:\projects\demo"):
            res = asyncio.run(projects_api.pick_directory(None))
            self.assertEqual(res, {"path": r"C:\projects\demo", "cancelled": False})

        with patch("api.projects._open_native_folder_dialog", return_value=""):
            res_cancel = asyncio.run(projects_api.pick_directory(None))
            self.assertEqual(res_cancel, {"path": "", "cancelled": True})

    def test_desktop_api_pick_folder(self):
        desktop_api = rustin_main.DesktopApi()
        mock_window = MagicMock()
        mock_window.create_file_dialog.return_value = (r"C:/projects/demo",)
        desktop_api._window = mock_window

        chosen = desktop_api.pick_folder()
        self.assertEqual(chosen, os.path.normpath(r"C:/projects/demo"))

        mock_window.create_file_dialog.return_value = None
        self.assertEqual(desktop_api.pick_folder(), "")

    def test_desktop_api_exposes_only_pick_folder_no_recursion(self):
        import inspect
        import webview

        api = rustin_main.DesktopApi()
        w = webview.create_window("t", "http://localhost:8000", js_api=api)
        api._window = w
        try:
            exposed_objects = []
            functions = {}

            def get_functions(obj, base_name=""):
                obj_id = id(obj)
                if obj_id in exposed_objects:
                    return
                exposed_objects.append(obj_id)
                for name in dir(obj):
                    if name.startswith("_"):
                        continue
                    attr = getattr(obj, name)
                    if not getattr(attr, "_serializable", True):
                        continue
                    full_name = f"{base_name}.{name}" if base_name else name
                    if inspect.ismethod(attr) or inspect.isfunction(attr):
                        functions[full_name] = True
                    elif inspect.isclass(attr) or (
                        isinstance(attr, object) and not callable(attr) and hasattr(attr, "__module__")
                    ):
                        get_functions(attr, full_name)

            get_functions(api)
            self.assertEqual(set(functions.keys()), {"pick_folder"})
        finally:
            if w in webview.windows:
                webview.windows.remove(w)

    def test_update_settings_widgets_shows_docker_switch_outside_project(self):
        captured = {}

        class FakeChatSettings:
            def __init__(self, widgets):
                captured["widgets"] = widgets

            async def send(self):
                return {}

        with patch("app.is_docker_installed", return_value=True), patch(
            "app.cl.ChatSettings", side_effect=FakeChatSettings
        ), patch("app.cl.user_session") as mock_session:
            mock_session.get.return_value = {}
            asyncio.run(rustin_app.update_settings_widgets(False, {}))

        widget_ids = [w.id for w in captured["widgets"]]
        self.assertIn("use_docker_sandbox", widget_ids)
        self.assertNotIn("terminal_access", widget_ids)

    def test_get_active_project_id_reads_chainlit_session_environ_cookie(self):
        class FakeWsSession:
            def __init__(self):
                self.environ = {"HTTP_COOKIE": "foo=1; active_project_id=proj-123"}

        class FakeContext:
            def __init__(self):
                self.session = FakeWsSession()

        self.assertEqual(rustin_app._cookie_from_session(FakeWsSession(), "active_project_id"), "proj-123")

        dl = rustin_app.CustomSQLAlchemyDataLayer.__new__(rustin_app.CustomSQLAlchemyDataLayer)
        with patch("app.get_context", return_value=FakeContext()):
            token = rustin_app.active_project_var.set(None)
            try:
                self.assertEqual(dl._get_active_project_id(), "proj-123")
            finally:
                rustin_app.active_project_var.reset(token)

    def test_update_settings_widgets_shows_terminal_access_when_in_project(self):
        captured = {}

        class FakeChatSettings:
            def __init__(self, widgets):
                captured["widgets"] = widgets

            async def send(self):
                return {}

        with patch("app.is_docker_installed", return_value=False), patch(
            "app.cl.ChatSettings", side_effect=FakeChatSettings
        ), patch("app.cl.user_session") as mock_session:
            mock_session.get.return_value = {}
            asyncio.run(rustin_app.update_settings_widgets(True, {}))

        widget_ids = [w.id for w in captured["widgets"]]
        self.assertIn("terminal_access", widget_ids)


if __name__ == "__main__":
    unittest.main()
