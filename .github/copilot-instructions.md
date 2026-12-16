# Copilot instructions — html-previewer

Ephemeral HTML preview hosting: publish a folder / `.zip` / single `.html` behind an
unguessable capability URL (`/{hash}/{topic}/index.html`), with automatic expiry +
disk reclaim and optional append-only Git archiving. **Stdlib-only Python — no
third-party runtime dependencies.**

## Hard constraints (read before changing code)
- **Stdlib only.** The server must run on a bare `python3` with no `pip install`.
  Do not add third-party imports to `server/*.py`. (The Docker image adds only the
  `git` binary, used solely for optional archiving.)
- **All configuration is environment variables**, centralized in
  `server/preview_common.py` (every knob is an `os.environ.get(...)`). Add new config
  there, not scattered across modules. The deployed `preview.env` is the source of truth;
  document new vars in `deploy/preview.env.example`.
- **Never commit secrets.** `preview.env`, `*.key`, `api_key` are git-ignored.
  API keys, Gitea OAuth secrets, sessions and `pv_…` CLI tokens must never appear
  in URLs or logs; sqlite stores only session/token hashes.

## Build / run / validate
There is no server build step or configured linter. The client has stdlib
`unittest` coverage (pytest optional).
- Syntax-check after edits: `python3 -m py_compile server/*.py`
- Run the complete suite from `client/`: `python3 -m unittest discover -s tests`.
  It boots the real server and a stdlib fake Gitea for OAuth/CLI e2e coverage.
- For a manual local server, set `PREVIEW_API_KEY=dev PREVIEW_SERVE_STATIC=1`
  plus temporary live/state/static paths, then run `server/preview_api.py`.
- Install / deploy (three modes, one codebase): `bash deploy/install.sh {user|system|docker}`.

## Architecture (the parts that span files)
Five cooperating stdlib modules in `server/`, deployed **flat** (no package): they
`import preview_common as C` / `import preview_archive` by bare name, so they must run
from the same directory (install scripts copy all five `.py` files side by side).

- `preview_api.py` — `ThreadingHTTPServer` on `127.0.0.1:8787`. Management auth
  accepts legacy `X-API-Key`, revocable `pv_…` tokens and Gitea OAuth sessions.
  Routes live under `/_api/`; everything else is (optionally) static preview content.
- `preview_common.py` — config, paths, sqlite `previews` + auth tables (WAL).
  Schema changes go in `_migrate()` and must be **additive + idempotent**.
- `preview_auth.py` — stdlib Gitea OAuth/PKCE, loopback CLI login, short-lived
  state/codes, hashed sessions and revocable CLI tokens. The `PREVIEW_GITEA_*`
  allowlist is checked on every credential use; Gitea tokens are never persisted.
- `preview_archive.py` — best-effort archiving by driving the system `git` binary.
- `reaper.py` — expiry sweeper (systemd timer, hourly): rmtree expired live trees, mark
  `status='expired'`, retry pending pushes, sweep stale staging dirs.

**Publish flow (`_handle_publish`)** is the core invariant to preserve: read body →
extract into a hidden `LIVE_ROOT/.staging/...` dir *on the same filesystem* → extract
entry-page title/description/thumbnail metadata → atomic `os.rename` swap into
`LIVE_ROOT/{hash}` (`_swap_into_place`) → write the sqlite row → spawn a daemon thread
to archive. Consequences a change must not break: a malformed re-upload can never
destroy the live version, and readers never see a half-written tree.

**Two serving modes:** `PREVIEW_SERVE_STATIC=1` (user/docker installs — the Python
process serves previews) vs `=0` (system install — nginx serves static files and only
proxies `/_api/`). Behavior must stay equivalent across both; nginx rules in
`deploy/preview.nginx.conf` mirror the app's static handling.

## Project-specific conventions
- **Same-name-update vs new-URL** is the central behavioral model. Re-publishing a
  `topic` that is **still live and not past its expiry** overwrites it in place (URL
  stable, expiry resets); an **expired** name mints a fresh hash/URL. `?new=1` forces a
  new URL; `?dry_run=1` / `GET /_api/check` predict without writing. Driven by
  `_find_live_match` + `_predict_action`.
- **Lazy expiry:** because the reaper is hourly, a row can be *past* `expires_at` while
  still `status='live'`. "Live" for update-matching means `status='live' AND expires_at
  > now` — never treat `status` alone as authoritative for expiry.
- **Capability URL is the only public-preview access control.** Hashes are minted
  random (never derived from content) + a ns timestamp, verified unique (`_new_hash`).
  Management APIs require a legacy key, Gitea session or `pv_…` token; cookie writes
  require same-origin checks and auth responses use `Cache-Control: no-store`.
- **Security invariants** — keep them when touching upload/serving code: zip-slip & zip-
  bomb guards in `_safe_extract`; dotfiles/dotdirs are never served (app skips them,
  nginx `deny`s them); 403→404 mapping so a wrong/expired/indexless path never reveals
  whether something exists.
- **Archive is append-only and a *separate* repo** from the live tree: expiry/delete
  only ever rmtree under `LIVE_ROOT` and never touch the archive repo. The archive entry
  path is keyed on the preview's **original** `created_at + hash + topic` so a same-name
  update rewrites it (git MODIFIED) and a fresh hash adds a new entry (git NEW).
- **Expiry units:** `days` (1–30, default 7) or sub-day `ttl` seconds (overrides days).
- Keep generic placeholders (`preview.example.com`, `<owner>/<repo>`) in code/docs — no
  real domains, IPs, or owners are baked in.

## When editing server code, update all deploy surfaces
The install scripts copy a fixed set of files. If you add a server module or asset,
update every relevant target: `deploy/install-user.sh`, `deploy/install-system.sh`, and
`deploy/docker/Dockerfile` (+ `entrypoint.sh`). New endpoints should be reflected in the
`README.md` API table and the `preview_api.py` module docstring.
