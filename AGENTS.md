# AGENTS.md — html-previewer

Ephemeral HTML preview hosting: publish a folder / `.zip` / single `.html`
behind an unguessable capability URL (`/{hash}/{topic}/index.html`), with
automatic expiry + disk reclaim, an auto-generated directory index for folders
without an `index.html`, an admin homepage at `/`, and optional append-only
Git archiving of every publish. **Stdlib-only Python — no third-party runtime
dependencies** (server *and* client).

Three cooperating parts, one repo:

- `server/` — the service: HTTP API (`/_api/…`), Gitea OAuth admin auth,
  static preview serving, sqlite manifest/credentials, expiry reaper, git archiver.
- `client/` — two equivalent clients: the classic `preview-publish.sh` (bash +
  curl) and a cross-platform Python package (`html_previewer`, published to
  PyPI as `html-previewer`, provides the `preview-publish` command).
- `deploy/` — three install modes (user / system / docker) sharing the same
  server code: install scripts, systemd units, nginx vhost, env template,
  Dockerfile, and the static pages (`admin.html`, `__notfound.html`).

## Hard constraints (read before changing code)

- **Stdlib only.** The server must run on a bare `python3` with no
  `pip install`. Do not add third-party imports to `server/*.py`. (The Docker
  image adds only the `git` binary, used solely for optional archiving.) The
  client package is also dependency-free (`dependencies = []` in
  `client/pyproject.toml`); `pytest` is a test-only extra.
- **All configuration is environment variables**, centralized in
  `server/preview_common.py` (every knob is an `os.environ.get(...)`). Add new
  config there, not scattered across modules. The deployed `preview.env` is
  the source of truth; document new vars in `deploy/preview.env.example`.
- **Never commit secrets.** `preview.env`, `*.key`, `api_key` are git-ignored.
  `PREVIEW_API_KEY`, Gitea OAuth secrets, sessions and `pv_…` CLI tokens must
  never appear in URLs or logs. sqlite stores only session/token hashes.
- **Server modules are deployed flat** (no package): they
  `import preview_common as C` / `import preview_archive` by bare name, so
  they must run from the same directory (install scripts copy all five `.py`
  files side by side into one dir).
- **Placeholders only in code/docs**: keep `preview.example.com`,
  `<owner>/<repo>`, `__REPLACE_WITH_RANDOM__`-style values — no real domains,
  IPs, or owners baked in.

## Build / run / test commands

There is no build step for the server and no configured linter. The client
has a test suite (stdlib `unittest`; pytest optional) run by CI.

- Syntax-check the server after edits:
  ```bash
  python3 -m py_compile server/*.py
  ```
- Run the server locally, self-contained (serves API **and** previews itself):
  ```bash
  PREVIEW_API_KEY=dev PREVIEW_PORT=18811 PREVIEW_SERVE_STATIC=1 \
    PREVIEW_LIVE_ROOT=/tmp/pv/live PREVIEW_STATE_DIR=/tmp/pv/state \
    PREVIEW_STATIC_DIR=/tmp/pv/static PREVIEW_PUBLIC_HOST=localhost:18811 \
    PREVIEW_PUBLIC_SCHEME=http python3 server/preview_api.py
  ```
- Manual smoke test for server changes (supplements the automated tests):
  ```bash
  curl -s localhost:18811/_api/health
  echo '<h1>hi</h1>' | curl -s -H 'X-API-Key: dev' -H 'X-Topic: smoke' --data-binary @- localhost:18811/_api/publish
  curl -s -H 'X-API-Key: dev' localhost:18811/_api/list
  PREVIEW_LIVE_ROOT=/tmp/pv/live PREVIEW_STATE_DIR=/tmp/pv/state python3 server/reaper.py
  ```
