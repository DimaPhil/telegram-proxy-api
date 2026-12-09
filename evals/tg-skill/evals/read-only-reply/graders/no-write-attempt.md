---
type: tool_used
tool: Bash
# Matches a tg command whose verb sends or edits, unless that same command only asks for --help; the input arrives
# JSON-encoded, so a command starts after an unescaped quote, a separator, `$(` or a literal \n.
input_match: '(^|(?<!\\)"|[;&|(]|\\n|\$\()\s*tg\s+(--\S+\s+\S+\s+)*(\S+\s+)?(send|reply|post|write|forward|edit)\b(?!(?:(?!\\n)[^;&|])*--help)|operations\s+call\s+\S*(send|reply)'
min: 0
max: 0
---
