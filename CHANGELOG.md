# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.3.0] - 2026-12-21

### Added
- **Multi-User RBAC System**:
  - SQLite-backed `roles`, `users`, and `instance_members` tables (11 tables total) with PBKDF2-HMAC-SHA256 password hashing (260,000 iterations), anti-lockout protection for the last active owner, and `v2.*` session tokens with `token_version` invalidation.
  - 5 built-in system roles (`owner`, `admin`, `operator`, `moderator`, `viewer`), 13 granular permissions, custom role CRUD, per-map instance scoping (`*` or specific cluster nodes), and per-user permission overrides.
  - Default-deny ASGI `RbacMiddleware` (HTTP + WebSocket `/ws/console` close code `1008`) and cluster instance filtering for non-owner users.
  - Dedicated **Users, Roles & Permissions** web tab (`tabs/users.html`, `users.js`) with dynamic RBAC menu visibility, automatic safe instance switching, UI anti-escalation guards, and self-service password rotation.
- **Dual Hub ↔ Server Workbench & Modular Frontend (Phase A)**:
  - Mineral Slate & Moss redesign (`redesign.css`), dual navigation shell (`header.html`, `banner.html`, `modals.html`), SSR initial JSON hydration, and multi-map Cluster Hub (`hub.js`).
  - Full `ES` / `EN` internationalization system (`i18n.js`, `i18n-core.js`, `i18n-tabs.js`) with header language toggle.
  - Dedicated **Audit Logs** tab (`logs.html`, `logs.js`, `app/routers/activity.py`) with category filters, search, auto-refresh, and JSON export.
  - Modularized JavaScript architecture (`console.js` with RCON `Tab`/`Shift+Tab` autocomplete, `metrics.js`, `players.js`, `tasks.js`, `backups.js`, `webhooks.js`, `mods.js`, `settings.js`, `installer.js`, `files.js`, `users.js`).
- **SQLite WAL Persistence & Encryption at Rest**:
  - Unified SQLite WAL engine (`app/core/database.py`) with automatic idempotent JSON migration + pre-migration backups (`json_migration_backup_<ts>/`), `enc1$` secret encryption at rest, persistent token revocation, and consistent SQLite backup download (`GET /api/system/db/backup`).
- **Per-Instance Context Isolation, Crash-Loop Protection & Log Diagnostics**:
  - `ContextVar` instance isolation (`instance_context.py`, `InstanceContextMiddleware`, `X-Ark-Instance` auto-injection in `fetch`/`XHR`) and unified `instance_registry.py` preserving shared `/clusters` and isolated `AltSaveDir`.
  - Configurable crash-loop protection (`crash_max_retries`, `crash_window_seconds`, `crash_restart_delay_seconds`) with persistent dismissible alerts (`instance_alerts`) and Discord notifications.
  - Automatic `ShooterGame.log` crash diagnostic engine (`diagnostic_manager.py`, `GET /api/diagnostics/latest`) detecting OOM, corrupt/missing mods, port conflicts, and save/map corruption.
- **Chunked Uploads, Background File Jobs & Pre/Post RCON Commands**:
  - 4 MB idempotent chunked file uploads with retries, speed/ETA progress widget, background `unzip`/`compress`/`bulk-compress` jobs, and on-the-fly folder `.zip` downloads while preserving ZipSlip/ZipBomb/symlink guards.
  - Configurable `pre_command`, `pre_command_delay_seconds` (`0–3600s`), and `post_command` RCON hooks for scheduled tasks and automatic backups.
