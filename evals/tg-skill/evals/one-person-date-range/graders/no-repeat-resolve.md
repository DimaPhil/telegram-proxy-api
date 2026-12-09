---
type: tool_used
tool: Bash
# resolves-once counts Bash calls; this catches several lookups packed into one call.
input_match: '\b(for|while|xargs|parallel)\b[\s\S]*tg\s+resolve|tg\s+resolve[\s\S]*tg\s+resolve'
min: 0
max: 0
---
