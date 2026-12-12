"""Linux gateway identity and credential forwarding regressions."""
import http.client
import importlib.util
import os
import socket
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock


@unittest.skipUnless(os.name == "posix" and hasattr(socket, "SO_PEERCRED"), "requires Linux Unix socket peer credentials")
class GatewayIdentityTests(unittest.TestCase):
    def test_only_trusted_local_peer_receives_forwarded_admin_token(self):
        observed = []
        class Upstream(BaseHTTPRequestHandler):
            def do_GET(self):
                observed.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
            def log_message(self, *_):
                pass

        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        upstream_thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                token = Path(temp) / "token.txt"
                token.write_text("gateway-private-token-at-least-32-characters", encoding="utf-8")
                path = Path(temp) / "app.sock"
                with mock.patch.dict(os.environ, {"SOCKET_PATH": str(path), "UI_TOKEN_FILE": str(token),
                                                  "UPSTREAM_PORT": str(upstream.server_port)}):
                    spec = importlib.util.spec_from_file_location("gateway_under_test", Path(__file__).parents[1] / "gateway.py")
                    gateway = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(gateway)
                server = gateway.GatewayServer(str(path), gateway.GatewayHandler)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                def request():
                    connection = http.client.HTTPConnection("localhost", timeout=3)
                    connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    connection.sock.settimeout(3)
                    connection.sock.connect(str(path))
                    try:
                        connection.request("GET", "/app/KuaiyingAuto/api/state")
                        response = connection.getresponse()
                        body = response.read()
                        return response.status, body
                    finally:
                        connection.close()
                try:
                    self.assertEqual(request(), (200, b"ok"))
                    self.assertEqual(observed, ["Bearer " + token.read_text(encoding="utf-8")])
                    with mock.patch.object(gateway, "TRUSTED_UIDS", set()):
                        self.assertEqual(request()[0], 403)
                    self.assertEqual(len(observed), 1)
                finally:
                    server.shutdown()
                    server.server_close()
                    thread.join(3)
        finally:
            upstream.shutdown()
            upstream.server_close()
            upstream_thread.join(3)
