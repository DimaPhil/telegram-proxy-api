# telegram-proxy-api

Read-only Telegram data proxy with FastAPI, Telethon and an optional official Bot API provider. Its only write is joining a public channel or supergroup on request (muted and archived) so it can be monitored. The independently installed `tg` CLI calls the deployed HTTP API and provides JSON-first access for agents. Both packages release together.

Future contributors should start with [AGENTS.md](AGENTS.md) and the [maintainer context](docs/AGENT_CONTEXT.md).

## Features

- FastAPI REST API with OpenAPI at `/openapi.json`, `/schema/openapi.json`, and `/schema/openapi.yaml`
- Long-lived Telethon session stored on a mounted volume for Docker and Ubuntu deployments
- Read-only v1 API for chats, contacts, self info, message retrieval, context, search, media manifests, streaming downloads, and ZIP bundles
- Telegram safety defaults: low `flood_sleep_threshold`, serialized history-heavy reads, cached entity resolution, and one-session-owner deployment guidance
- Local-only e2e harness for a personal Telegram account, plus unit/integration tests with 80% coverage enforcement
- Encrypted Business/Secretary update cache, verified owner identity, provider health and response provenance
- Schema-driven `tg` commands, a bundled agent skill, shell completion and enforced API/CLI parity
- Channel monitoring: batched newest-message ids in one Telegram request and a server-sent event stream of new messages

## Install `tg`