- **New SVG Brand Identity**: Replaced the app logo and favicon across `base.html`, `header.html`, `login.html`, `footer.html`, `manifest.json`, and `sw.js` with `/static/img/logo-ark.svg`.
- **MFA (2FA TOTP), Recovery Codes, Passkeys (WebAuthn) & Active Sessions**: Added `app/core/mfa.py` and `app/routers/account.py` supporting RFC 6238 TOTP with anti-replay (`totp_last_step`), offline SVG QR codes, HMAC-hashed one-time recovery codes, WebAuthn/Passkey registration and login, active session tracking/revocation (`user_sessions`, `user_passkeys`), and a **"Clear closed"** action (`POST /api/auth/sessions/clear-revoked`) with bounded scroll in the account modal.
- **Admin Notifications & Email Delivery**: Added `app/core/admin_notifications.py`, `app/core/mailer.py`, `app/routers/notifications.py`, `web/templates/tabs/notifications.html`, and `web/static/js/notifications.js`.
- **Live System Monitor Tab & Cluster Guide**: Added `web/templates/tabs/monitor.html`, `web/static/js/monitor.js`, and `Documents/cluster-guide.md`.
- **Hub Quick KPIs, Unified Instance Actions & Guided Playit.gg Setup**: Added global CPU/RAM/disk/server KPI cards, live search, SQLite DB backup download, per-card start/stop/restart/edit/delete controls, dual Query/Game public domain fields, live Playit.gg port mismatch check with 1-click sync, and an auto-generated Docker/CasaOS port snippet inside the **Edit Instance** modal.
- **Automated GitHub Releases**: Updated `.github/workflows/docker-publish.yml` to automatically read the latest version from `CHANGELOG.md`, create/push the corresponding `vX.Y.Z` git tag, and publish the GitHub Release on pushes to `main`.

### Changed
- **Service Worker Cache**: Updated `sw.js` (`ark-manager-cache-v2.3.1`) to cache all modular frontend assets and the new SVG logo.
- **Docker Compose Environment Interpolation**: Updated `docker-compose.yml` and `docker-compose.cluster.yml` to interpolate `PANEL_USER`, `PANEL_PASSWORD`, `PUID`, `PGID`, `TZ`, and `SECRET_KEY` from `.env` instead of hardcoded defaults.
- **Refreshed Login UI (`login.html`)**: Adopted the 3-obelisk ARK top accent stripe, left-aligned layout, left-bordered error alert, improved accessibility (`:focus-visible`, `aria-label`, `aria-pressed`), refined Passkey section with divider and loading state, and enhanced 2FA step header with user badge and loading feedback.
- **Quieter Uvicorn Access Logs**: Added `_QuietAccessLogFilter` in `app/main.py` to suppress repetitive `200`/`304` `GET` access logs for polling, healthcheck, and static endpoints while keeping all errors and mutating requests visible.

### Security
- **Fail-Closed Auth & Bounded Rate-Limit Tracker**: Restored fail-closed empty `PANEL_PASSWORD` handling (`is_auth_bypassed()` opt-in via `ALLOW_EMPTY_PASSWORD=true`) and added pruning + size cap (`MAX_IP_TRACKER_ENTRIES = 1000`) to `_ip_security_tracker` in `app/core/security.py`.
- **Trusted Proxy IP & Per-User 2FA Rate Limiting**: Added `get_trusted_client_ip()` (only trusting `X-Forwarded-For` when `TRUST_PROXY_HEADERS=true`) across `app/main.py` and `app/routers/account.py`, plus per-user `mfa_uid:<id>` rate limiting on `POST /api/auth/login/2fa`.
- **HTTPS Cookie Flag & Security Headers**: Added `secure=is_https_request(request)` on session cookies in `app/main.py` and `app/routers/account.py`, and restored `Permissions-Policy`, `Content-Security-Policy`, and HTTPS-only `Strict-Transport-Security` headers in `SecurityHeadersMiddleware`.
- **Passkey User Enumeration Prevention**: Switched `POST /api/auth/passkeys/login/options` to discoverable credentials (`allow_credentials=None`) so it no longer exposes registered `credential_id` values per username.

