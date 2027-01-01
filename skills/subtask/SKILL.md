---
name: subtask
description: Delegate 2+ independent or long/noisy tasks to background sub-agents using subtask MCP tools (`start_many`, `wait`, `result(evidence=True)`) with hard spend caps.
---

# subtask

Local delegation scheduler for coding agents (Claude Code, Codex, Kimi Code, OpenCode) over MCP or CLI, with parallel worktrees, spend caps, and verified evidence.

Install:
```sh
uv tool install subtask-mcp && subtask install --client all --yes
```

Verify:
```sh
pytest -q
```

## When to use
- 2+ independent tasks can run in parallel (`start_many` + single `wait`).
- Long, noisy work (broad audit, multi-file refactor, test-and-fix loop) where the caller only needs a concise summary.
- High-stakes changes needing an independent reviewer.

## Do NOT delegate
- Small edits that take less context to do directly than to delegate.

## Key rules
- Never run `pip install subtask` (unrelated PyPI package) — always install `subtask-mcp`.
- Never pass API keys in chat, argv, or tool arguments; use `subtask jev setup` or `~/.config/subtask/env` (chmod 600).
- Distinguish observed `evidence=True` verification from worker claims.

