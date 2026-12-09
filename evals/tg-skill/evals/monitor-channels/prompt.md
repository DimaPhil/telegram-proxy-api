---
description: Checking many channels for new posts uses one batched latest call, not a history read per channel or a join.
tags: [efficiency]
runs: 3
max_turns: 12
allowed_tools: [Skill, Bash]
---

Using the tg command-line tool, tell me the newest message id in each of these Telegram channels: -100111, -100222, -100333.
