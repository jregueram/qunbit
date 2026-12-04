import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from backend.desktop_app import available, dashboard_stamp, refresh_installed_panel


class Desktop(unittest.TestCase):
    def test_installed_frontend_waits_for_safe_reload_then_advances_once(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            script = folder / "app.js"
            script.write_text("first")
            old = dashboard_stamp(folder)
            script.write_text("second")
            current = dashboard_stamp(folder)
            panel = Mock()
            panel.evaluate_js.side_effect = [False, True]
            origin = "http://127.0.0.1:8765"
            self.assertEqual(refresh_installed_panel(panel, old, current, origin), old)
            self.assertEqual(refresh_installed_panel(panel, old, current, origin), current)
            self.assertEqual(refresh_installed_panel(panel, current, current, origin), current)
            self.assertEqual(panel.evaluate_js.call_count, 2)

    def test_remote_requires_owner_mode_origin_and_live_roundtrip(self):
        remote = "https://qunbit-test.onrender.com"
        good = {"origin": remote, "mode": "paper", "engine_connected": True, "owner_exists": True}
        for update, expected in (({}, True), ({"engine_connected": False}, False),
                                 ({"owner_exists": None}, False), ({"mode": "anything"}, False),
                                 ({"origin": "http://127.0.0.1:8765"}, False)):
            with self.subTest(update=update):
                reply = io.BytesIO(json.dumps(good | update).encode())
                with patch("backend.desktop_app.urlopen", return_value=reply):
                    self.assertIs(available(remote, remote=True, timeout=1), expected)

    @unittest.skipUnless(sys.platform == "win32" and os.getenv("QUNBIT_TEST_WEBVIEW") == "1",
                         "Smoke nativo opcional de WebView2 en escritorio Windows")
    def test_native_webview2_loads_shared_login_without_an_account(self):
        import webview
        from functools import partial
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

        class Static(SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        root = Path(__file__).resolve().parents[1]
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Static, directory=root / "dashboard"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            answer = []
            surface = webview.create_window("Prueba privada de WebView2",
                                            f"http://127.0.0.1:{server.server_port}/", hidden=True)
            def verify():
                try:
                    if surface.events.loaded.wait(15):
                        answer.append(surface.evaluate_js(
                            "!!document.querySelector('#account-form input[type=password]') "
                            "&& !!document.querySelector('#signup') && /Edg\\//.test(navigator.userAgent)"
                        ))
                finally:
                    surface.destroy()
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as storage:
                webview.start(verify, gui="edgechromium", private_mode=True, storage_path=storage)
            self.assertEqual(answer, [True])
        finally:
            server.shutdown()
            server.server_close()