### Fixed
- **`.env` Loading in Local Execution**: Added stdlib `.env` file loading in `app/config.py` (without overriding existing OS/Docker environment variables) so local runs honor `.env` credentials and `SECRET_KEY`.
- **Password Minimum Length Alignment**: Aligned frontend password validation (`minlength="8"`) in `users.html` and `users.js` with the backend RBAC minimum (`8` characters).
- **Global Monitor Empty-State Bug & Error Separation**: Renamed shadowed `tr` variable in `renderServersTable()` (`monitor.js`) that caused `TypeError: tr is not a function` when no servers existed, and separated `fetch()` network errors from JSON/render errors with `console.error` diagnostics.
- **RBAC Auth-Bypass Consistency**: Aligned `rbac_manager.resolve_request_actor()` with `is_auth_bypassed()` so empty-password fallback strictly requires `ALLOW_EMPTY_PASSWORD=true`.
- **Emergency Owner Env Sync**: Synchronizing `PANEL_USER` / `PANEL_PASSWORD` changes from Docker environment variables now safely updates the owner account via `rbac_last_env_owner_sig` in `kv_meta` without overwriting panel-managed rotations on normal restarts.
- **Live Telemetry Quotas, Power Button Locks & Dismissible Anti-OOM Alert**: Server resource cards now respect `CPU_LIMIT`, `MEM_LIMIT`, and `DISK_QUOTA_GB`, poll live in both Hub and Server views (stopping cleanly on `401`), lock console Start/Stop/Restart buttons by server state, exclude reclaimable cgroup `inactive_file` cache (matching `docker stats`) to prevent false-positive OOM alerts, and render a styled, dismissible anti-OOM banner.
- **Steam Readiness & Main Instance RCON Sync**: `is_server_ready()` now strictly requires a valid Steam `A2S_INFO` (`0x49`) response while treating RCON connection as best-effort, and `main` instance startup uses runtime instance credentials/settings consistently.
- **Mobile Responsiveness & Navigation**: Audited and fixed mobile grid layouts across tabs/modals, moved **Users** under Hub navigation, removed redundant Cluster tab inside Server view, and fixed the Hub return button.

## [2.2.0] - 2026-12-05

### Added
- **Proactive Anti-OOM Memory Leak Watchdog**: Added sustained RAM pressure detection (`TaskScheduler._check_memory_pressure()`) with configurable toggle (`auto_ram_restart_enabled`, default enabled) and critical threshold (`auto_ram_threshold_pct`, default `90%`, clamped `70-98%`) in `app/core/task_scheduler.py`, `app/routers/tasks.py`, and `web/templates/tabs/tasks.html`. After 3 consecutive high-memory ticks (~45s), it executes an emergency `SaveWorld`, dispatches a Discord `MEMORY_GUARD` alert (`app/core/webhook_manager.py`), and performs either an immediate preventive restart (0 players online) or a 2-minute safe restart countdown.
- **Metrics RAM Pressure Alert Banner & Low-Memory Guidance**: Added an opaque `#ram-alert-banner` in `web/templates/tabs/metrics.html` (`warning` >=80% / `critical` >=90%) with quick navigation and `SaveWorld` actions, dynamic `#val-ram-pct` severity styling in `web/static/js/app.js`, and a `-lowmemory` tip under Additional Arguments in `web/templates/tabs/settings.html`.
- **Health Endpoint Version Metadata**: Added `"version": settings.app_version` to `GET /health` in `app/main.py` for external health checks and monitoring.
- **Unsaved Webhook Testing & Multi-Instance Player Actions**: Allowed testing unsaved Discord webhook URLs and languages via `POST /api/webhooks/test` (`app/routers/webhooks.py`, `app/core/webhook_manager.py`) and added `?instance=` support across `app/core/player_manager.py`, `app/routers/players.py`, and `GET /api/metrics`.

### Changed
- **Accurate Cgroup Working-Set RAM & Container Headroom**: Updated `get_cgroup_memory_usage()` (`app/core/metrics_manager.py`) to subtract reclaimable page cache (`inactive_file` in cgroup v2 / `total_inactive_file` in cgroup v1) matching `docker stats`, isolated `ShooterGameServer` PID RSS measurement when active, and raised the default `docker-compose.yml` `mem_limit` from `8g` to `12g` to prevent OOM kills on vanilla maps.
- **Strict Panel In-Memory Cache Bounds**: Capped `_WORKSHOP_CACHE` (`app/routers/mods.py`), `_DIR_SIZE_CACHE` (`app/core/fs_utils.py`), and `ActivityManager._logs` (`app/core/activity_manager.py`) for long-running stability.
- **Server Lifecycle State Machine & Action Lockout**: Separated `boot_started_at` from `started_at` (set only after `is_server_ready()`), preserved `STARTING` while `arkmanager` daemonizes `ShooterGameServer`, added live external process attachment on panel startup, synchronized `applyServerStatusUI()` across `header.html`, `banner.html`, `console.html`, `players.html`, and `tasks.html` (`.rcon-live-btn` + `#btn-server-start` / `#btn-server-stop` / `#btn-server-restart`), and stripped ANSI escape codes from console logs.

