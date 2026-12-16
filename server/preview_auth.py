"""Gitea OAuth and persistent admin credentials, using only the stdlib.

Gitea access tokens are exchanged for a profile and then discarded. Browser
sessions and CLI tokens are random local credentials; only their hashes are
stored in sqlite. OAuth state and one-time CLI codes live in this single-process
service's memory and expire after five minutes.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import preview_common as C

SESSION_COOKIE = "preview_session"
TOKEN_PREFIX = "pv_"
OAUTH_TTL = 5 * 60
CLI_CODE_TTL = 5 * 60
HTTP_TIMEOUT = 20
_MAX_PENDING = 1024
_KEY_ALPHABET = string.ascii_letters + string.digits


class AuthError(ValueError):
    pass


class AccessDenied(AuthError):
    pass


class _ExpiringStore:
    def __init__(self):
        self._items = {}
        self._lock = threading.Lock()

    def put(self, key: str, value: dict, ttl: int) -> None:
        now = time.time()
        with self._lock:
            for old_key, item in list(self._items.items()):
                if item["expires_at"] <= now:
                    del self._items[old_key]
            if len(self._items) >= _MAX_PENDING:
                oldest = min(self._items, key=lambda k: self._items[k]["expires_at"])
                del self._items[oldest]
            self._items[key] = {"value": value, "expires_at": now + ttl}

    def pop(self, key: str) -> dict | None:
        with self._lock:
            item = self._items.pop(key, None)
        if item is None or item["expires_at"] <= time.time():
            return None
        return item["value"]


_OAUTH_STATES = _ExpiringStore()
_CLI_CODES = _ExpiringStore()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _profile(data: dict) -> dict:
    try:
        gitea_id = str(data["id"])
        login = str(data["login"]).strip()
    except KeyError:
        raise AuthError("Gitea user response is missing id or login") from None
    if not gitea_id or not login:
        raise AuthError("Gitea user response is missing id or login")
    avatar = str(data.get("avatar_url") or "")
    if avatar and not avatar.startswith(("http://", "https://")):
        avatar = f"{C.GITEA_URL}/{avatar.lstrip('/')}"
    return {
        "id": gitea_id,
        "login": login,
        "name": str(data.get("full_name") or data.get("name") or ""),
        "avatar_url": avatar,
    }


def _row_profile(row) -> dict:
    return {
        "id": str(row["gitea_id"]),
        "login": row["login"],
        "name": row["display_name"] if "display_name" in row.keys() else row["name"],
        "avatar_url": row["avatar_url"],
    }


def is_allowed(profile: dict) -> bool:
    return profile["login"].lower() in C.GITEA_ALLOWED_USERS


def require_allowed(profile: dict) -> None:
    if not is_allowed(profile):
        raise AccessDenied(f"Gitea user '{profile['login']}' is not allowed")


def validate_cli_callback(raw: str, state: str) -> dict:
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        raise AuthError("invalid CLI callback URL") from None
    if (not state or parsed.scheme != "http"
            or parsed.hostname not in ("127.0.0.1", "localhost")
            or port is None or parsed.path != "/callback"
            or parsed.query or parsed.fragment
            or parsed.username or parsed.password):
        raise AuthError(
            "CLI callback must be http://127.0.0.1:<port>/callback "
            "or http://localhost:<port>/callback"
        )
    return {"redirect_uri": raw, "state": state}


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def callback_url() -> str:
    return f"{C.public_base()}/_api/auth/gitea/callback"


def begin_authorization(cli: dict | None = None) -> str:
    if not C.GITEA_ENABLED:
        raise AuthError("Gitea OAuth is not configured")
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    _OAUTH_STATES.put(state, {"verifier": verifier, "cli": cli}, OAUTH_TTL)
    params = {
        "client_id": C.GITEA_CLIENT_ID,
        "redirect_uri": callback_url(),
        "response_type": "code",
        "state": state,
        "scope": "read:user",
        "code_challenge": pkce_challenge(verifier),
        "code_challenge_method": "S256",
    }
    return f"{C.GITEA_URL}/login/oauth/authorize?{urllib.parse.urlencode(params)}"


def pop_authorization(state: str) -> dict | None:
    if not state:
        return None
    return _OAUTH_STATES.pop(state)


def _json_body(response) -> dict:
    try:
        data = json.loads(response.read().decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise AuthError("Gitea returned invalid JSON") from None
    if not isinstance(data, dict):
        raise AuthError("Gitea returned an unexpected JSON response")
    return data


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _exchange_code(code: str, verifier: str) -> str:
    form = {
        "client_id": C.GITEA_CLIENT_ID,
        "client_secret": C.GITEA_CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": callback_url(),
        "code_verifier": verifier,
    }
    request = urllib.request.Request(
        f"{C.GITEA_URL}/login/oauth/access_token",
        data=urllib.parse.urlencode(form).encode("utf-8"),
        headers={"Accept": "application/json"},
        method="POST",
    )
    try:
        with _direct_opener().open(request, timeout=HTTP_TIMEOUT) as response:
            data = _json_body(response)
    except urllib.error.HTTPError as exc:
        raise AuthError(f"Gitea token exchange failed (HTTP {exc.code})") from None
    except urllib.error.URLError as exc:
        raise AuthError(f"cannot reach Gitea: {exc.reason}") from None
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise AuthError("Gitea token exchange returned no access token")
    return token


def _fetch_user(access_token: str) -> dict:
    request = urllib.request.Request(
        f"{C.GITEA_URL}/api/v1/user",
        headers={"Authorization": f"token {access_token}", "Accept": "application/json"},
    )
    try:
        with _direct_opener().open(request, timeout=HTTP_TIMEOUT) as response:
            data = _json_body(response)
    except urllib.error.HTTPError as exc:
        raise AuthError(f"Gitea user fetch failed (HTTP {exc.code})") from None
    except urllib.error.URLError as exc:
        raise AuthError(f"cannot reach Gitea: {exc.reason}") from None
    return _profile(data)


def complete_authorization(record: dict, code: str) -> dict:
    if not code:
        raise AuthError("missing OAuth code")
    token = _exchange_code(code, record["verifier"])
    profile = _fetch_user(token)
    require_allowed(profile)
    return profile


def create_session(conn, profile: dict) -> tuple[str, int]:
    require_allowed(profile)
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    expires = now + C.AUTH_SESSION_DAYS * 86400
    conn.execute(
        "INSERT INTO auth_sessions (token_hash, gitea_id, login, name, avatar_url,"
        " created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (hash_token(token), profile["id"], profile["login"], profile["name"],
         profile["avatar_url"], now, expires),
    )
    conn.commit()
    return token, expires


def session_user(conn, token: str) -> dict | None:
    if not token:
        return None
    row = conn.execute(
        "SELECT * FROM auth_sessions WHERE token_hash=?", (hash_token(token),)
    ).fetchone()
    if row is None:
        return None
    if row["expires_at"] <= int(time.time()):
        conn.execute("DELETE FROM auth_sessions WHERE token_hash=?",
                     (row["token_hash"],))
        conn.commit()
        return None
    profile = _row_profile(row)
    if not is_allowed(profile):
        return None
    return {**profile, "auth_type": "session"}


def delete_session(conn, token: str) -> None:
    if token:
        conn.execute("DELETE FROM auth_sessions WHERE token_hash=?", (hash_token(token),))
        conn.commit()


def _new_api_token() -> str:
    return TOKEN_PREFIX + "".join(secrets.choice(_KEY_ALPHABET) for _ in range(48))


def _insert_api_token(conn, profile: dict, name: str, token: str) -> None:
    conn.execute(
        "INSERT INTO auth_tokens (token_hash, name, gitea_id, login, display_name,"
        " avatar_url, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (hash_token(token), name, profile["id"], profile["login"], profile["name"],
         profile["avatar_url"], int(time.time())),
    )
    conn.commit()


def issue_cli_code(profile: dict) -> str:
    require_allowed(profile)
    code = secrets.token_urlsafe(32)
    _CLI_CODES.put(hash_token(code), profile, CLI_CODE_TTL)
    return code


def exchange_cli_code(conn, code: str, name: str) -> tuple[str, dict] | None:
    profile = _CLI_CODES.pop(hash_token(code)) if code else None
    if profile is None:
        return None
    require_allowed(profile)
    token = _new_api_token()
    clean_name = (name or "preview-publish CLI").strip()[:100] or "preview-publish CLI"
    _insert_api_token(conn, profile, clean_name, token)
    return token, profile


def token_user(conn, token: str) -> dict | None:
    if not token.startswith(TOKEN_PREFIX):
        return None
    row = conn.execute(
        "SELECT * FROM auth_tokens WHERE token_hash=? AND revoked_at IS NULL",
        (hash_token(token),),
    ).fetchone()
    if row is None:
        return None
    profile = _row_profile(row)
    if not is_allowed(profile):
        return None
    conn.execute("UPDATE auth_tokens SET last_used_at=? WHERE id=?",
                 (int(time.time()), row["id"]))
    conn.commit()
    return {**profile, "auth_type": "token"}


def list_api_tokens(conn, profile: dict) -> list[dict]:
    rows = conn.execute(
        "SELECT id, name, created_at, last_used_at FROM auth_tokens "
        "WHERE gitea_id=? AND revoked_at IS NULL ORDER BY created_at DESC",
        (profile["id"],),
    ).fetchall()
    return [dict(row) for row in rows]


def revoke_api_token(conn, profile: dict, token_id: int) -> bool:
    cur = conn.execute(
        "UPDATE auth_tokens SET revoked_at=? WHERE id=? AND gitea_id=? "
        "AND revoked_at IS NULL",
        (int(time.time()), token_id, profile["id"]),
    )
    conn.commit()
    return cur.rowcount > 0


def cleanup(conn, now: int | None = None) -> int:
    cur = conn.execute("DELETE FROM auth_sessions WHERE expires_at<=?",
                       (int(now if now is not None else time.time()),))
    conn.commit()
    return cur.rowcount
