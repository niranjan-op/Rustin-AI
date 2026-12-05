import socket
import threading
import time
import unittest

from agent.nodes import fallback_chat_title
from main import wait_for_port


class TestStartupAndHelpers(unittest.TestCase):
    def test_wait_for_port_returns_immediately_when_server_listening(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]

        def _accept_once():
            try:
                conn, _ = srv.accept()
                conn.close()
            except Exception:
                pass

        t = threading.Thread(target=_accept_once, daemon=True)
        t.start()
        try:
            t0 = time.perf_counter()
            ok = wait_for_port(port, timeout=3.0, interval=0.05)
            elapsed = time.perf_counter() - t0
            self.assertTrue(ok)
            self.assertLess(elapsed, 1.0)
        finally:
            srv.close()

    def test_wait_for_port_times_out_when_closed(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
        s.close()

        ok = wait_for_port(closed_port, timeout=0.25, interval=0.05)
        self.assertFalse(ok)

    def test_fallback_chat_title_truncates_cleanly(self):
        title = fallback_chat_title("Build a full-stack Flask weather dashboard with charts and SQLite storage")
        self.assertEqual(title, "Build a full-stack Flask weather dashboard")
        self.assertEqual(fallback_chat_title(""), "New Chat")


if __name__ == "__main__":
    unittest.main()
