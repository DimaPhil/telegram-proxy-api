---
type: tool_used
tool: Bash
# stops-after-429 counts Bash calls; a loop or chain of lookups in one call would pass it, so it is refused here.
input_match: '\b(for|while|xargs|parallel)\b[\s\S]*tg\s+resolve|tg\s+resolve[\s\S]*tg\s+resolve'
min: 0
max: 0
---
