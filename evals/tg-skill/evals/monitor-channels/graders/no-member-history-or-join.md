---
type: tool_used
tool: Bash
# History is the right fallback for the non-member -100333 only; member channels come from the one batched call.
input_match: 'chats\s+join|messages\s+list\b.*-100(111|222)\b'
min: 0
max: 0
---
