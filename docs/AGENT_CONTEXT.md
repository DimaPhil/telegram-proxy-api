# Maintainer context

Read root `AGENTS.md` first. This guide describes the implementation introduced in PR #1. Check current source, tests and GitHub for delivery status, and inspect the running service for deployment status.

## Product and boundaries

The API exposes read-only access to one personal Telegram account, with one owner-authorized write: `chats_join` joins a public channel or public supergroup for monitoring, then best-effort mutes and archives it. Everything else stays read-only; never send, edit, delete, leave or modify other chats, and leave notification/folder settings of chats the owner already belongs to untouched. `tg` is a separate HTTP client for that deployed API. API and CLI are separate Python distributions, built and released from one repository at the same version. Installing `tg` requires HTTPX but no FastAPI, Telethon, Telegram session or Bot token. Python 3.12 is the minimum; CI tests 3.12 and 3.14.

There are three distinct credentials: the API bearer token used by `tg`; the personal-account Telethon session plus API credentials on the server; and the optional BotFather token on the server. The Bot cache encryption key is a fourth secret. Never interchange them, print them or send them to another service. CLI login does not authenticate Telegram, and CLI logout does not revoke the server token.

## Source map

| Concern | Canonical files |
| --- | --- |
| HTTP routes, lifespan, binary headers, OpenAPI | `src/telegram_proxy_api/app.py`, `dependencies.py`, `responses.py` |
| Public DTOs and configuration | `src/telegram_proxy_api/models.py`, `config.py` |
| Telethon implementation and hybrid facade | `src/telegram_proxy_api/gateway.py` (`TelethonGateway`, `TelegramGateway`, `GatewayResult`, `_ObservedBotStream`) |
| Request pacing, budgets and bounded expiry caches | `src/telegram_proxy_api/pacing.py` (`RequestPacer`, `SlidingWindowBudget`, `ExpiringKeys`) |
| Bot HTTP transport, safe errors, file ownership | `src/telegram_proxy_api/bot_client.py` (`BotApiClient`, `BotApiError`, `BotFileStream`) |
| Encrypted SQLite and durable cursor | `src/telegram_proxy_api/bot_store.py` (`BotUpdateStore`) |
| Provider serialization | `serializers.py` for Telethon; `bot_serializers.py` for Bot payloads |
| CLI parser, catalog and transport | `cli/src/telegram_proxy_cli/main.py`, `catalog.py`, `client.py` |
| CLI credentials, skill and completion | `cli/src/telegram_proxy_cli/config.py`, `skill.py`, `completion.py` |
| Contract generator and snapshot | `scripts/export_openapi.py`, `cli/src/telegram_proxy_cli/openapi.json` |
| Consumer agent skill | `cli/src/telegram_proxy_cli/skills/tg/SKILL.md` and `source.json` |
| Release, installer and validation | `.github/workflows/{ci,release}.yml`, `scripts/{check,release,install-tg}.py`, `requirements.lock` |
| Coding-agent guards | `.claude/settings.json`, `.codex/hooks.json`, `scripts/guard_generated_files.py`, `tests/test_agent_config.py` |

## Request routing

FastAPI delegates to `TelegramGateway`. The facade returns `GatewayResult(data, meta)` for JSON operations. Every chat id in a response is the marked id from `utils.get_peer_id` (`TelethonGateway._entity_key`); global search derives each hit's id from `message.peer_id`. Numeric candidates never include `PeerChat` for positive ids, because Telethon casts it to `InputPeerChat` without a lookup. `meta.provider` and `meta.fallback_used` belong to each request; never add mutable “last provider” state. Binary responses carry `X-Telegram-Provider` and `X-Telegram-Fallback`. Health reports both providers and retains HTTP 200 even when degraded.

Telethon link previews expose embedded photos/documents through the media manifest. Both streaming downloads and ZIP bundles use `MediaDescriptor.download_media` to select the embedded file with the same photo-first precedence as Telethon's file metadata; the enclosing `MessageMediaWebPage` cannot be passed to `iter_download`.

| Operation | Route in primary mode |
| --- | --- |
| Owner identity, contacts, dialogs, common chats | Telethon |
| History, search, message context, including sender/date filters | Telethon; the cache is never complete history |
| Resolve/chat metadata for negative IDs or usernames | Bot first when ready, but private results use Telethon |
| Positive private-user metadata | Telethon |
| Exact private message by numeric ID | Verified Business/Secretary cache, then permitted Telethon fallback |
| Single-message media manifest | Same cache route when `include_album=false` |
| Albums and ZIP bundles | Telethon |
| Chat profile photo (`chats_photo`) | Telethon |
| Join (`chats_join`), batched newest ids (`chats_latest`), update stream (`updates_stream`) | Telethon |
| Single file with the cached message's `<message_id>:0` media ID | Bot preflight/stream if supported; hosted files known to exceed 20 MiB go directly to Telethon |

