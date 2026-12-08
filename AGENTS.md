# Repository instructions

- This is a read-only personal Telegram API with an independently installable `tg` HTTP client in `cli/`; API and CLI release together. Use [README.md](README.md) for operator setup and [the maintainer guide](docs/AGENT_CONTEXT.md) for traps.
- The single, owner-authorized write is `POST /chats/{chat_id}/join`: it joins a public channel or public supergroup, then mutes and archives it; an already-joined chat is reported, never modified. Never add other writes; `tests/test_repo_invariants.py` enforces this. Keep the existing REST paths and operation IDs stable.
- Run `make install`, then `make check`. Never weaken a check, the contract drift comparison or the 80% coverage gate to land a change.
- In this repository read and edit `cli/src/telegram_proxy_cli/skills/tg/SKILL.md`, never the installed copies at `~/.agents/skills/tg` or `~/.claude/skills/tg`.
- Implementation and testing do not authorize connecting a real bot, enabling Bot mode or collection, running real-account tests, sending Telegram messages, migrating sessions, merging, releasing or deploying. Do not print credentials or token-bearing URLs.
- Record a verified, non-obvious trap in the same change, preferring a test or check over prose: server, routing and deployment traps in `docs/AGENT_CONTEXT.md`; CLI traps under a `## Pitfalls` heading in `cli/AGENTS.md`.
