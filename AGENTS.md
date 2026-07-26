# AGENTS.md — legado-web (Docker port of legado)

Repository-specific memory for the OpenHands agent.

## What this project is
A Python re-implementation of the legado Android book reader's WebService layer
(NanoHTTPD :1122) + WebSocketServer (:1123), with a native vanilla-JS web UI.
API-compatible with legado: every response is `{isSuccess, errorMsg, data}`.

- `backend/server.py` — HTTP :1122 + WebSocket :1123 entrypoint. Ports via
  env `LEGADO_WEB_PORT` (WS = port+1). DB path via `LEGADO_DB` (default `/data/legado.db`).
- `backend/api.py` — Controllers (Book/BookSource/RssSource/ReplaceRule) + `ReturnData`.
- `backend/database.py` — SQLite DAO, schema aligned with legado entities.
- `frontend/` — SPA, no build step. `js/api.js` paths must match `server.py` route table.

## Build / run
```bash
docker compose up -d --build   # open http://localhost:1122
uv run python3 backend/server.py   # local, no docker (uses .venv from uv.lock)
```

## Python dependency management — uv (NOT pip)
- The project is **uv-managed**. `pyproject.toml` is the manifest,
  `uv.lock` is the source of truth for reproducible installs, and
  `backend/requirements.txt` has been removed. Do NOT re-add it.
- `[tool.uv] package = false` — this is an application, not a publishable
  library. uv will not try to build the project itself.
- **Add a dependency**: `uv add <pkg>` (updates both `pyproject.toml` and
  `uv.lock`). **Sync locally**: `uv sync --no-dev` (or `uv sync` to also
  pull ruff). **Run anything**: `uv run python3 ...`.
- **Dockerfile**: copies `pyproject.toml` + `uv.lock` first (layer cache),
  then `uv sync --frozen --no-dev --no-install-project` into `/app/.venv`,
  and puts `/app/.venv/bin` on `PATH`. The uv binary itself is copied from
  `ghcr.io/astral-sh/uv:0.11.6` (pinned tag) — no apt-get, no pip.
- `uv.lock` MUST be committed to git. `.venv/` is in `.gitignore`.
- Dev-only deps (e.g. `ruff`) go under `[dependency-groups] dev` in
  `pyproject.toml` and are excluded from the Docker image via `--no-dev`.

## Deploy target: de.medwarp.cn (root via SSH key)
- **SSH**: `ssh -i ~/.ssh/de_medwarp_key root@de.medwarp.cn` (key perms MUST be 600).
  `openssh-client` + `rsync` are NOT in the sandbox by default — `apt-get install openssh-client rsync`.
  Remote has NO rsync either; deploy with `tar | ssh ... 'tar x'`.
- **Deploy path**: `/opt/legado-web` (do NOT touch `/opt/legado` — that's a separate
  gradle/APK-based attempt using ports 4080-4082).
