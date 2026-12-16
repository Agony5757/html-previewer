"""Unit tests for the stdlib server OAuth helpers (repo checkout only)."""
import contextlib
import io
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "server"
if SERVER_DIR.exists():
    sys.path.insert(0, str(SERVER_DIR))
    import preview_auth as auth
    import preview_common as common
    from preview_api import Handler


@unittest.skipUnless(SERVER_DIR.exists(), "server sources not found")
class ServerAuthTests(unittest.TestCase):
    def test_pkce_rfc_vector(self):
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        self.assertEqual(auth.pkce_challenge(verifier),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_loopback_callback_validation(self):
        for url in ("http://127.0.0.1:12345/callback",
                    "http://localhost:12345/callback"):
            self.assertEqual(auth.validate_cli_callback(url, "state")["state"], "state")
        for url in ("https://127.0.0.1:12345/callback",
                    "http://127.0.0.1/callback",
                    "http://example.com:12345/callback",
                    "http://127.0.0.1:12345/other",
                    "http://127.0.0.1:12345/callback?x=1"):
            with self.assertRaises(auth.AuthError):
                auth.validate_cli_callback(url, "state")
        with self.assertRaises(auth.AuthError):
            auth.validate_cli_callback("http://127.0.0.1:12345/callback", "")

    def test_oauth_store_is_one_time_and_expires(self):
        store = auth._ExpiringStore()
        store.put("key", {"value": 1}, ttl=60)
        self.assertEqual(store.pop("key"), {"value": 1})
        self.assertIsNone(store.pop("key"))
        store.put("expired", {"value": 2}, ttl=-1)
        self.assertIsNone(store.pop("expired"))

    def test_allowlist_is_case_insensitive(self):
        with mock.patch.object(common, "GITEA_ALLOWED_USERS", frozenset({"alice"})):
            self.assertTrue(auth.is_allowed({"login": "Alice"}))
            self.assertFalse(auth.is_allowed({"login": "bob"}))

    def test_partial_oauth_configuration_fails_closed(self):
        with mock.patch.object(common, "GITEA_OAUTH_REQUESTED", True), \
             mock.patch.object(common, "GITEA_ENABLED", False):
            with self.assertRaises(ValueError):
                common.validate_auth_config()

    def test_auth_logs_redact_query(self):
        handler = object.__new__(Handler)
        handler.path = "/_api/auth/gitea/callback?code=secret-code&state=secret-state"
        handler.command = "GET"
        handler.request_version = "HTTP/1.1"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            handler.log_message("%s %s", handler.path, "303")
        self.assertNotIn("secret-code", out.getvalue())
        self.assertNotIn("secret-state", out.getvalue())
        self.assertIn("/_api/auth/gitea/callback", out.getvalue())


@unittest.skipUnless(SERVER_DIR.exists(), "server sources not found")
class ServerMigrationTests(unittest.TestCase):
    def test_summary_columns_migrate_existing_manifest_idempotently(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        conn.execute(
            """CREATE TABLE previews (
                hash TEXT PRIMARY KEY,
                topic TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                updated_at INTEGER,
                expires_at INTEGER NOT NULL,
                days INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                file_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'live',
                archived INTEGER NOT NULL DEFAULT 0,
                archive_name TEXT,
                client_ip TEXT,
                reclaimed_at INTEGER
            )"""
        )
        conn.execute(
            """INSERT INTO previews
               (hash, topic, created_at, updated_at, expires_at, days)
               VALUES ('legacy', 'old-topic', 10, 11, 20, 1)"""
        )
        common._migrate(conn)
        common._migrate(conn)
        columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(previews)")
        }
        self.assertTrue({"title", "description", "thumbnail_url"} <= columns)
        row = conn.execute(
            "SELECT topic, title, description, thumbnail_url FROM previews"
        ).fetchone()
        self.assertEqual(
            (row["topic"], row["title"], row["description"], row["thumbnail_url"]),
            ("old-topic", "", "", ""),
        )


if __name__ == "__main__":
    unittest.main()