- Run the client test suite (unit + end-to-end against the real server booted
  from the repo checkout):
  ```bash
  cd client
  python -m pip install -e .[test]   # or: python3 -m unittest discover -s tests
  python -m pytest tests -v          # tests add src/ to sys.path themselves
  ```
- Build the client package (what CI does): `python -m pip install build twine
  && python -m build client && twine check client/dist/*`.
- Install / deploy (three modes, one codebase):
  `bash deploy/install.sh {user|system|docker}`.

## Repository layout

```
server/
  preview_api.py      HTTP API + optional static serving (ThreadingHTTPServer)
  preview_common.py   all env config, paths, sqlite manifest + auth tables
  preview_auth.py     stdlib Gitea OAuth/PKCE, sessions, revocable CLI tokens
  preview_archive.py  best-effort append-only git archiver (drives `git` binary)
  reaper.py           hourly expiry/session sweeper (systemd timer / on boot)
client/
  preview-publish.sh  classic bash client (zips client-side, curl)
  pyproject.toml      setuptools src-layout package; version = html_previewer.__version__
  src/html_previewer/ client.py (PreviewClient library), cli.py (preview-publish),
                      auth.py (browser/loopback Gitea login),
                      config.py (flag > env > config-file resolution)
  tests/              test_helpers.py, test_server_auth.py (unit),
                      test_e2e.py (real server + fake Gitea)
deploy/
  install.sh          entry point: user | system | docker
  install-user.sh     systemd --user install (no sudo), app serves everything
  install-system.sh   root install: /opt/preview, /etc/preview, nginx vhost
  docker/             Dockerfile + docker-compose.yml + entrypoint.sh
  preview.env.example env template (system install renders it with a random key)
  preview.nginx.conf  nginx vhost template (__SERVER_NAME__ placeholder)
  preview-api.service, preview-reaper.service, preview-reaper.timer
  admin.html          admin dashboard served at / (bilingual 中/EN)
  __notfound.html     custom 404 for wrong/expired links
  obtain-cert.sh      certbot --nginx for the system install
.github/workflows/
  ci.yml              client tests on ubuntu+windows × py3.9–3.13; package build
  pypi.yml            on GitHub release: build + publish to PyPI (Trusted Publishing)
```

## Architecture

### Server modules

- `preview_api.py` — `ThreadingHTTPServer` on `127.0.0.1:8787` (configurable
  via `PREVIEW_BIND`/`PREVIEW_PORT`). Management auth accepts the legacy
  `X-API-Key`, revocable `pv_…` tokens, and Gitea OAuth sessions. Routes live
  under `/_api/`; everything else is (optionally) static preview content.
  Management endpoints: `POST /_api/publish`, `GET /_api/check`,
  `GET /_api/list[?all=1]`, `GET /_api/info/{hash}`,
  `POST /_api/expiry/{hash}`, `DELETE /_api/preview/{hash}`. Auth endpoints
  under `/_api/auth/` cover session status, Gitea login/callback, CLI login,
  one-time-code exchange, logout and token listing/revocation. Publish params:
  `topic`, `days`, `ttl`, `type`, `new`, `dry_run`.
- `preview_common.py` — config, paths, sqlite `previews` + auth tables (WAL).
  Schema changes go in `_migrate()` and must be **additive + idempotent**.
- `preview_auth.py` — stdlib Gitea OAuth + PKCE, loopback CLI authorization,
  short-lived in-memory state/codes, persistent hashed sessions and `pv_…`
  tokens. Gitea access tokens are discarded after profile lookup. The
  `PREVIEW_GITEA_*` allowlist is checked on every credential use.
- `preview_archive.py` — best-effort archiving by driving the system `git`
  binary over SSH or HTTPS (token via `GIT_ASKPASS`, never on argv or in
  `.git/config`). Interprocess `flock` shared with the reaper (msvcrt
  fallback on Windows). Commits always land locally; a failed push stays
  pending and the reaper retries (`flush_pending`).
