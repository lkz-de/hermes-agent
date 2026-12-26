#!/usr/bin/env bash
# Resolver: Claude Code, headless. Edits files and runs ./.nk/test; no network tools, no other shell commands.
exec claude -p --model "${NK_MODEL:-claude-sonnet-5-6}" --max-budget-usd "${NK_BUDGET_USD:-3}" \
  --output-format json --no-session-persistence --setting-sources "" --strict-mcp-config --permission-mode dontAsk \
  --tools "Read,Edit,Write,Grep,Glob,Bash" \
  --allowedTools "Read,Edit(./**),Write(./**),Grep,Glob,Bash(./.nk/test:*),Bash(git show:*),Bash(git diff:*),Bash(git log:*),Bash(git grep:*),Bash(git blame:*)"
