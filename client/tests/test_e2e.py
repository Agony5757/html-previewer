"""End-to-end tests: boot the real server (from the repo checkout) and drive
the client library + CLI against it. Skipped when the server sources are not
present (e.g. inside the sdist/wheel).
"""
from __future__ import annotations

import io
import json
import contextlib
import http.client
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from html_previewer import PreviewClient, PreviewError
from html_previewer import auth as client_auth
from html_previewer import cli
from html_previewer import config as client_config

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER = REPO_ROOT / "server" / "preview_api.py"
API_KEY = "e2e-test-key-123"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _fetch(url: str):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.read()


class _FakeGiteaHandler(BaseHTTPRequestHandler):
    def _json(self, status: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/login/oauth/access_token":
            return self._json(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length", "0"))
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        self.server.forms.append(form)
        token = "gitea-access-" + form.get("code", [""])[0]
        self.server.tokens[token] = dict(self.server.profile)
        self._json(200, {"access_token": token, "token_type": "bearer"})

    def do_GET(self):
        if self.path != "/api/v1/user":
            return self._json(404, {"error": "not found"})
        token = self.headers.get("Authorization", "").removeprefix("token ")
        profile = self.server.tokens.get(token)
        if profile is None:
            return self._json(401, {"error": "bad token"})
        self._json(200, profile)

    def log_message(self, fmt, *args):
        pass


def _raw(base: str, path: str, method: str = "GET", headers=None, body=None):
    parsed = urllib.parse.urlsplit(base)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        return response.status, dict(response.getheaders()), data
    finally:
        conn.close()


def _json_request(base: str, path: str, method: str = "GET", headers=None,
                  payload=None):
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    merged = {"Content-Type": "application/json", **(headers or {})}
    status, headers, data = _raw(base, path, method, merged, body)
    return status, headers, json.loads(data.decode("utf-8"))


@unittest.skipUnless(SERVER.exists(), f"server sources not found: {SERVER}")
class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="preview-e2e-")
        tmp = Path(cls.tmp.name)
        cls.port = _free_port()
        env = {
            **os.environ,
            "PREVIEW_API_KEY": API_KEY,
            "PREVIEW_BIND": "127.0.0.1",
            "PREVIEW_PORT": str(cls.port),
            "PREVIEW_SERVE_STATIC": "1",
            "PREVIEW_PUBLIC_HOST": f"127.0.0.1:{cls.port}",
            "PREVIEW_PUBLIC_SCHEME": "http",
            "PREVIEW_LIVE_ROOT": str(tmp / "live"),
            "PREVIEW_STATE_DIR": str(tmp / "state"),
            "PREVIEW_STATIC_DIR": str(tmp / "static"),
            "PREVIEW_GIT_ENABLED": "0",
        }
        cls.proc = subprocess.Popen(
            [sys.executable, str(SERVER)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.client = PreviewClient(cls.base, api_key=API_KEY)
        deadline = time.monotonic() + 15
        while True:
            if cls.proc.poll() is not None:
                out = cls.proc.stdout.read() if cls.proc.stdout else ""
                raise RuntimeError(f"server died during startup:\n{out}")
            try:
                status, _ = _fetch(f"{cls.base}/_api/health")
                if status == 200:
                    break
            except urllib.error.URLError:
                pass
            if time.monotonic() > deadline:
                cls.tearDownClass()
                raise RuntimeError("server did not come up within 15s")
            time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        if cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        cls.tmp.cleanup()

    # -- helpers ------------------------------------------------------------

    def _site(self, name: str, *, with_index: bool = True) -> Path:
        root = Path(self.tmp.name) / "sites" / name
        (root / "assets").mkdir(parents=True, exist_ok=True)
        (root / "pages").mkdir(parents=True, exist_ok=True)
        (root / "assets" / "style.css").write_text("body{color:red}",
                                                   encoding="utf-8")
        (root / "pages" / "about.html").write_text("<p>about</p>",
                                                   encoding="utf-8")
        if with_index:
            (root / "index.html").write_text(
                "<h1>hello e2e</h1>", encoding="utf-8")
        return root

    def _unique(self, prefix: str) -> str:
        return f"{prefix}-{self.id().rsplit('.', 1)[-1].lower()}"

    # -- tests ----------------------------------------------------------------

    def test_health(self):
        self.assertIs(self.client.health()["ok"], True)

    def test_cache_control_on_every_response(self):
        def check(response):
            self.assertEqual(response.headers.get_all("Cache-Control"),
                             ["no-cache"])

        with urllib.request.urlopen(f"{self.base}/_api/health", timeout=10) as r:
            check(r)
        with urllib.request.urlopen(
                urllib.request.Request(f"{self.base}/_api/health", method="HEAD"),
                timeout=10) as r:
            check(r)

        admin = Path(self.tmp.name) / "live" / "index.html"
        admin.write_text("<h1>admin</h1>", encoding="utf-8")
        with urllib.request.urlopen(f"{self.base}/", timeout=10) as r:
            check(r)

        topic = self._unique("cache")
        res = self.client.publish(self._site(topic), topic=topic)
        with urllib.request.urlopen(res["url"], timeout=10) as r:
            check(r)
        with urllib.request.urlopen(
                urllib.request.Request(res["url"], method="HEAD"), timeout=10) as r:
            check(r)

        checks = (
            (f"{self.base}/missing", "GET", 404),
            (f"{self.base}/_api/list", "GET", 401),
            (f"{self.base}/_api/health", "PATCH", 501),
        )
        for url, method, expected in checks:
            request = urllib.request.Request(url, method=method)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(request, timeout=10)
            self.assertEqual(cm.exception.code, expected)
            check(cm.exception)
            cm.exception.close()

    def test_publish_folder_fetch_and_relative_links(self):
        topic = self._unique("site")
        res = self.client.publish(self._site(topic), topic=topic, expiry="14")
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "create")
        self.assertFalse(res["updated"])
        self.assertTrue(res["has_index_html"])
        self.assertEqual(res["days"], 14)
        url = res["url"]
        self.assertEqual(url, f"{self.base}/{res['hash']}/{topic}/index.html")
        status, body = _fetch(url)
        self.assertEqual(status, 200)
        self.assertIn(b"hello e2e", body)
        status, body = _fetch(f"{self.base}/{res['hash']}/{topic}/pages/about.html")
        self.assertEqual((status, body), (200, b"<p>about</p>"))
        status, body = _fetch(f"{self.base}/{res['hash']}/{topic}/assets/style.css")
        self.assertEqual((status, body), (200, b"body{color:red}"))

    def test_same_name_update_keeps_url(self):
        topic = self._unique("upd")
        site = self._site(topic)
        first = self.client.publish(site, topic=topic)
        site.joinpath("index.html").write_text("<h1>v2</h1>", encoding="utf-8")
        second = self.client.publish(site, topic=topic, expiry="3")
        self.assertTrue(second["updated"])
        self.assertEqual(second["action"], "update")
        self.assertEqual(second["hash"], first["hash"])
        self.assertEqual(second["url"], first["url"])
        self.assertEqual(second["days"], 3)
        _, body = _fetch(first["url"])
        self.assertIn(b"v2", body)

    def test_force_new_mints_new_url(self):
        topic = self._unique("force")
        site = self._site(topic)
        first = self.client.publish(site, topic=topic)
        second = self.client.publish(site, topic=topic, new=True)
        self.assertFalse(second["updated"])
        self.assertNotEqual(second["hash"], first["hash"])
        self.assertNotEqual(second["url"], first["url"])

    def test_dry_run_and_check(self):
        topic = self._unique("dry")
        site = self._site(topic)
        res = self.client.publish(site, topic=topic, dry_run=True)
        self.assertEqual(res["action"], "create")
        self.client.publish(site, topic=topic)
        res = self.client.publish(site, topic=topic, dry_run=True)
        self.assertEqual(res["action"], "update")
        self.assertEqual(res["hash"], self.client.check(topic)["hash"])
        self.assertEqual(self.client.check(topic, new=True)["action"], "create")

    def test_publish_single_html(self):
        page = Path(self.tmp.name) / "page.html"
        page.write_text("<h1>single</h1>", encoding="utf-8")
        res = self.client.publish(page, expiry="2m")
        self.assertEqual(res["ttl_seconds"], 120)
        status, body = _fetch(res["url"])
        self.assertEqual((status, body), (200, b"<h1>single</h1>"))

    def test_page_summary_metadata(self):
        topic = self._unique("summary")
        site = self._site(topic)
        site.joinpath("index.html").write_text(
            """<!doctype html><html><head>
            <title>Fallback title</title>
            <meta property="og:title" content="  页面   摘要  ">
            <meta name="description" content="fallback description">
            <meta property="og:description" content="Tom &amp; Jerry 的预览摘要">
            <meta property="og:image" content="assets/cover.svg">
            </head><body><h1>demo</h1></body></html>""",
            encoding="utf-8")
        site.joinpath("assets", "cover.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg"></svg>', encoding="utf-8")
        res = self.client.publish(site, topic=topic)
        self.assertEqual(res["title"], "页面 摘要")
        self.assertEqual(res["description"], "Tom & Jerry 的预览摘要")
        thumbnail = (
            f"{self.base}/{res['hash']}/{topic}/assets/cover.svg")
        self.assertEqual(res["thumbnail_url"], thumbnail)
        info = self.client.info(res["hash"])["preview"]
        self.assertEqual(info["title"], res["title"])
        self.assertEqual(info["description"], res["description"])
        self.assertEqual(info["thumbnail_url"], thumbnail)
        status, _ = _fetch(thumbnail)
        self.assertEqual(status, 200)

    def test_page_summary_fallback_and_same_name_update(self):
        topic = self._unique("summary-update")
        page = Path(self.tmp.name) / "summary-update.html"
        page.write_text(
            """<title>  Plain\n title </title>
            <meta name="description" content="  A   plain description ">
            <meta property="og:image" content="javascript:alert(1)">
            <meta name="twitter:image" content="data:image/png;base64,AA">""",
            encoding="utf-8")
        first = self.client.publish(page, topic=topic)
        self.assertEqual(first["title"], "Plain title")
        self.assertEqual(first["description"], "A plain description")
        self.assertEqual(first["thumbnail_url"], "")

        page.write_text("<title>Updated title</title>", encoding="utf-8")
        second = self.client.publish(page, topic=topic)
        self.assertTrue(second["updated"])
        self.assertEqual(second["hash"], first["hash"])
        self.assertEqual(second["title"], "Updated title")
        self.assertEqual(second["description"], "")
        self.assertEqual(second["thumbnail_url"], "")

    def test_publish_zip_file(self):
        topic = self._unique("zip")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("index.html", "<h1>zipped</h1>")
            zf.writestr("deep/nested.txt", "deep")
        zpath = Path(self.tmp.name) / "bundle.zip"
        zpath.write_bytes(buf.getvalue())
        res = self.client.publish(zpath, topic=topic)
        status, body = _fetch(res["url"])
        self.assertEqual((status, body), (200, b"<h1>zipped</h1>"))

    def test_autoindex_for_folder_without_index(self):
        topic = self._unique("auto")
        res = self.client.publish(self._site(topic, with_index=False),
                                  topic=topic)
        # the server synthesizes the listing as index.html
        self.assertTrue(res["auto_index"])
        self.assertTrue(res["has_index_html"])
        status, body = _fetch(f"{self.base}/{res['hash']}/{topic}/")
        self.assertEqual(status, 200)
        self.assertIn(b"pages/", body)

    def test_list_info_delete(self):
        topic = self._unique("lifecycle")
        res = self.client.publish(self._site(topic), topic=topic)
        h = res["hash"]
        self.assertIn(h, [p["hash"] for p in self.client.list_previews()])
        info = self.client.info(h)["preview"]
        self.assertEqual((info["hash"], info["topic"], info["status"]),
                         (h, topic, "live"))
        out = self.client.delete(h)
        self.assertEqual(out["status"], "deleted")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            _fetch(res["url"])
        self.assertEqual(cm.exception.code, 404)
        self.assertNotIn(h, [p["hash"] for p in self.client.list_previews()])
        self.assertIn(h, [p["hash"] for p in self.client.list_previews(all=True)])

    def test_expiry_extend_expire_renew(self):
        topic = self._unique("expiry")
        res = self.client.publish(self._site(topic), topic=topic)
        h = res["hash"]
        before = res["expires_at"]
        extended = self.client.expiry(h, "extend", days=5)["preview"]
        self.assertGreaterEqual(extended["expires_at"],
                                before + 5 * 86400 - 60)
        expired = self.client.expiry(h, "expire")["preview"]
        self.assertEqual(expired["status"], "expired")
        # no git archive configured -> nothing to restore from -> 409
        with self.assertRaises(PreviewError) as cm:
            self.client.expiry(h, "renew")
        self.assertEqual(cm.exception.status, 409)

    def test_bad_api_key(self):
        bad = PreviewClient(self.base, api_key="wrong")
        with self.assertRaises(PreviewError) as cm:
            bad.list_previews()
        self.assertEqual(cm.exception.status, 401)
        nokey = PreviewClient(self.base, api_key=None)
        with self.assertRaises(PreviewError):
            nokey.list_previews()

    def test_unsupported_path(self):
        junk = Path(self.tmp.name) / "junk.txt"
        junk.write_text("x", encoding="utf-8")
        with self.assertRaises(PreviewError):
            self.client.publish(junk)
        with self.assertRaises(PreviewError):
            self.client.publish(Path(self.tmp.name) / "missing")

    # -- CLI-level tests ----------------------------------------------------

    def _cli(self, *argv):
        buf = io.StringIO()
        code = 0
        with redirect_stdout(buf):
            code = cli.main([*argv, "--base", self.base, "--key", API_KEY])
        return code, buf.getvalue()

    def _cli_raw(self, *argv):
        """Run the CLI without the automatic --base/--key: capture stderr too."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_cli_publish_list_delete(self):
        topic = self._unique("cli")
        site = self._site(topic)
        code, out = self._cli(str(site), topic, "14")
        self.assertEqual(code, 0)
        self.assertIn(topic, out)
        self.assertIn(self.base, out)
        # the URL printed is fetchable
        url = [l.strip() for l in out.splitlines() if "url:" in l][0].split(None, 1)[1]
        self.assertEqual(_fetch(url)[0], 200)
        code, out = self._cli("--dry-run", str(site), topic)
        self.assertEqual(code, 0)
        self.assertIn("UPDATE in place", out)
        code, out = self._cli("--list", "--json")
        self.assertEqual(code, 0)
        self.assertIn(topic, [p["topic"] for p in json.loads(out)["previews"]])
        code, out = self._cli("--list")
        self.assertEqual(code, 0)
        self.assertIn(topic, out)
        h = json.loads(self._cli("--list", "--json")[1])["previews"][0]["hash"]
        code, out = self._cli("--delete", h)
        self.assertEqual(code, 0)
        self.assertIn("deleted", out)
        code, out = self._cli("--health")
        self.assertEqual((code, out.strip()), (0, f"ok: {self.base} is alive"))

    def test_cli_expiry_requires_action(self):
        code, out = self._cli("--expiry", "deadbeef")
        self.assertEqual(code, 2)

    def test_cli_bad_expiry_fails_fast(self):
        code, out = self._cli(str(self._site(self._unique("badexp"))),
                              self._unique("badexp"), "9z")
        self.assertEqual(code, 2)

    def test_cli_bad_key_reports_error(self):
        buf = io.StringIO()
        import contextlib
        with contextlib.redirect_stderr(buf):
            code = cli.main(["--list", "--base", self.base, "--key", "nope"])
        self.assertEqual(code, 1)
        self.assertIn("401", buf.getvalue())

    # -- login subcommand ---------------------------------------------------

    def _no_env(self):
        """Env copy without preview vars, so status resolution is deterministic."""
        return {k: v for k, v in os.environ.items()
                if k not in ("PREVIEW_API_KEY", "PREVIEW_API_BASE")}

    def test_cli_login_manual_key_requires_base_url(self):
        code, out, err = self._cli_raw("login", "--api-key", API_KEY)
        self.assertEqual(code, 2)
        self.assertIn("requires --base-url", err)

    def test_cli_login_saves_config_and_status_reports_it(self):
        cfgfile = Path(self.tmp.name) / "login" / "config"
        with mock.patch.dict(os.environ, self._no_env(), clear=True):
            code, out, err = self._cli_raw("login", "status",
                                           "--config", str(cfgfile))
            self.assertEqual(code, 1)
            self.assertIn("not set", out)
            self.assertIn("login", err)

            code, out, err = self._cli_raw("login", "--base-url", self.base,
                                           "--api-key", API_KEY,
                                           "--config", str(cfgfile))
            self.assertEqual(code, 0, err)
            self.assertIn("login ok", out)
            self.assertIn(str(cfgfile), out)
            text = cfgfile.read_text(encoding="utf-8")
            self.assertIn(f"PREVIEW_API_BASE={self.base}", text)
            self.assertIn(f"PREVIEW_API_KEY={API_KEY}", text)

            code, out, err = self._cli_raw("login", "status",
                                           "--config", str(cfgfile))
            self.assertEqual(code, 0, err)
            self.assertIn(self.base, out)
            self.assertIn("alive", out)
            self.assertNotIn(API_KEY, out)

    def test_cli_login_browser_prompts_for_base_url(self):
        cfgfile = Path(self.tmp.name) / "login-ia" / "config"
        result = {"api_key": "pv_test", "user": {"login": "giteauser"},
                  "base_url": self.base}
        with mock.patch.dict(os.environ, self._no_env(), clear=True), \
             mock.patch.object(cli, "_prompt_base_url", return_value=f"  {self.base}  "), \
             mock.patch.object(cli, "browser_login", return_value=result) as login:
            code, out, err = self._cli_raw("login", "--config", str(cfgfile))
        self.assertEqual(code, 0, err)
        self.assertIn("login ok", out)
        saved = client_config.load_config(cfgfile)
        self.assertEqual(saved["PREVIEW_API_KEY"], "pv_test")
        self.assertEqual(saved["PREVIEW_API_BASE"], self.base)
        login.assert_called_once()

    def test_browser_login_requires_gitea_enabled(self):
        with self.assertRaises(PreviewError) as cm:
            client_auth.browser_login(self.base, timeout=0.01)
        self.assertIn("does not have Gitea OAuth enabled", str(cm.exception))

    def test_cli_login_invalid_key_fails_without_saving(self):
        cfgfile = Path(self.tmp.name) / "login-bad" / "config"
        code, out, err = self._cli_raw("login", "--base-url", self.base,
                                       "--api-key", "wrong",
                                       "--config", str(cfgfile))
        self.assertEqual(code, 1)
        self.assertIn("invalid", err)
        self.assertFalse(cfgfile.exists())

    def test_cli_login_unreachable_server_fails_without_saving(self):
        cfgfile = Path(self.tmp.name) / "login-dead" / "config"
        dead = f"http://127.0.0.1:{_free_port()}"
        code, out, err = self._cli_raw("login", "--base-url", dead,
                                       "--api-key", "k",
                                       "--config", str(cfgfile))
        self.assertEqual(code, 1)
        self.assertIn("cannot reach", err)
        self.assertFalse(cfgfile.exists())

    def test_cli_login_bad_scheme_rejected(self):
        code, out, err = self._cli_raw("login", "--base-url", "example.com",
                                       "--api-key", "k")
        self.assertEqual(code, 2)
        self.assertIn("http", err)

    def test_cli_login_status_dead_server(self):
        dead = f"http://127.0.0.1:{_free_port()}"
        cfgfile = Path(self.tmp.name) / "login-dead-status" / "config"
        cfgfile.parent.mkdir(parents=True, exist_ok=True)
        cfgfile.write_text(f"PREVIEW_API_BASE={dead}\nPREVIEW_API_KEY=k\n",
                           encoding="utf-8")
        with mock.patch.dict(os.environ, self._no_env(), clear=True):
            code, out, err = self._cli_raw("login", "status",
                                           "--config", str(cfgfile))
        self.assertEqual(code, 1)
        self.assertIn("cannot", err)


@unittest.skipUnless(SERVER.exists(), f"server sources not found: {SERVER}")
class GiteaEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="preview-gitea-e2e-")
        tmp = Path(cls.tmp.name)
        cls.gitea = ThreadingHTTPServer(("127.0.0.1", 0), _FakeGiteaHandler)
        cls.gitea.profile = {
            "id": 42, "login": "giteauser", "full_name": "Gitea User",
            "avatar_url": "", "email": "gitea@example.com",
        }
        cls.gitea.tokens = {}
        cls.gitea.forms = []
        cls.gitea_thread = threading.Thread(
            target=cls.gitea.serve_forever, daemon=True)
        cls.gitea_thread.start()
        cls.gitea_base = f"http://127.0.0.1:{cls.gitea.server_address[1]}"

        cls.port = _free_port()
        env = {
            **os.environ,
            "PREVIEW_API_KEY": "",
            "PREVIEW_BIND": "127.0.0.1",
            "PREVIEW_PORT": str(cls.port),
            "PREVIEW_SERVE_STATIC": "1",
            "PREVIEW_PUBLIC_HOST": f"127.0.0.1:{cls.port}",
            "PREVIEW_PUBLIC_SCHEME": "http",
            "PREVIEW_LIVE_ROOT": str(tmp / "live"),
            "PREVIEW_STATE_DIR": str(tmp / "state"),
            "PREVIEW_STATIC_DIR": str(tmp / "static"),
            "PREVIEW_GIT_ENABLED": "0",
            "PREVIEW_GITEA_URL": cls.gitea_base,
            "PREVIEW_GITEA_CLIENT_ID": "e2e-client-id",
            "PREVIEW_GITEA_CLIENT_SECRET": "e2e-client-secret",
            "PREVIEW_GITEA_ALLOWED_USERS": "GiteaUser",
        }
        cls.proc = subprocess.Popen(
            [sys.executable, str(SERVER)], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        cls.base = f"http://127.0.0.1:{cls.port}"
        deadline = time.monotonic() + 15
        while True:
            if cls.proc.poll() is not None:
                out = cls.proc.stdout.read() if cls.proc.stdout else ""
                raise RuntimeError(f"server died during startup:\n{out}")
            try:
                status, _ = _fetch(f"{cls.base}/_api/health")
                if status == 200:
                    break
            except urllib.error.URLError:
                pass
            if time.monotonic() > deadline:
                cls.tearDownClass()
                raise RuntimeError("server did not come up within 15s")
            time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "proc") and cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        if hasattr(cls, "gitea"):
            cls.gitea.shutdown()
            cls.gitea.server_close()
            cls.gitea_thread.join(timeout=2)
        cls.tmp.cleanup()

    def _start_oauth(self, cli_callback: str | None = None,
                     cli_state: str = "cli-state"):
        if cli_callback is None:
            path = "/_api/auth/gitea/login"
        else:
            path = "/_api/auth/cli/login?" + urllib.parse.urlencode({
                "redirect_uri": cli_callback, "state": cli_state,
            })
        status, headers, _ = _raw(self.base, path)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Cache-Control"], "no-store")
        location = headers["Location"]
        parsed = urllib.parse.urlsplit(location)
        self.assertEqual(location.split("?", 1)[0],
                         self.gitea_base + "/login/oauth/authorize")
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertTrue(query["code_challenge"][0])
        return query["state"][0]

    def _web_login(self):
        provider_state = self._start_oauth()
        path = "/_api/auth/gitea/callback?" + urllib.parse.urlencode({
            "code": "oauth-code", "state": provider_state,
        })
        status, headers, _ = _raw(self.base, path)
        self.assertEqual(status, 303)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Location"], "/")
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Lax", cookie)
        self.assertIn("Path=/_api", cookie)
        return cookie.split(";", 1)[0], headers

    def test_web_gitea_session_logout_and_no_store(self):
        status, headers, data = _json_request(self.base, "/_api/auth/session")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertFalse(data["authenticated"])
        self.assertTrue(data["gitea_enabled"])

        cookie, response_headers = self._web_login()
        session_secret = response_headers["Set-Cookie"].split("=", 1)[1].split(";", 1)[0]
        status, _, data = _json_request(
            self.base, "/_api/auth/session", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertTrue(data["authenticated"])
        self.assertEqual(data["user"]["login"], "giteauser")
        self.assertEqual(data["user"]["auth_type"], "session")
        status, _, _ = _json_request(
            self.base, "/_api/list", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertTrue(self.gitea.forms[-1]["code_verifier"][0])
        db_bytes = (Path(self.tmp.name) / "state" / "manifest.db").read_bytes()
        self.assertNotIn(session_secret.encode(), db_bytes)
        self.assertNotIn(b"gitea-access", db_bytes)

        status, _, _ = _json_request(
            self.base, "/_api/expiry/not-a-hash?action=expire", "POST",
            headers={"Cookie": cookie})
        self.assertEqual(status, 403)
        headers = {
            "Cookie": cookie, "Origin": self.base,
            "X-Requested-With": "XMLHttpRequest",
        }
        status, response_headers, data = _json_request(
            self.base, "/_api/auth/logout", "POST", headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", response_headers["Set-Cookie"])
        status, _, data = _json_request(
            self.base, "/_api/auth/session", headers={"Cookie": cookie})
        self.assertFalse(data["authenticated"])

    def test_allowlist_and_session_invalidation(self):
        original = dict(self.gitea.profile)
        try:
            self.gitea.profile.update({"id": 43, "login": "intruder"})
            provider_state = self._start_oauth()
            path = "/_api/auth/gitea/callback?" + urllib.parse.urlencode({
                "code": "denied-code", "state": provider_state,
            })
            status, _, body = _raw(self.base, path)
            self.assertEqual(status, 400)
            self.assertIn(b"not allowed", body)
        finally:
            self.gitea.profile = original

        cookie, _ = self._web_login()
        conn = sqlite3.connect(Path(self.tmp.name) / "state" / "manifest.db")
        conn.execute("UPDATE auth_sessions SET login='intruder'")
        conn.commit()
        conn.close()
        _, _, data = _json_request(
            self.base, "/_api/auth/session", headers={"Cookie": cookie})
        self.assertFalse(data["authenticated"])

        cookie, _ = self._web_login()
        conn = sqlite3.connect(Path(self.tmp.name) / "state" / "manifest.db")
        conn.execute("UPDATE auth_sessions SET expires_at=0")
        conn.commit()
        conn.close()
        _, _, data = _json_request(
            self.base, "/_api/auth/session", headers={"Cookie": cookie})
        self.assertFalse(data["authenticated"])

    def test_cli_browser_login_token_revoke_and_code_replay(self):
        exchanged_codes = []

        def authorize(url):
            parsed = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qs(parsed.query)
            provider_state = self._start_oauth(
                query["redirect_uri"][0], query["state"][0])
            callback = "/_api/auth/gitea/callback?" + urllib.parse.urlencode({
                "code": "cli-oauth-code", "state": provider_state,
            })
            status, headers, _ = _raw(self.base, callback)
            self.assertEqual(status, 303)
            location = headers["Location"]
            exchanged_codes.append(
                urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["code"][0])
            with urllib.request.urlopen(location, timeout=10) as response:
                self.assertIn(b"Login complete", response.read())
            return True

        cfgfile = Path(self.tmp.name) / "cli" / "config"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client_auth.webbrowser, "open", side_effect=authorize), \
             redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([
                "login", "--base-url", self.base, "--key-name", "e2e-browser",
                "--config", str(cfgfile),
            ])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("giteauser", out.getvalue())
        saved = client_config.load_config(cfgfile)
        token = saved["PREVIEW_API_KEY"]
        self.assertTrue(token.startswith("pv_"))
        client = PreviewClient(self.base, api_key=token)
        self.assertEqual(client.list_previews(), [])
        db_bytes = (Path(self.tmp.name) / "state" / "manifest.db").read_bytes()
        self.assertNotIn(token.encode(), db_bytes)
        self.assertNotIn(b"gitea-access", db_bytes)

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["login", "status", "--config", str(cfgfile)])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("giteauser", out.getvalue())
        status, headers, data = _json_request(
            self.base, "/_api/auth/exchange", "POST",
            payload={"code": exchanged_codes[0], "name": "replay"})
        self.assertEqual(status, 401)
        self.assertEqual(headers["Cache-Control"], "no-store")

        cookie, _ = self._web_login()
        status, _, data = _json_request(
            self.base, "/_api/auth/tokens", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        row = next(t for t in data["tokens"] if t["name"] == "e2e-browser")
        status, _, data = _json_request(
            self.base, f"/_api/auth/tokens/{row['id']}/revoke", "POST",
            headers={"Cookie": cookie, "Origin": self.base,
                     "X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(status, 200)
        with self.assertRaises(PreviewError) as cm:
            client.list_previews()
        self.assertEqual(cm.exception.status, 401)

    def test_cli_callback_and_oauth_state_validation(self):
        status, headers, _ = _json_request(
            self.base, "/_api/auth/cli/login?" + urllib.parse.urlencode({
                "redirect_uri": "https://example.com/callback", "state": "cli-state",
            }))
        self.assertEqual(status, 400)
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, _, body = _raw(
            self.base, "/_api/auth/gitea/callback?code=x&state=wrong")
        self.assertEqual(status, 400)
        self.assertIn(b"Invalid or expired state", body)


if __name__ == "__main__":
    unittest.main()