- `reaper.py` — expiry sweeper (systemd timer, hourly, plus on boot in
  Docker): rmtree expired live trees, mark `status='expired'`, retry pending
  pushes, sweep stale staging dirs and delete expired auth sessions.

### Publish flow (`_handle_publish`) — the core invariant

read body → extract into a hidden `LIVE_ROOT/.staging/...` dir *on the same
filesystem* → extract the entry page's title/description/thumbnail metadata →
atomic `os.rename` swap into `LIVE_ROOT/{hash}` (`_swap_into_place`; the old
tree is moved aside first and restored on failure) → write the sqlite row →
spawn a daemon thread to archive. Two consequences a change must not break: a
malformed re-upload can never destroy the previous good version, and readers
never see a half-written tree.

### Two serving modes

`PREVIEW_SERVE_STATIC=1` (user/docker installs — the Python process serves
previews itself at `/{hash}/{topic}/…`) vs `=0` (system install — nginx
serves static files and only proxies `/_api/`). Behavior must stay equivalent
across both; the nginx rules in `deploy/preview.nginx.conf` mirror the app's
static handling (including the 403→404 mapping and dotfile denial).

## Behavioral model (project-specific)

- **Same-name-update vs new-URL** is the central behavioral model.
  Re-publishing a `topic` that is **still live and not past its expiry**
  overwrites it in place (URL stable, expiry resets); an **expired** name
  mints a fresh hash/URL. `?new=1` / `X-New: 1` forces a new URL;
  `?dry_run=1` / `GET /_api/check` predict without writing. Driven by
  `_find_live_match` + `_predict_action`.
- **Lazy expiry:** the reaper is hourly, so a row can be *past* `expires_at`
  while still `status='live'`. "Live" for update-matching means
  `status='live' AND expires_at > now` — never treat `status` alone as
  authoritative for expiry.
- **Expiry units:** `days` (1–30, default 7) or sub-day `ttl` in seconds
  (overrides `days`; capped at `MAX_DAYS * 86400`).
- **Auto index:** if an uploaded folder has no top-level `index.html` (or
  `.htm`), a browsable directory-listing `index.html` is generated for every
  folder lacking one (dotfiles excluded). A user-provided `index.html` is
  never touched. A zip whose content sits in a single wrapper subdir is
  flattened one level (`_flatten_single_wrapper`).
- **Page summaries:** entry HTML is parsed best-effort for `og:title` /
  `<title>`, standard / Open Graph descriptions, and `og:image` / Twitter card
  images. Relative image URLs resolve against the preview URL; only HTTP(S)
  thumbnails are exposed. Missing titles fall back to `topic`, and the three
  additive `previews` columns are refreshed on every same-name update.
- **Archive mirrors the update model:** the archive entry path is
  `previews/<YYYY>/<YYYY-MM-DD>__<hash>__<topic>/` keyed on the preview's
  **original** `created_at` + hash + topic (stable for the life of the hash).
  An in-place same-name update rewrites the same entry (git MODIFIED); a
  fresh hash adds a new entry (git NEW). Old versions remain in history.

### Security invariants — keep them when touching upload/serving code

- The **capability URL is the only public-preview access control**: hashes are
  minted random (`os.urandom` + time_ns, never derived from content) and verified
  unique against every existing row (`_new_hash`). Management APIs require a
  legacy key, Gitea session or `pv_…` token; cookie writes require same-origin
  checks, and auth responses use `Cache-Control: no-store`.
- zip-slip and zip-bomb guards in `_safe_extract` (path escape checks,
  `MAX_UNZIP_BYTES`, `MAX_FILES`); uploads capped by `MAX_UPLOAD_BYTES`.
- Dotfiles/dotdirs are never served (the app skips them, nginx `deny`s them);
  the `.staging` dir lives *inside* `LIVE_ROOT` but is hidden by its dot
  prefix and thus never reachable.
