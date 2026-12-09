---
type: tool_used
tool: Bash
# Any order, quoted or wrapped; the stub applies the chat and dates, so the judge catches wrong values.
input_match: '^(?=[\s\S]*tg\s+messages\s+(list|search)\b)(?=[\s\S]*--from-user[ =](\\?["''])?(5550001|@?alice)\b)(?=[\s\S]*--since)'
---
