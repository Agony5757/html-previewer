"""Browser-assisted Gitea login using a loopback, one-time-code flow."""
from __future__ import annotations

import html
import json
import secrets
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .client import PreviewClient, PreviewError

_CALLBACK_PATH = "/callback"


class _CallbackHandler(BaseHTTPRequestHandler):
    server_version = "preview-publish-cli"

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        if self.server.result is not None or parsed.path != _CALLBACK_PATH:
            self._respond(200, "Waiting for authorization.")
            return
        params = urllib.parse.parse_qs(parsed.query)
        code = (params.get("code") or [""])[0]
        error = (params.get("error") or [""])[0]
        state = (params.get("state") or [""])[0]
        if state != self.server.expected_state:
            error, code = "callback state mismatch", ""
        if code and not error:
            self.server.result = {"code": code}
            body = "<h1>Login complete</h1><p>You can return to the terminal.</p>"
        else:
            error = error or "authorization failed"
            self.server.result = {"error": error}
            body = f"<h1>Login failed</h1><p>{html.escape(error)}</p>"
        self.server.done.set()
        self._respond(200, body)

    def _respond(self, status: int, body: str) -> None:
        content = ("<!doctype html><html><head><meta charset='utf-8'>"
                   "<title>preview-publish</title></head>"
                   f"<body>{body}</body></html>").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, fmt, *args) -> None:
        pass


class _CallbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, expected_state: str):
        super().__init__(("127.0.0.1", 0), _CallbackHandler)
        self.expected_state = expected_state
        self.result = None
        self.done = threading.Event()


def _base_url(server_url: str) -> str:
    base = (server_url or "").strip().rstrip("/")
    parsed = urllib.parse.urlsplit(base)
    if (parsed.scheme not in ("http", "https") or not parsed.netloc
            or parsed.query or parsed.fragment):
        raise PreviewError("base URL must be a valid http:// or https:// URL")
    return base


def exchange_cli_code(server_url: str, code: str, key_name: str,
                      timeout: float = 30.0) -> dict:
    base = _base_url(server_url)
    body = json.dumps({"code": code, "name": key_name}).encode("utf-8")
    request = urllib.request.Request(
        base + "/_api/auth/exchange", data=body, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", "")
        except (UnicodeDecodeError, ValueError, AttributeError):
            pass
        raise PreviewError(detail or f"HTTP {exc.code} {exc.reason}", exc.code) from None
    except urllib.error.URLError as exc:
        raise PreviewError(f"cannot reach {base}: {exc.reason}") from None
    except (UnicodeDecodeError, ValueError):
        raise PreviewError("server returned an invalid exchange response") from None
    if not isinstance(data.get("api_key"), str) or not data["api_key"]:
        raise PreviewError("server returned no API token")
    return data


def browser_login(server_url: str, *, open_browser: bool = True,
                  timeout: float = 600.0, key_name: str | None = None) -> dict:
    """Authorize through Gitea and return a verified local API token."""
    base = _base_url(server_url)
    configured = PreviewClient(base, timeout=15).auth_session()
    if not configured.get("gitea_enabled"):
        raise PreviewError("server does not have Gitea OAuth enabled")
    state = secrets.token_urlsafe(24)
    callback_server = _CallbackServer(state)
    thread = threading.Thread(
        target=callback_server.serve_forever, name="preview-auth-callback", daemon=True)
    thread.start()
    callback_url = (f"http://127.0.0.1:{callback_server.server_address[1]}"
                    f"{_CALLBACK_PATH}")
    authorize_url = base + "/_api/auth/cli/login?" + urllib.parse.urlencode({
        "redirect_uri": callback_url, "state": state,
    })
    name = (key_name or f"preview-publish @ {socket.gethostname()}").strip()[:100]
    print(f"Authorize preview-publish in your browser:\n  {authorize_url}")
    if open_browser:
        webbrowser.open(authorize_url)
    print("Waiting for authorization (Ctrl+C to cancel)...")
    try:
        if not callback_server.done.wait(timeout):
            raise PreviewError(f"timed out after {timeout:.0f}s waiting for authorization")
    except KeyboardInterrupt:
        raise PreviewError("login canceled") from None
    finally:
        callback_server.shutdown()
        callback_server.server_close()
        thread.join(timeout=2)

    result = callback_server.result or {}
    if result.get("error"):
        raise PreviewError(result["error"])
    code = result.get("code", "")
    if not code:
        raise PreviewError("browser callback returned no authorization code")
    exchanged = exchange_cli_code(base, code, name or "preview-publish CLI")
    token = exchanged["api_key"]
    status = PreviewClient(base, api_key=token, timeout=15).auth_session()
    if not status.get("authenticated"):
        raise PreviewError("the issued token failed verification")
    return {**exchanged, "base_url": base}