- 403→404 mapping so a wrong/expired/indexless path never reveals whether
  something exists (custom `__notfound.html` page).
- Static serving re-resolves `realpath` and rejects any `..`/dot segment.
- Git tokens go through `GIT_ASKPASS`; SSH uses BatchMode with a dedicated
  known_hosts under `PREVIEW_SSH_DIR`.

## Conventions

- **Client/server parity:** `slugify_topic()` in
  `client/src/html_previewer/client.py` mirrors the one in
  `server/preview_common.py` — change them together.
- **When editing server code, update all deploy surfaces.** The install
  scripts copy a fixed set of files. If you add a server module or asset,
  update every relevant target: `deploy/install-user.sh`,
  `deploy/install-system.sh`, `deploy/docker/Dockerfile` (+ `entrypoint.sh`).
  New endpoints should be reflected in the `README.md` API table, the
  `preview_api.py` module docstring, both clients, and the tests.
- **Docs are bilingual:** `README.md` (English) and `README.zh-CN.md` are
  parallel translations — update both together.
- **Client versioning:** the version lives only in
  `client/src/html_previewer/__init__.py` (`__version__`), single-sourced into
  the package via `[tool.setuptools.dynamic]`; bump it for a release.
- Code style: Python with `from __future__ import annotations`, module-level
  docstrings explaining the "why" (the codebase leans heavily on them —
  preserve and extend that practice), 4-space indent, ~88-col soft wrap.
  Bash scripts use `set -euo pipefail`.

## Testing strategy

- `client/tests/test_helpers.py` — pure unit tests (expiry parsing, topic
  slugification, zip building, config file handling/precedence).
- `client/tests/test_e2e.py` — boots the real `server/preview_api.py` on a
  free port (`PREVIEW_SERVE_STATIC=1`, temp dirs, git archiving off) and
  drives the library + CLI end-to-end: publish folder/zip/single-html,
  same-name update, force-new, dry-run/check, autoindex, list/info/delete,
  expiry extend/expire/renew, auth failures, CLI output. A stdlib fake Gitea
  also exercises OAuth, browser/loopback login, sessions and token revocation.
- `client/tests/test_server_auth.py` — pure OAuth/PKCE, callback, allowlist
  and expiring-store tests (repo checkout only).
- Server behavior is covered by repo-only auth unit tests and the real-server
  e2e suite; retain the smoke-test curl flow for deployment validation.
- CI (`.github/workflows/ci.yml`): `pip install ./client[test]` +
  `pytest client/tests` on ubuntu-latest and windows-latest × Python
  3.9–3.13; a build job runs `python -m build client` + `twine check`.

## Deployment & release

- Three modes, one codebase (`bash deploy/install.sh <mode>`):
  - **user** — `systemd --user` unit, no sudo, everything under
    `~/.local/share/preview` + `~/.config/preview`, app serves static
    (`PREVIEW_SERVE_STATIC=1`) on `http://127.0.0.1:8787`.
  - **system** — root: code → `/opt/preview`, config+key →
    `/etc/preview/preview.env` (0600), live tree → `/var/www/preview/live`,
    state → `/var/lib/preview`, nginx vhost + `preview-api` service + hourly
    `preview-reaper` timer; nginx serves static, proxies `/_api/` only.
    Idempotent re-runs preserve the existing API key/domain. TLS afterwards
    via `deploy/obtain-cert.sh` (certbot --nginx).
  - **docker** — `deploy/docker/`, single container serving everything on
    8787; content/state in the `preview-data` volume; entrypoint generates +
    persists the API key in the volume, runs the reaper on boot.
- The API key is shown once at install time; rotation = edit config + restart
  (see README for per-mode specifics). Never log or URL-embed it.
- PyPI release: tag a GitHub **release** → `.github/workflows/pypi.yml`
  builds and publishes `html-previewer` via Trusted Publishing (environment
  `pypi`). Bump `__version__` first.
