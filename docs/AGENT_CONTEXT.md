# Maintainer context

- Do not add automatic retries above Telethon's own `flood_sleep_threshold`. Telethon remembers flood deadlines per request type only in memory, so restarts forget them.
- Downstream Compose stacks join the external network `telegram-proxy-api_default` and call `http://telegram-proxy:4040`, so renaming the checkout directory, Compose project, service or default port breaks them.