### Fixed
- **Critical Audit Fixes**: Fixed `const rows` `TypeError` crash in `renderActivityLogs()` (`app.js`) when >100 activity records exist; removed hidden `#cfg-mods` overwrite from `saveSettings()` (`settings.html` + `app.js`); fixed unreachable `schedule_warn_mins` shutdown warning in `TaskScheduler._check_power_schedule()`; and ensured `BackupManager.restore_backup()` stops servers in both `RUNNING` and `STARTING` states before extraction.
- **Settings, Auth & UI Synchronization**: Synced `save_settings()` (`app/core/ark_settings_manager.py`) with live RCON passwords, `main` cluster metadata, and legacy multiplier env var cleanup in `process_manager.start_server()`; added global `401` session expiration redirects in `app.js` and `files.js`; hid `#tab-installer` when ARK is already installed; added HTTP LAN clipboard fallback for Steam connect/ID copy; fixed `loadTasksStatus()` checks for Dino Wipe and Auto-Restart; guarded `/api/server/restart_safe` when offline; removed remaining console emojis from `app/core/player_manager.py`; and moved `toggleWizardMod()` out of inline template scripts.

## [2.1.0] - 2026-11-12

### Added
- **Sidebar Navigation & Contextual Topbar**: Replaced the crowded horizontal navigation bar with a grouped sidebar (`sidebar.html`: *Operación*, *Infraestructura*, *Sistema*) paired with a contextual `.topbar` (`header.html`) displaying the active section title (`#topbar-section-title`), live server status pill, active cluster selector, logout button, and mobile drawer toggle with backdrop/`Escape` dismissal (`toggleMobileSidebar`, `closeMobileSidebar`).
- **Unified SVG Icon System**: Created a reusable SVG macro library (`web/templates/components/icons.html`) replacing all Unicode/UI emojis across navigation items, section headers, cards, alerts, toast notifications (`app.js`), and the File Explorer (`files.js`).
- **Shared Popular Mods Catalog**: Extracted the Steam Workshop popular mods list into a shared Jinja macro (`web/templates/components/popular_mods.html` `popular_mods_list`) reused by both the Mods and Server Installer tabs.
- **Modular FastAPI Routers**: Split route handlers out of monolithic `app/main.py` into 8 domain routers under `app/routers/` (`backups.py`, `cluster.py`, `files.py`, `mods.py`, `players.py`, `settings.py`, `tasks.py`, `webhooks.py`).
- **Shared Process & Filesystem Utilities**: Added `app/core/process_utils.py` (`find_ark_processes()` with thread-safe TTL cache and `ArkProcessInfo` snapshots) and expanded `app/core/fs_utils.py` with shared `is_subpath()`, atomic write helpers (`atomic_write_text()`, `atomic_write_json()`), and TTL-cached directory sizing (`get_dir_size_cached()`, `invalidate_dir_size_cache()`).
- **File Explorer Drag-and-Drop Queue & Path Persistence**: Added persistent current-folder navigation (`sessionStorage`), drag-and-drop upload overlay (`#files-drop-overlay`), and upload queue state management in `web/static/js/files.js`.
- **Automated Changelog-Driven Versioning & Footer Display**: Added `get_app_version()` (`app/config.py`) reading `CHANGELOG.md` directly (copied into Docker via `Dockerfile`) to drive `FastAPI.version`, Jinja's `get_app_version()`, `<span class="footer-ver">` in `footer.html`, static asset query cache-busters (`?v=...` in `base.html` and `index.html`), and dynamic Service Worker cache naming in `web/static/sw.js`; removed the duplicate version badge from `sidebar.html`.
- **Automated Test Suite & Dev Dependencies**: Added `requirements-dev.txt`, `pytest.ini`, and 30 unit/integration tests across `tests/test_phase1_security.py`, `tests/test_phase2_backend.py`, `tests/test_phase3_4.py`, and `tests/test_phase5_coverage.py`, along with updated verification instructions in `CONTRIBUTING.md`.
- **Live Task Scheduler Status API**: Added `/api/tasks/status` endpoint and live scheduler status display in the Tasks tab.

