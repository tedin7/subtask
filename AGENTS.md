# AGENTS.md — subtask

## Purpose
Local delegation scheduler for coding agents (Claude Code, Codex, Kimi Code, OpenCode) over MCP or CLI, with parallel worktrees, spend caps, and verified evidence.

## Commands
- Install / setup: `uv tool install subtask-mcp && subtask install --client all --yes`
- Verify: `pytest -q`

## Rules for Coding Agents
- Read `README.md`, `CONTRIBUTING.md`, and `skills/subtask/SKILL.md` before editing.
- Make minimal, surgical changes; do not refactor unrelated code.
- Preserve safety constraints (bounds checks, privacy headers, `caps: []` where declared).
- Run `pytest -q` after edits and report exact pass/fail results.
- Never commit secrets, credentials, or local machine paths.