Requires Python 3.12+ on macOS or Linux. Download the installer from the [latest GitHub release](https://github.com/DimaPhil/telegram-proxy-api/releases/latest), then run it:

```bash
python3 install-tg.py
tg login --url https://your-api.example
tg auth-status --remote
tg chats list
tg messages search --query "meeting"
tg operations list
```

The installer verifies the CLI wheel checksum, installs into an isolated environment under `~/.local/share/tg`, and links `~/.local/bin/tg`. Put `~/.local/bin` on PATH. It installs the bundled skill globally and shell completions; unrelated existing files are preserved. Use `--version X.Y.Z` to install an exact release; releases published before the installer verified `requirements.lock` must be installed with the `install-tg.py` attached to that release. `tg login` prompts for the API bearer token without echo; this is separate from Telegram account authentication. For automation, use `TG_API_URL` and `TG_API_TOKEN` or `--token-stdin`. Credentials are stored with mode 0600 and bound to one API URL. See [CLI documentation](cli/README.md).

## Provider routing and rollout

`TELEGRAM_BOT_MODE=off` preserves Telethon-only operation. `shadow` starts Bot polling and encryption but serves all public reads through Telethon. `primary` prefers Bot metadata and exact observed private messages, with capability-aware fallback. History, contacts, dialogs, search, context, albums and bundles always use Telethon; a cache miss is never proof that a message does not exist.

Before enabling collection, the owner must confirm that the disclosed proxy/cache use complies with the current [Telegram Bot Developer Terms](https://telegram.org/tos/bot-developers), including Business data restrictions. Keep mode `off` until that activation gate is met. Implementation and tests do not enable live collection.

1. Create a bot with BotFather, enable Secretary Mode and configure its privacy policy to disclose this private proxy and retention period.
2. Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_BOT_OWNER_USER_ID` to the same account as Telethon, and `TELEGRAM_BOT_STORE_KEY` to a separately stored random base64-encoded 32-byte key. Never store the key with the SQLite database or commit either secret.
3. Start in `shadow`, connect the owner account to the bot and select eligible private chats. If no connection is known yet, disconnect/reconnect after polling starts so Telegram sends its connection update. Existing webhooks must be removed explicitly by the operator; startup never deletes them.
4. Check `/healthz`: both providers healthy, poller running and connection verified. Compare read responses, then switch to `primary`. Roll back with `off`.

Generate the cache key locally and transfer it directly to your secret manager:

```bash
python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Messages expire after `TELEGRAM_BOT_RETENTION_DAYS` (default 30, range 1–365). Connection edits/disable and missed-update windows clear cached messages. Every record is authenticated/encrypted with AES-GCM and indexed with opaque HMAC keys. A failed poll disables cached reads until catch-up completes; 401 and 429 never fall back to evade authentication or cooldowns. A bot error about one chat (not found, bad request, file too large) affects only that request; authentication, rate limits, transport failures and a `getUpdates` conflict (another poller) degrade the provider. A gap of a day or more since the last successful poll was sent, including a host suspended mid-poll, clears cached messages before they can be served. A malformed update is skipped instead of blocking polling, and clears cached messages because it might have been a deletion; a local cache failure instead rolls back the whole batch and keeps its cursor. Only one process may own the bot poller and Telethon session. Keep the cache on the persistent service volume. Key rotation means disabling Bot mode and deleting only the disposable Bot cache before starting with a new key; preserve the Telethon session.

JSON responses include `meta.provider` and `meta.fallback_used`; downloads include `X-Telegram-Provider` and `X-Telegram-Fallback`. Health retains its HTTP 200 response and reports degraded providers in its body; `telegram_connected` and `telethon.healthy` describe the personal session only, and the Compose healthcheck marks the container unhealthy when Telethon is down. Every error is a problem JSON (`type`, `title`, `status`, `detail`) and every operation declares its 4xx/5xx problem responses in the OpenAPI document. Enable `API_AUTH_ENABLED=true` with a strong token on any non-local deployment.

## Quick Start

1. Create Telegram API credentials at [my.telegram.org](https://my.telegram.org/apps).
2. Create a local env file:

```bash
cp .env.example .env
```

3. Authenticate once and persist the session volume:

```bash
docker compose --profile auth run --rm telegram-auth
```

4. Start the API:

```bash
docker compose up -d telegram-proxy
```

The API will be available at [http://localhost:4040](http://localhost:4040) by default. Set `PORT` to change it; the app also still accepts `APP_PORT` for compatibility. Compose publishes the port on `127.0.0.1` only, because Docker's port rules bypass host firewalls such as ufw; expose it to other machines through a reverse proxy or `tailscale serve`. Compose rotates container logs (3 × 10 MB).

## Manual Authentication Without Docker

```bash
make install
make auth
make run
```

The auth CLI stores the Telethon SQLite session under `TELEGRAM_SESSION_DIR/TELEGRAM_SESSION_NAME.session` with mode 0600, because it holds the account's authorization key. `TELEGRAM_SESSION_STRING` is imported only when that file does not exist yet; delete the file to re-import a new string.

For local development, `.env.example` uses `./data/telegram` so `make auth` writes to a project-local directory instead of a root-owned path. Outside Docker the server binds `APP_HOST=127.0.0.1` by default and logs a warning when it listens on another interface without API authentication; FastAPI's `/docs`, `/redoc` and `/openapi.json` are disabled whenever authentication is on (the authenticated `/schema/openapi.json` remains).

## Important Session Rule

Only one long-lived service instance should own a Telegram session for a given account. Running the same session from multiple hosts or containers risks `AUTH_KEY_DUPLICATED`, which invalidates the session.

Telethon retries a dropped connection `TELEGRAM_CONNECTION_RETRIES` times and then gives up; a supervisor checks the connection every `TELEGRAM_RECONNECT_INTERVAL` seconds (default 5, `0` disables) and reconnects with backoff, and in Bot modes it also retries a Telethon start that failed at boot. Open update streams are closed with reason `telegram-disconnected` so clients re-sync. Each reconnect fully disconnects first and re-checks the session with an authorized request. A missing session or one Telegram rejects (revoked, expired, deactivated, used elsewhere, lost auth key) returns 503 `telegram-auth-required`, closes update streams with reason `telegram-auth-required` and stops the supervisor until `telegram-proxy-auth` and a restart.

## Request Pacing

Telegram publishes no request limits for user accounts, so the service applies conservative local budgets to keep the personal account away from bursts and repeated username lookups:

| Variable | Default | Effect |
| --- | --- | --- |
| `TELEGRAM_MAX_CONCURRENT_REQUESTS` | `2` | Telegram operations in flight at once. |
| `TELEGRAM_MIN_REQUEST_INTERVAL` | `0.35` | Minimum seconds between operation starts. |
| `TELEGRAM_DOWNLOAD_CONCURRENCY` | `2` | Concurrent media downloads, streams and ZIP bundles. |
| `TELEGRAM_RESOLVE_LIMIT` / `TELEGRAM_RESOLVE_WINDOW` | `20` / `3600` | New usernames, phones or invite links resolved through Telegram per rolling window. |
| `TELEGRAM_RESOLVE_NEGATIVE_TTL` | `3600` | Seconds a name Telegram could not resolve is answered locally as not found (`0` disables). |
| `TELEGRAM_JOIN_LIMIT` / `TELEGRAM_JOIN_WINDOW` | `20` / `3600` | New channel joins per rolling window. |
| `TELEGRAM_LATEST_NONMEMBER_TTL` | `600` | Seconds a peer that broke a batched `chats/latest` request is skipped (`0` disables). |
| `TELEGRAM_RECEIVE_UPDATES` | `true` | Receive passive updates for `/updates/stream`; `false` makes the stream return 503. |
| `TELEGRAM_UPDATES_QUEUE_LIMIT` / `TELEGRAM_UPDATES_PING_INTERVAL` | `1000` / `15` | Per-stream backlog before the stream is closed; seconds between `: ping` comments (at most 45, below the CLI's read timeout). |
| `TELEGRAM_BUNDLE_MAX_BYTES` | `268435456` | Largest media ZIP bundle; larger albums return 413 `bundle-too-large`. |

Chat ids in every response are marked ids (`-100…` for channels and supergroups), the format `/resolve` returns; bare positive ids are still accepted as input and tried as a user, then as a channel. Unknown numeric ids are 404 and never guessed to be basic groups. Usernames already in the session database never reach Telegram. A username that is not cached is resolved only by endpoints that explicitly allow it (`/resolve`, `from_user`, common chats); other endpoints return 404 and ask for the numeric ID. An exhausted local budget returns 429 with `Retry-After` and type `local-rate-limit` without contacting Telegram. Telegram flood waits of every kind return 429 with `Retry-After`; a frozen account returns 403 with type `account-frozen`.

## API Surface

- `GET /healthz`
- `GET /me`
- `GET /contacts`
- `GET /resolve?value=@username`
- `GET /chats`
- `GET /chats/latest?chat_ids=-100…,-100…`
- `POST /chats/{chat_id}/join`
- `GET /chats/{chat_id}`
- `GET /chats/{chat_id}/topics?page=1&page_size=25` (`tg chats topics --chat-id=-100…`)
- `GET /chats/{chat_id}/photo`
- `GET /users/{user_id}/common-chats`
- `GET /chats/{chat_id}/messages`
- `GET /chats/{chat_id}/messages/{message_id}`
- `GET /chats/{chat_id}/messages/{message_id}/context`
- `GET /messages/search`
- `GET /chats/{chat_id}/messages/{message_id}/media`
- `GET /chats/{chat_id}/messages/{message_id}/media/{media_id}`
- `GET /chats/{chat_id}/messages/{message_id}/media/bundle`
- `GET /updates/stream?chat_ids=-100…,-100…` (`text/event-stream`)

## Channel Monitoring

Chat ids are the marked ids `/resolve` returns (`-100…` for channels and supergroups).

- `POST /chats/{chat_id}/join` joins a public channel or public supergroup, then mutes and archives it, returning `{chat_id, already_member, muted, archived}`. It is idempotent: an existing membership is reported with its current mute/archive state and never changed. Mute/archive failures only show up as `false`. Users and basic groups are 400; private, invite-only, approval-gated or banned chats are 403 `not-joinable`; flood waits and the local join budget are 429.
- `GET /chats/latest?chat_ids=…` (1–100 distinct ids, request order kept) returns `{chat_id, member, status, top_message_id}` per id using one Telegram request for all member chats. `status` is `member`, `not_member` (left or not joined), `unknown` (not in the session, never costs a request) or `skipped` (Telegram rejected this peer recently; retried after `TELEGRAM_LATEST_NONMEMBER_TTL`). Only errors that name a peer are bisected; any other failure is returned as an error.
- `GET /updates/stream?chat_ids=…` (1–500 ids) sends `event: ready` once subscribed, `event: message` with `{chat_id, message_id, grouped_id, date}` for each new message in a requested chat, and a `: ping` comment every 15 s. Edits, deletions, service messages and unrequested chats are never sent. When the server ends a stream (overflow, shutdown, Telegram disconnect, rejected session) it first sends `event: closed` with `{reason}`; reconnect and re-sync with `chats/latest`. Delivery is best-effort: Telegram may throttle passive updates for some channels, so keep polling `chats/latest` as a fallback.

## History Filters

- `messages` and `messages/search` accept `from_user`, `since` (inclusive), `until` (exclusive) and `before_id`; naive times are UTC. `query` is optional on search when `from_user` is set, and `from_user` on search requires `chat_id`.
- Filtered queries use cursor pagination: pass `meta.next_before_id` as `before_id` until it is null; `page` must stay 1. Unfiltered queries keep page pagination and also return the cursor.
- Groups filter senders on Telegram's side. Telegram ignores sender filters in private chats, so those are read newest-first and filtered locally, stopping at `since` or after a bounded window (2,000 messages); a page may then hold fewer items with `next_before_id` set, so keep paging while it is set. `from_user=me` works in private chats.
- Search without `chat_id` is global: each hit carries its own `chat_id`, and pages are served from one scan of at most 1,000 results (`page * page_size <= 1000`).
- `include_raw=false` omits `telegram_raw` from message summaries and their forward headers.
- `users/{user_id}/common-chats` lists groups and channels both accounts belong to; it excludes the private chat and chats either side has left.

## Media Download Semantics

- `GET /.../media` returns a manifest of downloadable media items. Link previews without a file, locations, polls, contacts and similar media have nothing to download and are not listed (`has_media` is false).
- `include_album=true` collects sibling messages that share the same Telegram `grouped_id`.
- `GET /.../media/{media_id}` streams a single file with binary headers. The first chunk is fetched before headers are sent, so flood waits and connection failures are proper 429/503 responses. Message downloads, including bundles, wait out Telegram flood waits of up to 30 seconds, because an aborted download restarts from the beginning; longer waits still fail it. Other requests keep `TELEGRAM_FLOOD_SLEEP_THRESHOLD`.
- `GET /.../media/bundle` returns an uncompressed ZIP archive containing every file plus `manifest.json`, whose entries add `archive_name`. File names are reduced to safe base names. The archive is spooled to disk before sending; bundles whose archive (media plus manifest and ZIP headers) exceeds `TELEGRAM_BUNDLE_MAX_BYTES` return 413.
- `GET /chats/{chat_id}` returns `forum` (boolean), `about` and the member count. Use `tg chats list` for `unread_count`, `archived` and `last_message_at`, which are null in chat details.
- For `forum=true`, `tg chats topics` lists topics through Telethon. Topic IDs are strings unique within each chat. Pages share a 30-second snapshot.
- `GET /chats/{chat_id}/photo` returns the chat's small profile photo (normally `image/jpeg`) with the same binary headers, or 404 when the chat has no photo. It always uses Telethon.

## Development

Install dependencies:

```bash
make install
```

This creates a local `.venv` automatically and installs all dependencies there, so it works with Homebrew-managed Python environments that block system-wide `pip install`.

Run tests:

```bash
make test
```

Run the complete API/CLI contract, lint, format, strict typing, dead-code and test gates:

```bash
make check
```

The API unit suite is hermetic: outbound network is refused and local time is a non-UTC zone. Besides example tests it holds property-based and model-based tests (`tests/test_properties.py`, Hypothesis with a fixed seed) and differential tests against Telethon. At runtime, every request the server's Telethon client sends passes `rpc_policy.ReadOnlyTelegramClient`, which allows only an explicit list of reads, plus the join steps inside `chats_join`, before anything reaches Telegram.

Mutation testing checks that the tests catch injected bugs in the safety-critical modules (the read-only guard, budgets, update fan-out, Bot cache). It takes about six minutes, fails below the kill-rate floor in `scripts/mutation.py`, and runs in CI when those modules change:

```bash
make mutation
```

The `tg` skill has an eval suite under `evals/tg-skill` that runs each case with and without the skill through `claude plugin eval`, against a stub `tg` with canned data. Runs are paid Claude sessions and need the Claude Code Bash sandbox (on Ubuntu: `bubblewrap`, `socat` and an AppArmor profile for `bwrap`). Run it after changing `SKILL.md`:

```bash
make skill-evals
```

After changing an endpoint or schema, regenerate the bundled contract with `.venv/bin/python scripts/export_openapi.py`. Commit its diff together with command coverage, tests and skill/documentation changes. CI rejects stale schemas and uncovered API operations. Python 3.12 and 3.14 are tested.

`requirements.lock` supplies the same dependency constraints to local installs, Docker, CI and releases. To update dependencies intentionally, run `uv pip compile pyproject.toml cli/pyproject.toml --extra dev --universal --output-file requirements.lock`, reinstall, regenerate the schema if necessary and run the complete gate.

Run local real-account e2e tests:

```bash
export TELEGRAM_E2E_ENV_FILE=/absolute/path/to/.env
export E2E_CHAT_ID=123
export E2E_TEXT_MESSAGE_ID=456
export E2E_MEDIA_MESSAGE_ID=789
make test-e2e
```

For the Bot path, additionally set `TELEGRAM_BOT_E2E=1` and `E2E_BOT_MESSAGE_ID` to an already observed message in the selected private chat, using an explicitly configured `primary` environment. These tests never send messages. Stop the deployed instance before running local e2e against its session/token; never create a second session owner or poller.

Install the git hook:

```bash
make pre-commit-install
```

The pre-commit hook runs `scripts/check.py`, including the configured 80% API coverage threshold. Real-account tests remain opt-in.

## Releases

A successful CI run for a push to `main` triggers the Release workflow. It selects the next minor version from published/tagged versions (`x.(y+1).0`), builds the API and CLI from the same commit and publishes wheels, source distributions, checksums and the installer to GitHub Releases. The workflow also supports **Run workflow → version** for an explicit higher `X.Y.Z` version on `main`. Validation runs for automatic and manual releases. Version stamps are applied only to the build checkout, avoiding release commit loops. Re-running an already published commit is a no-op; interrupted draft releases can resume.

## Ubuntu Deployment Notes

- Copy `.env` to the server and keep it out of version control.
- Run the auth profile once to create the persisted session volume.
- Keep the named Docker volume or bind-mount `/data/telegram` so restarts do not require re-authentication.
- Upgrade with `git pull --ff-only && GIT_REVISION=$(git rev-parse HEAD) docker compose up -d --build`, then confirm the running container's `org.opencontainers.image.revision` label matches that commit: `docker compose up` keeps an existing container when no image change reaches it.
- Builds use the default bridge network and need working DNS there. If `pip install` fails with `Temporary failure in name resolution` while running containers resolve fine, the host's resolver probably lists IPv6 servers first: glibc uses only three nameservers and build containers have no IPv6. Set IPv4 servers in `"dns"` in `/etc/docker/daemon.json` and restart Docker.