`TelegramGateway` runs a Telethon supervisor (`TELEGRAM_RECONNECT_INTERVAL`): Telethon's own auto-reconnect gives up after `TELEGRAM_CONNECTION_RETRIES`, so the supervisor reconnects with backoff, closes update streams with reason `telegram-disconnected`, and in Bot modes retries a failed boot start plus the owner identity check. `off` still fails fast at boot. `TelethonGateway.reconnect` calls `disconnect()` before `connect()` (Telethon's sender-level give-up leaves its update and keepalive tasks running, and `connect()` would start a second set) and re-checks the session with `users.getUsers(self)`. Every terminal session failure goes through `TelethonGateway._session_rejected`: an unauthorized or credential-less start, Telethon's 401 family, `AuthKeyError`/`AUTH_KEY_DUPLICATED`, `AuthKeyNotFound`, and `get_me()` returning `None` (Telethon swallows 401 there). It sets `auth_failed` and closes update streams with reason `telegram-auth-required`; requests return 503 `telegram-auth-required`, health is degraded and the supervisor stops. `ConnectionError`/`TimeoutError` map to 503 `telegram-connection`.

`off` starts only Telethon. `shadow` polls/stores Bot updates but routes public reads through Telethon. `primary` applies the table. Current code conservatively requires a verified active connection and caught-up poller even for Bot metadata reads. A Bot cache miss or recoverable transport/schema failure may use Telethon once. Only provider-wide Bot errors (`auth-required`, `rate-limited`, `unavailable`, `invalid-response`, `conflict`) enter shared provider state via `_record_error`; request-scoped ones (`not-found`, `bad-request`, `file-too-large`) stay with their request (`_request_error`). Primary-mode `resolve` answers from the Bot only when the Telethon session already knows the peer, so an explicit resolve leaves the peer usable for history and join. Unsupported capabilities select Telethon directly and are not marked as attempted Bot fallback. Bot authentication failure (503), rate limit (429) and identity mismatch must not be bypassed. Telethon-only endpoints remain independent of Bot failures.

## Telegram account safety

The Telethon session is the owner's personal account, so request shape matters as much as correctness. `TelethonGateway._call` is the single choke point: every Telegram operation takes a `_RequestPacer` slot (bounded concurrency plus minimum spacing) and maps errors. Downloads hold `_download_limiter` for the whole transfer instead. Never nest `_call` inside an awaitable passed to `_call`; with one free slot that deadlocks.

String references resolve from the session database only (`client.session.get_input_entity`). Do not call `client.get_input_entity` or `client.get_entity` with a string elsewhere: on a cache miss Telethon silently issues `contacts.resolveUsername`, the most flood-prone read. Remote name resolution lives in `_resolve_remote_name`, which is serialized, re-checks the session after waiting, spends the rolling `TELEGRAM_RESOLVE_LIMIT` budget and negatively caches misses. Numeric references never resolve usernames.

`chats_join` resolves without remote username lookup, reads the channel (`channels.getChannels`) and only calls `channels.joinChannel` for a public chat the account has left; refusals (private, approval-gated, banned, too many channels) are 403 `not-joinable`, users and basic groups 400. The membership check and join run under one lock (so a concurrent retry sees the first join) and spend the rolling `TELEGRAM_JOIN_LIMIT` budget; new joins then mute (`account.updateNotifySettings`) and archive (`folders.editPeerFolders`); follow-up failures only flip `muted`/`archived` in the result. An existing membership is read from `messages.getPeerDialogs` and never modified.

`chats_latest` answers every member chat with one `messages.getPeerDialogs` call. Ids are looked up in the session database only; unknown ids cost nothing. A left/forbidden chat or a peer missing from the result is `member=false`. If Telegram rejects the batch because of one peer (a 400/403 RPC error, not a flood), the batch is bisected and the offending peers are skipped for `TELEGRAM_LATEST_NONMEMBER_TTL` so steady-state polling stays one request; a successful join clears the skip. `status=skipped` reflects this request's rejections as well as the cool-down, so `TELEGRAM_LATEST_NONMEMBER_TTL=0` never reports a rejected peer as `not_member`.

