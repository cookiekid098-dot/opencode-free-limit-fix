#!/usr/bin/env python3
"""Tiny no-dependency web server for the ping dashboard.

Serves:
  GET /        -> index.html (the dashboard)
  GET /ping    -> 204 No Content (measuring endpoint)
  GET /info    -> JSON with basic server info
  GET /health  -> "ok"
"""
import json
import os
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
START = time.time()
HOSTNAME = socket.gethostname()
UNAME = os.uname()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "PingSrv/1.0"

    def log_message(self, fmt, *args):  # keep logs small
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _common(self, code, ctype=None, length=0, extra=None):
        self.send_response(code)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("X-Server-Time", str(int(time.time() * 1000)))
        self.send_header("Content-Length", str(length))
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()

    def do_OPTIONS(self):
        self._common(204)

    def do_HEAD(self):
        path = urlparse(self.path).path
        if path in ("/ping", "/ping/"):
            self._common(204)
        else:
            self._common(200)

    def do_GET(self):
        path = urlparse(self.path).path

        if path in ("/ping", "/ping/"):
            self._common(204)
            return

        if path == "/health":
            body = b"ok"
            self._common(200, "text/plain; charset=utf-8", len(body))
            self.wfile.write(body)
            return

        if path == "/info":
            body = json.dumps({
                "hostname": HOSTNAME,
                "os": f"{UNAME.sysname} {UNAME.release}",
                "arch": UNAME.machine,
                "python": sys.version.split()[0],
                "pid": os.getpid(),
                "uptime": round(time.time() - START, 1),
                "time": int(time.time() * 1000),
            }).encode()
            self._common(200, "application/json", len(body))
            self.wfile.write(body)
            return

        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    body = f.read()
            except OSError:
                self._common(500, "text/plain", 21)
                self.wfile.write(b"index.html is missing")
                return
            self._common(200, "text/html; charset=utf-8", len(body))
            self.wfile.write(body)
            return

        if path == "/favicon.ico":
            self._common(204)
            return

        body = b"not found"
        self._common(404, "text/plain; charset=utf-8", len(body))
        self.wfile.write(body)


def main():
    port = int(os.environ.get("PING_PORT", "8765"))
    host = os.environ.get("PING_HOST", "127.0.0.1")
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    print(f"ping dashboard listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