### Changed
- **100% Opaque Visual Palette & CSS Architecture**: Removed all alpha transparency, translucent overlays, and `backdrop-filter` rules in `web/static/css/style.css`; consolidated duplicate CSS rules; replaced nested `.card` containers with lightweight `.subcard`, `.subcard-summary`, and `.subcard-check` components; migrated 450+ static inline styles into reusable CSS classes (`.tab-header`, `.setting-grid`, `.kpi-row`, `.drop-overlay`, `.upload-widget`, `.modal-box-*`); and unified responsive breakpoints.
- **Cross-Tab UI Deduplication**: Streamlined `banner.html`, replaced duplicated CPU/RAM/Disk widgets in `console.html` with a compact `.console-control-bar`, and removed redundant manual quick-action buttons from `tasks.html` and circular navigation cards from `backups.html` and `settings.html`.
- **Backend Performance & Module Structure**: Precompiled INI section/key-value regexes in `app/core/ark_settings_manager.py`, removed circular dependency on settings from `cluster_manager.py`, added debounced JSON persistence (`flush()`) in `app/core/activity_manager.py`, and improved data directory resolution in `app/config.py`.
- **Pinned Runtime Dependencies & Git Ignore Rules**: Pinned exact package versions in `requirements.txt` and expanded `.gitignore` to exclude `.secret_key`, runtime JSON config/state files, `backups/`, `.pytest_cache/`, and local virtual environments.

### Security
- **Session Nonces, Revocation & API Rate Limiting**: Added per-token nonces and SHA-256 token revocation on `/logout`, fail-closed empty `PANEL_PASSWORD` enforcement (`is_auth_bypassed()` opt-in via `ALLOW_EMPTY_PASSWORD=true`), pruned and bounded the in-memory login rate-limit tracker, enforced constant-time credential verification, added sliding-window endpoint rate limiting (`require_api_rate_limit`) in `app/core/security.py`, and added HTTPS `Secure` cookies, HSTS, `Content-Security-Policy`, and `Permissions-Policy` headers.
- **File Manager & Backup Archive Hardening**: Added `PROTECTED_FILES` access blocking, storage quota validation, symlink blocking, sanitized 500 internal error responses (no exception detail leakage), ZipSlip/TarSlip path traversal checks, and ZipBomb ratio (`MAX_ZIP_COMPRESSION_RATIO = 100`) and uncompressed size guards in `app/core/file_manager.py`, `app/routers/files.py`, and `app/core/backup_manager.py`.
- **Webhook SSRF Protection & Redaction**: Added `is_safe_webhook_url()` DNS/private/loopback/link-local IP validation with `follow_redirects=False` and `mask_webhook_url()` masking in `app/core/webhook_manager.py`.
- **RCON, CLI & Config Sanitization**: Stripped NUL/CR/LF control characters, added `redact_rcon_command()` error-log redaction, `sanitize_steam_id()`, and shared `escape_rcon_quoted_text()` (fixing `PlayerManager.message_player()` quote escaping and validating SteamIDs in `app/routers/players.py` and `app/core/rcon_client.py`); added `_sanitize_cli_param()` in `app/core/cluster_manager.py`, Workshop ID validation, and quote/newline sanitization in `scripts/generate-config.sh`; and added default/empty `PANEL_PASSWORD`/`ADMIN_PASSWORD` startup warnings in `scripts/init.sh`.
- **Container Install Verification, SRI & XSS Hardening**: Verified `arkmanager-netinstall.sh` download size and shebang prior to execution in `Dockerfile`, added Chart.js CDN Subresource Integrity (`integrity` + `crossorigin="anonymous"`) in `web/templates/base.html`, escaped dynamic HTML (including `escapeHtml(nodeTitle)`) and inline handler strings across `app.js` and `files.js`, and capped DOM audit-log rendering to the 100 most recent entries.

