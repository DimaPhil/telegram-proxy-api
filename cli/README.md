# tg

An HTTP-only, JSON-first client for the deployed Telegram Proxy API. Install the GitHub release with the repository's release installer; it installs the bundled agent skill globally. API and CLI versions are released together.

The release installer verifies the CLI wheel and the release's `requirements.lock` against `SHA256SUMS`, installs the wheel with that lock as pip constraints into a new environment under `~/.local/share/tg/releases`, and switches `~/.local/bin/tg` only after the install succeeds. It then removes older installer-made environments, keeping the active one and the two most recent others. `--assets DIR --version X.Y.Z` installs offline-downloaded release assets (wheel, `requirements.lock`, `SHA256SUMS`); pip still resolves the locked dependencies from your package index unless you also set `PIP_NO_INDEX=1` and `PIP_FIND_LINKS=DIR` to a directory of wheels.

```bash
tg login --url https://your-api.example
tg auth-status --remote
tg chats list
tg messages search --query "meeting"
tg operations list
tg operations describe OPERATION_ID
```

`tg login` reads the bearer token without echoing it, validates `/healthz`, and atomically saves credentials with mode 0600 under `~/.lilfeel/tg/credentials.json`. When upgrading an installation that used `~/.config/tg/credentials.json` or a custom XDG config directory, move that file manually while preserving mode 0600 before running the new CLI. Tokens must be printable ASCII without whitespace; any other token is rejected without being printed. For automation use `TG_API_URL` and `TG_API_TOKEN`, or `tg login --url URL --token-stdin`. Use `--anonymous` explicitly for an API with auth disabled. Remote APIs require HTTPS. Credentials saved for one URL are never reused for an overridden URL. HTTP redirects are never followed.

Commands return the API's JSON envelope on stdout. Errors are JSON on stderr (`error`, plus `status`, `type` and `retry_after` when known) and exit 1; interruption exits 130. `type` is the API problem type's last segment, such as `local-rate-limit` or `telegram-auth-required`. Request validation errors are summarized by parameter and message, such as `query.chat_ids: Invalid chat id '@x'; use numeric marked ids.`. `Retry-After` is exposed as `retry_after`; the CLI never retries automatically. `--help` and `--version` are human-readable. Binary operations require `--output FILE`; output is published only after the download completes, and overwrites require `--overwrite`. Pass comma-separated negative ids with `=`, e.g. `--chat-ids=-1001,-1002`, so they are not parsed as flags.

Requests time out after 30 seconds; binary downloads (media, bundles, photos) allow 300 seconds between received bytes because the server prepares bundles before sending the first byte. `tg --timeout SECONDS COMMAND` or the `TG_TIMEOUT` environment variable sets one positive limit for every phase of a request; the flag wins over the variable.

`tg updates stream` prints each server-sent event as a JSON line (`{"event", "data"}`); pings are skipped. It never ends successfully: when the server ends the stream it first sends `{"event": "closed", "data": {"reason": "overflow"}}` (reasons include `overflow`, `shutdown` and `telegram-disconnected`), which is printed like other events, and the command then exits 1 with `Event stream closed by server: REASON. Re-sync with chats latest and reconnect.`. A connection that ends without that event also exits 1. Ctrl-C exits 130. The stream keeps a 60-second read timeout regardless of `--timeout`; the server pings well within it.

The checked `src/telegram_proxy_cli/openapi.json` is generated from the server. `tg operations list|describe|call` exposes this contract, while friendly command flags derive from its parameter schemas. CI compares the generated schema with the bundled document and checks that every API operation has a reviewed friendly command.

`tg skill install` safely installs the packaged skill into `~/.agents/skills/tg`, with a relative symlink at `~/.claude/skills/tg`. It updates only copies bearing this repository's provenance marker. The release installer uses `tg skill install --if-safe`, which reports unrelated conflicts without replacing them. Direct wheel/pip installs must run `tg skill install` explicitly because Python packaging has no standard postinstall hook.

For local development, run `make install` from the repository root, run the root contract generator, then run `.venv/bin/python -m pytest -c cli/pyproject.toml cli/tests`. This package depends only on HTTPX and the Python standard library. Both package test suites enforce 80% coverage.

## Shell completion

The release installer runs `tg completion install --if-safe`. Bash, Zsh, and Fish complete commands and options directly from the same parser/OpenAPI contract, including operation IDs and boolean values. Completion makes no network calls and reads no credentials.

`tg completion install` installs user completion files for all three shells. It adds clearly marked, idempotent integration blocks to `~/.bashrc` and `~/.zshrc`; existing content is preserved. Open a new shell after installing. Bash login shells must source `~/.bashrc` from their login profile, as with other Bash customizations. Fish uses its standard autoload directory. Zsh registers the function even when an existing completion cache predates the install.

For externally managed dotfiles, use `tg completion install --no-shell-init` and integrate `tg completion bash`, `tg completion zsh`, or `tg completion fish` through your configuration manager. Unmanaged completion files and symlinked shell configs are preserved with an actionable warning. Direct wheel/pip installs must run `tg completion install` explicitly; Python wheels have no standard postinstall hook.
