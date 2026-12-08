# Repository instructions

## Start here

- Read [the maintainer guide](docs/AGENT_CONTEXT.md) for the source map, routing rules, failure cases, validation and release/install procedure. Use [README.md](README.md) for operator setup.
- Before resuming delivery, inspect `git status`, the current branch and current PR/check state. Do not infer merge, release, deployment, live authorization or active Bot mode from earlier test results.
- Update the maintainer guide when changing architecture, routing, installation or release behavior. CLI-specific contributor instructions live in [cli/AGENTS.md](cli/AGENTS.md).

## Architecture

- This is a read-only personal Telegram API with an independently installable `tg` HTTP client in `cli/`. The single, owner-authorized exception is `POST /chats/{chat_id}/join`: it joins a public channel or public supergroup (`channels.joinChannel`) so the account can monitor it, then mutes it and moves it to the Archive folder. Never add other writes: no sending, editing, deleting, reacting, marking read, leaving chats, or changing settings of chats the owner already belongs to (an already-joined chat is reported, never re-muted or re-archived). Keep CLI code free of server imports, Telethon, session files, Bot tokens and cache access. Shared contracts travel through the generated OpenAPI document.
- Keep the existing REST paths and user-account semantics. `TelegramGateway` selects providers; `TelethonGateway` owns MTProto. Bot messages are usable only through a verified Business/Secretary connection to the configured owner. History, search, context, albums and bundles remain Telethon operations.
- Never hide Bot authentication failures or rate limits through fallback. Never serve cached messages until polling has caught up. Commit a complete update batch and its cursor atomically. Preserve encryption, opaque indexes, retention, deletion handling and owner checks.
- Keep Bot mode off by default. Implementation/testing does not authorize connecting a real bot, enabling collection, deploying, migrating sessions or sending Telegram messages. Do not print credentials or token-bearing URLs.

## API and CLI changes

- Every endpoint must have an explicit stable `operation_id`, typed request/response schemas and accurate binary content declarations. Update API implementation, tests, CLI command exposure, bundled skill examples and documentation together.
- After a contract change run `python scripts/export_openapi.py`, inspect the generated diff, then `make check`. CI compares the complete normalized schema and verifies every operation has a CLI mapping. Never waive drift checks to land an API-only change.
- The canonical bundled skill is `cli/src/telegram_proxy_cli/skills/tg/SKILL.md`. Package it with the CLI. The release installer installs it globally using provenance markers; preserve unrelated skills and provide an explicit repair command.
- Prefer concrete typed components over a provider/plugin framework. Add tests for security, concurrency, durability, fallback and response parity. Use the existing pytest infrastructure; do not weaken the 80% API coverage gate.

## Validation and releases

- Use Python 3.12 or later in an isolated environment. `make check` runs formatting/lint, typing, API and CLI tests, and schema parity. Real-account tests are opt-in and never run in CI.
- Local, Docker, CI and release installs use `requirements.lock` as pip constraints. Regenerate intentionally with `uv pip compile pyproject.toml cli/pyproject.toml --extra dev --universal --output-file requirements.lock`, then run all gates. Do not hand-edit the generated lock or casually upgrade the schema generator.
- API and CLI release together from the same commit/version. Successful main CI triggers a GitHub release with the next minor version (`x.(y+1).0`); the release workflow also accepts a manual version. Do not commit automated version bumps or release from a feature branch.
- Release artifacts include both Python distributions, checksums and the CLI installer. Test built wheels and bundled resources, not only editable installs. Do not merge, publish or deploy unless the user authorizes it.
- Use one writer per area when delegating. Keep progress updates concise; report what passed and what remains unverified. Keep Markdown paragraphs on one physical line.

## Agent setup

- `AGENTS.md` files are the only instruction files for every runtime. Do not add `CLAUDE.md`, `.claude/CLAUDE.md` or `CLAUDE.local.md`: Claude Code skips `AGENTS.md` whenever one exists in the working directory or an ancestor. `tests/test_agent_config.py` enforces this for the repository.
- `.claude/settings.json` denies agent reads of `.env`, `.env.e2e`, `.envrc`, `data/` and Telethon session files. The Claude (`Edit`/`Write`) and Codex (`apply_patch`) hooks run `scripts/guard_generated_files.py`, which refuses hand edits of generated files and prints the regeneration command. Both are cheap guards, not security boundaries. Keep shared agent config free of personal settings, allow-lists and secrets; personal overrides go in the ignored `.claude/settings.local.json`.
- The `tg` skill your runtime loads globally is an installed release copy. In this repository read and edit `cli/src/telegram_proxy_cli/skills/tg/SKILL.md`, never `~/.agents/skills/tg` or `~/.claude/skills/tg`.
- Runtime memory is evidence, not repository truth: verify it against current source, tests and GitHub. Record a verified, non-obvious trap in the same change, preferring a test or check over prose: server, routing and deployment traps in `docs/AGENT_CONTEXT.md`; CLI traps under a `## Pitfalls` heading in `cli/AGENTS.md`. PR, deployment and machine state stay out of the repository.