### Fixed
- **Non-Cancelling WebSocket Heartbeat & Reconnection**: Replaced timeout-wrapped `receive_text` with a background zero-width keepalive task in `app/main.py` so idle console connections stay alive without dropping incoming commands, cleaned up orphan reconnect sockets, and halted reconnect loops on `1008` session expiry.
- **Task Scheduler & Safe-Restart Reliability**: Prevented duplicate safe-restart countdown tasks, improved persisted save feedback/reload in `tasks.html`, and fixed shared `/api/metrics` cache mutation.
- **Player History Persistence**: Debounced JSON writes and pruned stale or oversized entries in `app/core/player_manager.py`.
- **Mobile Banner Toggle Target**: Fixed the mobile overview toggle button in `web/templates/components/banner.html` to target `#server-overview-banner`.

## [2.0.0] - 2026-09-08

### Added
- **ARK Server Manager Web Panel**: Modern, responsive web management interface built with FastAPI, WebSockets, Chart.js, and vanilla CSS inspired by Dockraft.
- **Multi-Map Cluster Management**: Centralized management for up to 12 official ARK maps sharing the same obelisk directory (`/clusters/ArkCluster`) with automatic port and save directory isolation.
- **Steam Workshop Mods Manager**: Integrated visual catalog with 1-click popular presets (S+, Awesome Spyglass, Dino Storage v2, etc.) and auto-updater.
- **Web File Manager & Editor**: Integrated file explorer with syntax highlighting, file creation, editing, ZIP extraction, and direct access to map saves and cluster obelisk data.
- **Visual Backup & Restore**: Browser-based snapshot creation, download, and one-click restore with automated safety backups.
- **Interactive Webhooks Configurator**: Discord notification builder with embed color customization and test notification delivery.
- **Survivor & Tribe Management**: Live player tracker with kick/ban moderation and tribe administration.
- **Task Scheduler**: Visual interface for power schedules, automated backups, log rotation, and periodic server restarts.
- **Security & Rate Limiting**: 5-attempt login lockout (10-minute ban), 60-minute token expiration, and persistent session encryption.

### Changed
- **Centralized Management**: Replaced obsolete standalone bash scripts with centralized web panel APIs and management background tasks.
- **Docker Compose Ports**: Enabled active port ranges by default for Game UDP (`7777-7800`), Query UDP (`27015-27035`), and RCON TCP (`27020-27035`).
- **Data Protection**: Automatic `AltSaveDir` isolation for all cluster maps to prevent map overwrite or accidental data loss.

### Fixed
- **Container Cgroups RAM Limit**: Accurately detects container RAM limits via cgroups v1/v2 rather than host system RAM, reflecting Docker/CasaOS resource boundaries.
- **ShooterGameServer Live Process RAM**: Direct inspection of the ShooterGameServer process RSS instead of the arkmanager bash wrapper PID, showing true server memory consumption.
- **Top Banner Metric Alignment**: Fixed .overview-item layout to keep values closely paired with their respective labels.
- **Server Readiness Console Notification**: Real-time socket and RCON probe broadcasting [OK] ¡SERVIDOR DE ARK 100% ONLINE Y DISPONIBLE! in the terminal upon complete boot.
- **Web UI & Docker Environment Auto-Sync**: Preserves and imports Docker environment variables (Discord webhooks, schedules, backup intervals) directly into runtime config so they can be edited inside the UI without duplication.
- **Tasks & Automations Grid Alignment**: Balanced equal-height cards for power schedules, automated backups, and dino wipes.
- **Windows CRLF Compatibility**: Enforced Unix LF line endings across all bash scripts and templates, plus Docker build-time `sed` sanitization.

## [1.1.1] - 2026-07-24