Passive updates (`TELEGRAM_RECEIVE_UPDATES`, default on) let Telethon receive pushes. Telethon's `catch_up=False` default means connect only adds `updates.getState`; gap recovery (`getDifference`/`getChannelDifference`) runs in Telethon's own loop, outside `_RequestPacer`, and handles its flood waits itself. A `NewMessage` handler publishes only new regular messages (no edits, deletions or service messages) to `UpdateHub` (`updates.py`), which fans out to subscribers whose requested marked chat ids match; nothing else leaves the process. Each subscriber has a bounded backlog (`TELEGRAM_UPDATES_QUEUE_LIMIT`); overflow drops it and ends that stream. Subscription happens on the generator's first step so an unstarted response never leaks a subscriber; disconnect and shutdown remove it. Uvicorn's graceful shutdown is bounded (5 s) because open streams never finish. Telegram may throttle passive updates for large or inactive channels, so consumers keep polling `chats_latest` as the source of truth.

Downloads prefetch their first chunk under `_download_limiter` and `_translate_errors` before headers are sent (`_PrefetchedStream` releases the permit on `aclose`), so flood waits and connection errors become HTTP errors; later chunks are translated too. Bundles are `ZIP_STORED`, spooled to a temporary file, capped by `TELEGRAM_BUNDLE_MAX_BYTES` on the final archive size (413); `_download_chunks` closes Telethon's download iterator in `finally` so an aborted download returns a borrowed other-DC sender, and reserve `manifest.json`; Telethon and Bot file names both go through `serializers.safe_file_name`. Only real files (`serializers.downloadable_media`) get media descriptors. `chats_latest` bisects only on errors that name a peer (`_PEER_ERRORS`) and reports `status` per id.

Map every `FloodError` subclass carrying `seconds` (flood, premium flood, slow mode) to 429 with `Retry-After`, and frozen-account errors to 403 `account-frozen`. Local budget exhaustion is 429 `local-rate-limit` and must not reach Telegram. Do not add automatic retries above Telethon's own `flood_sleep_threshold`. Telethon remembers flood deadlines per request type only in memory, so restarts forget them.

## Data and concurrency invariants

- Standard bot-DM `message` updates are not the owner's private conversations and never enter the read cache. Only business updates from the configured owner and active connection qualify. Revalidate with `getBusinessConnection`; compare the owner to Telethon when available.
- A complete update batch, deletions and next offset commit in one SQLite transaction. A failed transaction must never advance acknowledgment. Durable ordering prevents stale replay from resurrecting deleted messages.
- A failed poll disables cached reads immediately. Drain pending updates before reenabling them. Connection edits/disable clear messages. A poll's success is recorded as the time it was sent, since only updates before then are certainly delivered. A gap of 24 hours since then clears stale messages, checked at startup, before every poll and before serving a cached message. A malformed update (`MalformedBotUpdateError`, other than its `update_id`) is skipped inside a savepoint of the batch transaction and clears all cached messages, since it may have been a deletion; any other `BotStoreError` (local decryption or corruption) rolls back the whole batch and keeps its cursor. A week without nonempty updates resets the cursor/order epoch before polling, because Telegram may randomize update IDs; empty polls must not extend that epoch.
- Records use AES-256-GCM; separate encryption/index keys come from HKDF. Identifiers use opaque HMAC indices. The database is private (0600), retained messages expire after 30 days by default, and the root key lives separately. Key/owner mismatch or authentication failure must make the cache unusable.
- Recheck live cache/connection/error state after each awaited media preflight. A concurrent revoke, edit, deletion, 401 or 429 can invalidate a previously selected message. Close invalidated upstream streams. A midstream error aborts the transfer, updates provider health and never starts a fallback response after headers.
- `BotFileStream`, `_ObservedBotStream` and `ClosingStreamingResponse` cooperate to close upstream responses even before the first body byte. Preserve explicit `aclose` forwarding when refactoring.
- Authentication errors stay terminal until restart; concurrent recoverable errors cannot overwrite them. Cooldowns also survive concurrent failures. Check global error state before fallback, not merely the local exception.

## Changing the API or CLI

1. Change typed routes/DTOs and tests. Keep explicit operation IDs stable and declare binary response content accurately.
2. Run `.venv/bin/python scripts/export_openapi.py`. The bundled schema normalizes title/version so build version stamping does not cause false drift; the rest of the contract is compared in CI.
3. Review `catalog.py` command mappings and parser support. Flags derive from parameter schemas. Unsupported parameter/body schemas and duplicate operation IDs fail validation. Every operation needs a reviewed friendly command even though `operations call` is also available.
4. Update the bundled consumer skill, CLI README and completion tests when user-facing behavior changes. Completion derives candidates from the same parser without API calls or credential reads.
5. Run `make check` and inspect the generated diff. Do not hand-edit OpenAPI, weaken parity checks or import server code into the CLI.

## Validation

```bash
make install
make check
.venv/bin/python scripts/export_openapi.py --check
docker build --tag telegram-proxy-api:check .
```

