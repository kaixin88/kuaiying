#!/usr/bin/env python3
"""飞牛统一网关适配：把 Unix Socket 请求转发到本机 Web 服务。

飞牛会把 /app/KuaiyingAuto/... 的请求转发到 app.sock；网页本身仍只监听
127.0.0.1 的私有端口，并由本代理注入网页密钥，避免把端口和密钥暴露给局域网。
"""
from __future__ import annotations

import http.client
import os
import re
import socket
import struct
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer

PREFIX = os.environ.get("GATEWAY_PREFIX", "/app/KuaiyingAuto").rstrip("/")
SOCKET_PATH = Path(os.environ["SOCKET_PATH"])
UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "127.0.0.1")
UPSTREAM_PORT = int(os.environ.get("UPSTREAM_PORT", "18765"))
TOKEN_FILE = Path(os.environ.get("UI_TOKEN_FILE", "ui-token.txt"))
MAX_BODY = 2_000_000
# 飞牛网关通常以 root 连接；额外代理用户由部署者显式声明 UID。
TRUSTED_UIDS = {0, os.getuid()} | {int(value) for value in
    os.environ.get("KUAIYING_GATEWAY_UIDS", "").split(",") if value.strip().isdigit()}


class GatewayHandler(BaseHTTPRequestHandler):
    server_version = "KuaiyingGateway/1.0"
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def address_string(self):
        return "fnos-gateway"

    def _token(self) -> str:
        try:
            return TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def _target_path(self) -> str:
        path = self.path.split("#", 1)[0]
        if path.startswith(PREFIX):
            path = path[len(PREFIX):] or "/"
        if not path.startswith("/"):
            path = "/" + path
        return path

    def _proxy(self):
        if not hasattr(socket, "SO_PEERCRED"):
            self._send(403, b"Unable to verify local gateway identity.", "text/plain")
            return
        _, uid, _ = struct.unpack("3i", self.connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        if uid not in TRUSTED_UIDS:
            self.close_connection = True
            self._send(403, b"Local gateway identity is not authorized.", "text/plain")
            return
        token = self._token()
        if len(token) < 32:
            self._send(503, b"Kuaiying is starting, please retry.", "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            self._send(400, b"Invalid request length.", "text/plain")
            return
        body = self.rfile.read(length) if length else None
        headers = {}
        for key, value in self.headers.items():
            if key.lower() not in ("host", "authorization", "content-length", "connection",
                                   "transfer-encoding", "proxy-connection"):
                headers[key] = value
        headers["Authorization"] = "Bearer " + token
        headers["X-Forwarded-Prefix"] = PREFIX
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=120)
        try:
            conn.request(self.command, self._target_path(), body=body, headers=headers)
            response = conn.getresponse()
            payload = response.read()
            upstream_len = response.getheader("Content-Length")
            self._send(response.status, payload, response.getheader("Content-Type") or "application/octet-stream",
                       content_length=int(upstream_len) if (upstream_len and upstream_len.isdigit()) else None)
        except OSError:
            self._send(502, b"Kuaiying service is not ready.", "text/plain; charset=utf-8")
        finally:
            conn.close()

    def _send(self, status: int, body: bytes, content_type: str, content_length: int | None = None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length if content_length is not None else len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if self.path == PREFIX:
            self.send_response(302)
            self.send_header("Location", PREFIX + "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self._proxy()

    def do_HEAD(self):
        self.do_GET()

    def do_POST(self):
        self._proxy()

    def do_PUT(self):
        self._proxy()

    def do_DELETE(self):
        self._proxy()

    def log_message(self, fmt, *args):
        message = re.sub(r"([?&]key=)[^&\s\"]+", r"\1[redacted]", fmt % args)
        print(f"[{self.log_date_time_string()}] {self.address_string()} {message}", flush=True)


class GatewayServer(ThreadingMixIn, UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    SOCKET_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        SOCKET_PATH.unlink()
    except FileNotFoundError:
        pass
    with GatewayServer(str(SOCKET_PATH), GatewayHandler) as httpd:
        os.chmod(SOCKET_PATH, 0o660)
        print(f"gateway listening on {SOCKET_PATH} -> {UPSTREAM_HOST}:{UPSTREAM_PORT}", flush=True)
        httpd.serve_forever()


if __name__ == "__main__":
    main()