- **Docker** is preinstalled on the host (29.5.x + Compose v5).
- **Build DNS gotcha**: the default docker build network CANNOT resolve pypi.org on this host
  (daemon.json sets dns 1.1.1.1 but the build net can't reach it). MUST build with
  `network: host` in compose's `build:` block, else `uv sync` fails with
  "Temporary failure in name resolution" (same failure mode as the old `pip install`).
  This is already in the committed docker-compose.yml.
- Ports 1122/1123 are free and publicly reachable: `http://de.medwarp.cn:1122` (HTTP 200),
  `ws://de.medwarp.cn:1123` (101 Switching Protocols). Host firewall (iptables INPUT) is ACCEPT.
- The sandbox itself CANNOT make outbound connections to de.medwarp.cn (all ports time out,
  incl. known-working 4396/8050). Verify reachability from the server itself:
  `ssh root@de.medwarp.cn 'curl -s -o /dev/null -w "%{http_code}" http://de.medwarp.cn:1122/'`.

## GitHub
- Repo: `warpdotsys/legado-web` (org already has `legado` = original source — don't reuse the name).
  Created via `POST /orgs/warpdotsys/repos`. Push with token in URL, then reset remote to clean URL.

## CI/CD — GitHub Actions → GHCR
- Workflow: `.github/workflows/docker-publish.yml`. Builds the Dockerfile and
  pushes to `ghcr.io/warpdotsys/legado-web`.
- Triggers: push to `main`/`master`, tags `v*`, PRs (PRs build but don't push —
  Dockerfile validation only), and `workflow_dispatch` for manual runs.
- Auth: the default `GITHUB_TOKEN` with `packages: write` — no PAT needed.
- Multi-arch: `linux/amd64` + `linux/arm64` via QEMU. Drop `linux/arm64` from
  `platforms:` if builds are too slow and you only target x86_64.
- Tagging (via `docker/metadata-action@v5`):
  `latest` (default branch only), `<branch>`, `pr-<n>`, `<version>`/`<major>.<minor>`/`<major>`
  (from `v*` tags), `sha-<short>` (every build).
- Build cache: `type=gha` (GitHub Actions cache) for both `cache-from` and
  `cache-to: type=gha,mode=max`. First build is slow; subsequent builds reuse
  the cached layers.
- Provenance + SBOM attached to the image on GHCR (SLSA supply-chain metadata).
- **The de.medwarp.cn DNS gotcha does NOT apply here** — GitHub runners have
  working DNS, so the buildx default network resolves pypi.org fine. The
  `network: host` in `docker-compose.yml` is only for the deploy host.
- First run creates the package under the `warpdotsys` org; visibility
  inherits from the repo (public repo → public package). Change in
  `https://github.com/orgs/warpdotsys/packages/container/legado-web/settings`.

## legado API path conventions (gotcha — don't second-guess)
These are the ACTUAL legado paths (matching HttpServer.kt), not intuitive ones:
- `/saveBook` (capital B), `/deleteBook` — NOT /savebook, /deletebook
- `/getReadConfig`, `/saveReadConfig` — NOT /getWebReadConfig
- `/cover?url=`, `/image?url=` — NOT /getCover, /getImg
- `/deleteBookSources`, `/deleteRssSources` (PLURAL, batch) vs `/saveBookSource` (singular)
- `/deleteReplaceRule` (singular)
- Empty bookshelf/RSS legitimately returns `isSuccess:false` with errorMsg — that's real legado behavior, not a bug.

## Verified working (as of deploy)
Container `legado-web` healthy, restart unless-stopped, data in `legado-web_legado-data` volume.
Fresh DB auto-seeds one demo book source "笔趣阁(示例源)".

## Reverse proxy: read.medwarp.cn (Cloudflare → Pangolin/newt → de:1122)
- The public domain `https://read.medwarp.cn` fronts de.medwarp.cn:1122 via an
  EXTERNAL reverse proxy (Cloudflare, per `Alt-Svc: h3` response header) +
  Pangolin/newt tunnel. NOT the 1Panel nginx-proxy-manager on the box (that only
  has photos.warpdotsys.com). Don't try to edit NPM for read.medwarp.cn.
- newt (Pangolin edge agent, `systemctl restart newt`) tunnels tcp proxies:
  10086, 1122, 2283, 4396, 5244, 8006, 81 — **1122 only, NOT 1123**.
- If read.medwarp.cn returns 502/timeout: `sudo systemctl restart newt` on de
  (re-establishes the Pangolin websocket tunnel), wait ~10s, retry.
- **WebSocket MUST run on port 1122 (same as HTTP)**, not 1123, because the
  reverse proxy only forwards 1122. The frontend (api.js) already opens
  `wss://<same-origin>/searchBook` (same port). server.py detects
  `Upgrade: websocket` in do_GET and does the RFC6455 upgrade in-place on 1122,
  then hands to handle_ws_connection. Legacy :1123 listener kept as fallback.
  Without this, wss handshake returns 200 (not 101) and search/debug break.
- protocol_version=HTTP/1.1 set on the handler (Content-Length always sent, so
  keep-alive is safe) so the 101 reads HTTP/1.1.
- The sandbox CANNOT reach read.medwarp.cn over arbitrary ports either, but
  443 works (curl + browser). Verify from the server:
  `ssh root@de.medwarp.cn 'curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:1122/'`.

## WebDAV sync with the mobile legado app
- Lets the Docker instance share a WebDAV folder with a phone running legado
  as a peer: full backup zip + per-book progress. Mirrors upstream
  `AppWebDav.kt` / `Backup.kt` / `Restore.kt` so produced/consumed zips are
  byte-compatible with the Android app.
- **WebDAV client**: `webdavclient3` (in `pyproject.toml` under `[project] dependencies`;
  imports as `webdav3.client.Client`). Constructed with `disable_check: True`
  because some servers (jianguoyun) reject HEAD. All `check()` calls then
  become no-ops, so `upload_to`/`upload_file` skip the parent-dir probe.
- **Backup zip layout** matches legado exactly: 20 files at the zip root
  (`bookshelf.json`, `bookmark.json`, `bookGroup.json`, `bookSource.json`,
  `rssSources.json`, `rssStar.json`, `replaceRule.json`, `readRecord.json`,
  `searchHistory.json`, `sourceSub.json`, `txtTocRule.json`, `httpTTS.json`,
  `keyboardAssists.json`, `dictRule.json`, `servers.json`, `readConfig.json`,
  `shareReadConfig.json`, `themeConfig.json`, `bookCover.json`, `config.xml`).
  Files the web port doesn't schema-decode are stored verbatim in
  `backup_raw_files` and written back unchanged on the next backup — so a
  phone restore loses nothing even for features the web port doesn't have.
- **`books.syncTime`** (epoch ms): the last time a book's progress was synced
  with WebDAV. Compared against the remote file's `lastModify` to decide
  whether to pull. Added by `_migrate()` in `database.py` via
  `ALTER TABLE books ADD COLUMN syncTime` for existing DBs; new DBs get it
  from `SCHEMA`.
- **Progress file name**: `bookProgress/{name}_{author}.json` where
  `\ / : * ? " < > |` are replaced with `_` (matches legado
  `UrlUtil.replaceReservedChar` + `normalizeFileName`). Sample
  `修仙界第一混乱_.json` (author empty → trailing _) confirms the format.
- **Progress sync algorithm** (in `webdav_sync.download_all_progress`):
  skip when `remote.lastModify <= book.syncTime`; otherwise overwrite local
  only if `remote.durChapterIndex > local.durChapterIndex` OR
  (`==` AND `remote.durChapterPos > local.durChapterPos`). Push happens
  automatically from `BookController.save_book_progress` via the
  `_maybe_upload_progress` hook (no-op when sync disabled; errors swallowed).
- **Endpoints** (web-port extensions, NOT in legado HttpServer.kt):
  `GET /getWebDavConfig`, `GET /getWebDavBackups`,
  `POST /saveWebDavConfig`, `POST /testWebDav`, `POST /webDavBackup`,
  `POST /webDavRestore`, `POST /syncBookProgress`.
  Password is never echoed back — `getWebDavConfig` returns `"***"`; if the
  client sends `"***"` back on save, the stored password is kept.
- **New tables** (in addition to the original 6): `bookmarks`, `book_groups`,
  `read_records`, `search_keywords`, `backup_raw_files`, `webdav_config`.
  `read_records` uses legado's per-device merge on restore (non-local →
  insert; local → max of existing/incoming `readTime`).
- `备份内容/` at the repo root is a sample backup extracted from a real phone
  (reference data, NOT shipped in the Docker image — see `.dockerignore`).