Unit tests never read `.env` or exported service variables (`tests/conftest.py` clears them), and the uvicorn app is built in `main()` rather than at import. `scripts/check.py` is the shared local/CI/release gate: Ruff, strict mypy, schema parity, server tests and CLI tests. Both suites enforce at least 80% coverage. Legacy Telethon serialization/session/auth modules have narrowly scoped typing exemptions; new modules remain strict. CI installs Bash/Zsh/Fish test shells. `tests/test_cli_api.py` exercises every API operation through the independent client. `test_hybrid_gateway.py`, `test_bot_store.py` and `test_bot_client.py` contain the security, ordering and concurrency regressions above. Release tests cover version selection, checksums, conflicts and installer failure behavior; `scripts/release.py` also smoke-tests an actual built CLI wheel in a temporary home.

CI validates Compose configuration, builds through `docker compose build` (the deploy path) and checks the image's `org.opencontainers.image.revision` label. Builds use the default bridge network; do not reintroduce `build.network: host`, because Compose v5 builds through Bake, which requires an interactive `--allow=network.host` grant and fails `docker compose up --build`. A host whose bridge builds cannot resolve DNS needs `"dns"` in its Docker daemon configuration instead (see README deployment notes). Compose publishes the API on `127.0.0.1` only; Docker port rules bypass ufw, so expose it through `tailscale serve` or another proxy. Downstream Compose stacks join the external network `telegram-proxy-api_default` and call `http://telegram-proxy:4040`, so renaming the checkout directory, Compose project, service or default port breaks them. Deployments pass `GIT_REVISION` and verify the running container's revision label, since `docker compose up` silently keeps a container whose image did not change.

`make test-e2e` is opt-in via `TELEGRAM_E2E_ENV_FILE` plus `E2E_CHAT_ID`, `E2E_TEXT_MESSAGE_ID` and `E2E_MEDIA_MESSAGE_ID`. The Bot test additionally requires `TELEGRAM_BOT_E2E=1`, `E2E_BOT_MESSAGE_ID` and configured primary mode. Do not run real-account tests against a session/token already owned by a running instance. Unit tests, builds and mocked transport success do not prove live account acceptance.

## Release and installation

Successful main-push CI triggers the Release workflow; pull-request CI does not publish. A manual UI run accepts a higher `X.Y.Z` version and is restricted to main. Automatic releases use the next minor version from existing semantic tags, falling back to the project baseline. Both project manifests are stamped only in the build checkout. The workflow serializes releases, checks ancestry, resumes interrupted drafts and makes an already-published commit a no-op. Artifacts include both wheels/sdists, `SHA256SUMS`, `release.json`, `install-tg.py` and `requirements.lock`. No registry publication or server deployment is implied.

The supported installer verifies the CLI wheel and `requirements.lock` checksums, creates a versioned isolated environment in `~/.local/share/tg/releases`, installs with `pip install -c requirements.lock`, installs skill/completion and atomically updates `~/.local/bin/tg`. After switching it prunes older `X.Y.Z-<12 hex>` environments, keeping the active one and the two most recent others; it never follows symlinks and treats deletion failures as warnings. The release smoke test checks that installed dependencies match the lock. It preserves unrelated executables, skills and completion files. Direct pip/wheel installs have no Python postinstall hook: users must run `tg skill install` and `tg completion install` themselves.

CLI credentials live only at `~/.lilfeel/tg/credentials.json`, independent of `XDG_CONFIG_HOME`. When upgrading an installation that used `~/.config/tg/credentials.json` or a custom XDG config directory, move that file manually while preserving mode 0600 before running the new CLI.

Managed skill copies live at `~/.agents/skills/tg`, with a relative Claude adapter at `~/.claude/skills/tg`. Completion files live under `~/.local/share/bash-completion/completions`, `~/.local/share/zsh/site-functions` and `~/.config/fish/completions`. Installation adds marked blocks to Bash/Zsh rc files; symlinked or conflicting managed files are preserved with warnings. For dotfile managers, use `tg completion install --no-shell-init` and integrate through the manager. Open a new shell afterward; Bash login profiles must source `.bashrc`.

## Operator checks and authorization

Keep Bot mode off until the owner approves the disclosed use under current Telegram terms. Configure token, owner ID and a separately stored encryption key; start shadow, connect the owner account, inspect `/healthz`, then deliberately enable primary. Roll back with off. If the store has no connection, reconnect the bot after polling begins. Existing webhooks require explicit operator removal; code never deletes them. Run one service process, one poller and one Telethon session owner. Protect any non-local deployment with API bearer authentication.

Before reporting “done,” distinguish local validation, hosted checks, merge, release publication, installation, deployment and live acceptance. Refresh the relevant evidence. No earlier implementation request authorizes a later merge, release dispatch, live activation, migration or destructive cache/session operation.
