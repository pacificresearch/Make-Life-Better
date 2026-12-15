"""Local dashboard: stdlib http.server, read-only, loopback by default.

Non-loopback binds are refused unless --allow-remote, and then a random access token is required on every
request. The Host header is checked to blunt DNS-rebinding. GET only. Each request opens the database read-only.
"""
from __future__ import annotations

import http.server
import ipaddress
import json
import secrets
import urllib.parse

from . import db, health, reports

LOOPBACK_NAMES = ("localhost",)


class RefusedBind(db.GoatError):
    pass


def is_loopback(host: str) -> bool:
    if host in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_bind(host: str, allow_remote: bool):
    if not is_loopback(host) and not allow_remote:
        raise RefusedBind(f"refusing to bind dashboard to non-loopback address {host!r}; use 127.0.0.1 "
                          "(or pass --allow-remote, which also enforces a random access token)")


def make_handler(db_file, *, token=None, allowed_hosts=()):
    class Handler(http.server.BaseHTTPRequestHandler):
        server_version = "goat-dashboard"
        sys_version = ""

        def log_message(self, fmt, *args):  # keep request logs off stdout noise; no query strings (token) logged
            pass

        def _send(self, code, body, ctype):
            data = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            host = (self.headers.get("Host") or "").lower()
            allowed = getattr(self.server, "allowed_hosts", allowed_hosts)
            if allowed and host not in allowed:
                return self._send(421, "misdirected request", "text/plain; charset=utf-8")
            url = urllib.parse.urlsplit(self.path)
            if token is not None:
                q = urllib.parse.parse_qs(url.query)
                supplied = (q.get("token") or [self.headers.get("X-Goat-Token") or ""])[0]
                if not secrets.compare_digest(supplied, token):
                    return self._send(403, "forbidden", "text/plain; charset=utf-8")
            try:
                conn = db.connect(db_file, readonly=True)
            except Exception:
                return self._send(503, "FINANCIAL RESULT: UNVERIFIED (database unavailable)", "text/plain; charset=utf-8")
            try:
                if url.path == "/":
                    return self._send(200, reports.render_html(reports.build(conn), refresh_seconds=60), "text/html; charset=utf-8")
                if url.path == "/api/status.json":
                    return self._send(200, json.dumps(reports.build(conn), default=str), "application/json")
                if url.path == "/healthz":
                    return self._send(200, json.dumps(health.check(conn), default=str), "application/json")
                return self._send(404, "not found", "text/plain; charset=utf-8")
            except Exception as e:
                return self._send(500, f"error: {type(e).__name__}", "text/plain; charset=utf-8")
            finally:
                conn.close()

        def do_POST(self):  # noqa: N802
            self._send(405, "read-only dashboard", "text/plain; charset=utf-8")

        do_PUT = do_DELETE = do_PATCH = do_POST

    return Handler


def build_server(db_file, host="127.0.0.1", port=8765, allow_remote=False):
    check_bind(host, allow_remote)
    token = secrets.token_urlsafe(24) if not is_loopback(host) else None
    srv = http.server.ThreadingHTTPServer((host, port), make_handler(db_file, token=token))
    real_port = srv.server_address[1]
    srv.allowed_hosts = () if token else (f"127.0.0.1:{real_port}", f"localhost:{real_port}", "127.0.0.1", "localhost")
    return srv, token


def serve(db_file, host="127.0.0.1", port=8765, allow_remote=False):
    srv, token = build_server(db_file, host, port, allow_remote)
    url = f"http://{host}:{srv.server_address[1]}/" + (f"?token={token}" if token else "")
    print(f"dashboard (read-only) at {url}  - Ctrl+C to stop", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
