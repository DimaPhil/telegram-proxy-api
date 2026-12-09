# Maintainer context

- Do not add automatic retries above Telethon's own `flood_sleep_threshold`. Telethon remembers flood deadlines per request type only in memory, so restarts forget them.
- `ReadOnlyTelegramClient` refuses every Telethon request that is not a known read, including ones Telethon's helpers build internally. A read that is wrongly refused shows up as a 500 with `telethon_request_refused request=<namespace.Name>` in the log; add it to `READ_REQUESTS_NOT_NAMED_GET` in `rpc_policy.py` with its reason, never widen the join scope.
- Most mutants that survive `make mutation` are equivalent: SQL keyword case, exception message text, `json.dumps` options, and the Bot cache's write-only `owner_key` column. Kill a new survivor with a behavioural test, not by matching message strings.
- Downstream Compose stacks join the external network `telegram-proxy-api_default` and call `http://telegram-proxy:4040`, so renaming the checkout directory, Compose project, service or default port breaks them.