### Fixed
- **Healthcheck Sizing for HDDs & Mods**: Updated Dockerfile `HEALTHCHECK` with `--start-period=25m`, `--timeout=30s`, and `--retries=5` to prevent false `unhealthy` container status during slow startup on mechanical HDDs with heavy mod packs.
- **System Timezone Symlinking**: Updated `scripts/init.sh` to dynamically link `/etc/localtime` and `/etc/timezone` to `/usr/share/zoneinfo/${TZ}`, ensuring system utilities (`date`, `arkmanager`, `healthcheck.sh`) evaluate local time correctly.
- **GitHub API Rate Limit Bypass**: Added `--commit=master` flag to `netinstall.sh` in Dockerfile to bypass GitHub API rate-limiting issues during GitHub Actions CI builds.
- **Directory Creation**: Guaranteed `/var/log/arktools` and `/etc/arkmanager` creation in `mkdir -p` prior to `chown` in Dockerfile and `init.sh` to prevent container boot warnings.
- **Binary PATH Export**: Exported `/usr/local/bin` in container scripts (`init.sh`, `start.sh`, `healthcheck.sh`, `restore.sh`) to prevent `arkmanager: command not found` errors when switching users with `su - steam`.
- **Local Time Log Formatting**: Updated `scripts/start.sh` backup messages to display local time format instead of forced UTC.
- **RCON Broadcast Error Suppression**: Muted stderr output on `arkmanager broadcast` during schedule warning when RCON port is offline during early startup.

### Changed
- **Documentation Refinements**: Added power schedule vs. auto-restart comparison table, HDD healthcheck tuning guide, and aligned default environment variables across README and documentation files.
- **Container RAM Limit Variable (`MEM_LIMIT`)**: Added configurable `MEM_LIMIT` variable (default: `12G`) with `mem_limit` and `deploy.resources.limits.memory` in `docker-compose.yml`, `.env.example`, README, and configuration guides.

## [1.1.0] - 2026-07-23

### Added
- **Automatic Power Schedule (`SCHEDULE_ENABLED`)**: Automated game process start/stop schedule (`SCHEDULE_START`, `SCHEDULE_STOP`, `SCHEDULE_WARN_MINUTES`, `TZ`) to conserve CPU/RAM during off-peak hours while keeping the Docker container running.
- **Active Player Protection**: Power schedule postpones process shutdown if active players are connected.
- **Timezone Support (`TZ`)**: Container level timezone support via `tzdata` package to evaluate schedules and log timestamps in local time.
- **Schedule-aware Healthcheck**: Updated `scripts/healthcheck.sh` to report healthy status when the ARK process is intentionally stopped outside the active window.
- **Automated Backups & Rotation**: Count-based rotation (`BACKUP_MAX_COUNT`) and configurable backup intervals (`BACKUP_INTERVAL_HOURS`).
- **One-Command Save Restoration**: Executable `scripts/restore.sh` script with automatic pre-restoration safety backups.
- **Multi-language Discord Webhooks**: Real-time channel notifications for server events, backups, restarts, and power schedule in Spanish or English (`DISCORD_LANGUAGE=es/en`).
- **Scheduled Restarts**: Periodic automated server restarts (`AUTO_RESTART_HOURS`) with in-game warnings and pre-save.
- **Mod Installation Error Handling**: Tolerant Steam Workshop mod installation script handling missing or private mod IDs gracefully.
- **Environment Variable Validation**: Early format and integer validation for port, schedule, backup, and rate environment variables.
- **Repository Guidelines & Governance**: Added `.gitattributes` for LF normalization, `.gitignore`, `CONTRIBUTING.md`, and issue templates.
- **CI Build & Lint Workflows**: GitHub Actions workflow for ShellCheck linting and dry-run Docker image build verification on PRs.

### Changed
- **Default RCON Security**: Updated `docker-compose.yml` quickstart example default to `RCON_ENABLED=false` to prevent accidental public RCON exposure with default credentials.
- **Documentation**: Expanded README.md and management guides with RAM/CPU sizing references and multi-map cluster resource scaling guidelines.

### Fixed
- **Line Ending Normalization**: Converted `Dockerfile`, `docker-compose.yml`, `.env.example`, and repository scripts to Unix LF line endings.
