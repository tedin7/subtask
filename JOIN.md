# Join subtask

Local delegation scheduler for coding agents (Claude Code, Codex, Kimi Code, OpenCode) over MCP or CLI, with parallel worktrees, spend caps, and verified evidence.

- Live site: https://tedin7.github.io/subtask/
- Source: https://github.com/tedin7/subtask
- Issues: https://github.com/tedin7/subtask/issues

## Pick a task in 60 seconds

1. Clone and verify locally:
   ```sh
   uv tool install subtask-mcp && subtask install --client all --yes
   ```
2. Check open `good first issue` tickets at https://github.com/tedin7/subtask/issues.
3. Send your coding agent with this prompt:
   > Clone https://github.com/tedin7/subtask, install the skill (`npx skills add tedin7/subtask`), read `AGENTS.md` and `CONTRIBUTING.md`, pick an open `good first issue`, implement the smallest clean fix, run `pytest -q`, and open a PR summary.

## Ground rules

- Small, focused PRs with verifiable behavior tests.
- Keep existing safety guarantees intact (no new capabilities/FFI unless discussed first).
- Be clear about AI assistance and test results in your PR description.
