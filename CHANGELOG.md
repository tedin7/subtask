# Changelog

## Unreleased

### Fixed
- `gc` frees jobs whose folder lost `.git` when it only holds collected reports and caches, and counts `.hypothesis` as a regenerable cache; `cleanup` says the folder stays (F-22727).
- `result` says how many lines the summary leaves out and how to read them (`--full`); `inspect` says when it cuts long lines and redacts secrets before cutting them (F-21883).
- Engine output reaches `output-N.jsonl` line by line while the job runs, so live readers see it and a killed runner keeps it (F-22037).

### Changed
- Review jobs get the branch diff (upstream...base, whole functions) and few-step rules in the brief: the
  same DeepSeek review went from 14 minutes and 34 steps to 7 minutes and 20 steps.

### Added
- `subtask gc --branches [--apply]` deletes local `subtask/st-*` branches already contained in the remote default branch (origin/HEAD), in every repo the jobs used. It keeps branches with a worktree, with a running job, or with own commits, logs each deleted sha to `gc-branches.log` (F-11589).

## 0.5.9

### Fixed
- Jev charges the full reservation when the token count is absurd, instead of counting it as zero cost (T-7452).
- `gc` no longer scans the disk (T-7466).
- Tests: OpenAI test isolated from the live-limits cache (T-7417); ruff ISC004 fixes in `bench/long.py` (F-4523).

## 0.5.8

### Fixed
- `gc` removes a worktree whose `.reports` holds a collection receipt: a regular file
  `.reports/.collected` (any content, e.g. time and destination) written by the collector after
  copying the reports. Only its modification time counts: the copy goes when the receipt is not
  older than the newest report file, or when `.reports` is empty. No receipt, an older receipt,
  a symlink or a sub-folder means the copy is kept (T-7359).
- GitHub release notes are taken from the matching CHANGELOG section and are no longer empty (T-7448).

## 0.5.7

### Fixed
- Garbage collection preserves worktrees with uncollected reports, including ignored reports.
- Jev distinguishes the input-token list-price estimate from the unknown invoiced cost.

## 0.5.6

### Fixed
- `cleanup` and `gc` keep a worktree that holds commits found nowhere else, and show Git errors
  instead of treating them as a clean tree (T-7022, T-6365, T-6302).
- A failed `git status` means unknown, not clean; untracked files made by the check itself are ignored.
- `gc` is read-only without `--apply`, skips `node_modules` and similar, and has a time limit.
- Jev with no known cost no longer counts against the monthly cap; Kimi effort follows supported values.
- Lint and format fixes (ruff format check now passes).

## 0.5.5

### Fixed
- OpenAI prices match the real bill (input 1.25, cached 0.05, output 5.00 $ per million):
  the old defaults booked about 6.7 times what OpenAI charged.

### Added
- The `openai` group limit reads the OpenAI cost report (month to date) with a read-only
  admin key in `openai-admin.key`, like the Anthropic cost report.

## 0.5.4

### Fixed
- A failed or crashed job pays the spend it measured, not the whole `max_usd`: `claude_api`
  marks spend only on an API reply (not the init message) and meters each reply at list price.
- `claude_api` errors carry the last lines of the CLI stderr.
- Automatic Jev runs only on jobs that finished with a passing verification; without one the
  deterministic wrapper makes every verdict "unproven", so the review only cost money.

### Added
- Ledger `correct` rows: fix a settled amount later without rewriting history.
- Group limits count the provider's bill (Anthropic cost report, cached) when it is higher
  than subtask's own books.

## 0.5.3

### Fixed
- Jev reviews settle at the list price of the billed input tokens ($0.042 per million,
  docs.typesafe.ai/models.md, `SUBTASK_JEV_INPUT_USD_M`) instead of the whole allowance; the
  allowance is still reserved first and charged only when usage is unknown.

## 0.5.2

### Fixed
- Each engine group now keeps its own monthly limit at reservation: a group can no longer
  spend the share of the others inside the summed cap.
- `openai` capacity shows the free share in percent.

## 0.5.1

### Added
- Engine `openai`: the OpenAI API through the Codex CLI with its own `CODEX_HOME`
  (`~/.codex-api`, API key login), default `gpt-6.1-terra` with high reasoning effort, paid in
  USD from token usage (prices via `SUBTASK_OPENAI_*_USD_M`), limit group `openai`.
- Engines `sonnet-api2`, `haiku-api2`, `opus-api2` on a second Claude Platform key
  (`ANTHROPIC_API_KEY_2` in the env file), limit group `claude-api2`.
- The router tries `sonnet-api2`, `opus-api2` and `openai` after the first Claude key.
- Opt-in advisory Jev delivery review through MCP and CLI, bound to the original request,
  criteria, candidate and recorded evidence. Offline preparation is the default; submissions
  use the existing monthly cap and retain unknown invoice costs.

### Fixed
- Codex delegation guidance keeps a blocking wait open and reports each completion, instead
  of sleeping between status checks. Cursor waits have a 60-second budget on both servers.
- Jev review runs outside the FastMCP event loop so it does not block wait or stop requests.

## 0.5.0 - 2026-10-24

### Removed
- The `step` MCP tool and its independent narrator: `narrate.py`, `stephook.py`, the `subtask step`/`steps`
  CLI commands and the automatic `narrate-hook` announcements are gone. The published tool list and the
  server instructions no longer mention `step`. This is a breaking change for clients that called it.

## 0.4.5 - 2026-10-19

### Fixed
- The Claude Code and Codex plugins run an installed `subtask-mcp` only when it is the pinned version
  (new `subtask-mcp --version`); otherwise they start the pinned one with uvx.

## 0.4.4 - 2026-10-19

### Changed
- The release workflow only builds and publishes; tests and lint run before the tag is pushed.

## 0.4.3 - 2026-10-19

### Fixed
- Lint and format pass again, so the release build runs; 0.4.0 to 0.4.2 never reached PyPI.

## 0.4.2 - 2026-10-19

### Added
- MCP `instructions` are a short playbook: context_refs instead of pasted text, worktree plus verify
  plus invariants for writes, symbol_scope, diff before apply, and which tool fits which job.
- Tool descriptions explain every 0.4 parameter; the skill has recipes for each 0.4 workflow.
- `subtask install-skill [--dest DIR] [--client NAME]` copies or updates only SKILL.md.

### Fixed
- `wait(mode="first_success")` also stops a group job that started while it was looking.

## 0.4.1 - 2026-10-19

### Fixed
- The OpenCode plugin test is skipped where bun is missing; 0.4.0 never reached PyPI because of it.

## 0.4.0 - 2026-10-18

### Added
- `invariants` (`no_test_deletion`, `no_suppression`, on by default), `allowed_paths` and `symbol_scope` on
  `start`: checked before `verify`; a violation fails the check with its reason.
- `integrate` merges edits of several `symbol_scope` jobs to one Python file by top-level symbol.
- `oracle_cmd`: the same command on base and result, compared for output and time.
- `bisect` tool: K-ary parallel bisect in temporary worktrees, optional `auto_fix` job.
- `foreach` fan-out (from `.subtask/fanout.json`, max 8) and `after="any"` in groups.
- `consensus` tool: blind rounds on 2-4 engines, then one synthesis job.
- `subtask board` and the OpenCode plugin show invariant violations, reverted files, oracle speedup,
  bisect rounds, foreach copies and consensus groups.

## 0.3.1 - 2026-10-17

### Fixed
- Breaker tests already in the worktree on a retry count as applied; results carry `cost_usd` and
  `budget_remaining_usd`; `engine_stats.json` now steers the automatic engine choice per repository.

## 0.3.0 - 2026-10-17

### Added
- `wait(mode="all"|"any"|"first_success")`: `first_success` returns the first job that is done and passed
  `verify`, and stops the others. `any=True` still works.
- Stall watchdog: a running job with no event for `SUBTASK_STALL_S` (600 s) or `stall_timeout`, or with the
  same error three times, is shown `STALLED` and ends `wait`. Nothing is killed.
- `steer(id, hint|abort|retry, instruction)` and `inspect(id, tail, grep)` tools.
- `isolation="worktree"` with per-job `SUBTASK_PORT`, `SUBTASK_ID`, `TMPDIR`; `files_modified` and `diff_stat`.
- `max_retries` with rollback to the best attempt; `adversarial=True` (Builder + Breaker).
- `integrate(ids, diff|apply|discard, auto_resolve)`.
- `context_refs`, `auto_repomap`; DAG groups with `depends_on`; blackboard notes; `tier` and budget degradation
  past 75% of the cap; `engine_stats.json`.
- `map_reduce` tool; repository engrams (cap 50, LRU).
- `subtask board`; the OpenCode plugin writes it to `opencode-board.txt` (DAG queue, verify retries, rollback,
  jobs rejoined after a restart, budget).

## 0.2.11 - 2026-10-14

### Fixed
- Claude Code folds MCP results, so a `step` announcement the agent did not copy was never seen. The plugin's
  PostToolUse hook now shows it in the chat (verified live), still without sending anything to the agent.

## 0.2.10 - 2026-10-14

### Fixed
- Automatic step announcements said the user's request was missing when it sat before 400 KB of tool output
  (seen live); the whole transcript is now streamed line by line (83 ms on a very large session).

## 0.2.9 - 2026-10-14

### Added
- Automatic step announcements: `subtask narrate-hook`, wired as a PreToolUse hook in the Claude Code
  plugin. Before a file change or a commit it reads the user's request, the agent's recent actions and
  the exact change from the session, has Haiku explain them, and shows the text only to the user
  (verified live: the agent cannot see it, so it costs the agent no turn and no token). At most once per
  20 minutes per repository (`SUBTASK_STEP_EVERY_MIN`); never blocks a change.
- Skill and server instructions carry the measured rule: delegate long work to cheap engines.

## 0.2.8 - 2026-10-14

### Fixed
- A long `wait` counted one round trip per second of polling; now one tool call counts once.

### Added
- Live adapter suite `pytest -m live` (one tiny real job per engine, capped at 0.20 USD); the manual
  `contract` workflow runs it on the API engine with the `ANTHROPIC_API_KEY` secret.
- Portable Codex plugin manifest (root `plugin.json` + `mcp.json`), `.codex-plugin/` kept as fallback.
- Live benchmark: rerun on 0.2.7 and three hard tasks (docs/benchmark.md).

## 0.2.7 - 2026-10-14

### Fixed
- Jobs failed with `UnicodeDecodeError` when the progress log's 4096-byte tail started inside a multi-byte character
  (accents, `…`). The tail is read as bytes, the cut line is skipped, and a progress write can no longer fail a job.

## 0.2.6 - 2026-10-14

Same content as 0.2.5, which never reached PyPI: its release stopped on a timing test too strict for CI runners (now relative).

## 0.2.5 - 2026-10-14 (not published)

### Fixed
- A paid job started by an older server (no reservation) is now booked by the worker, so its spend counts against the cap.

## 0.2.4 - 2026-10-14

### Changed
- Claude Code: `subtask install --client claude` installs the plugin (server, skill, timing hook) and removes the older
  `claude mcp add` entry and skill copy, so the server is registered once. `--no-plugin` keeps the old route.
- Plugin launcher: the installed `subtask-mcp` when present, otherwise `uvx --from subtask-mcp==X` from PyPI.
- Releases publish themselves from a tag: PyPI via Trusted Publishing, GitHub release, MCP Registry via OIDC.

### Fixed
- OpenCode 2 plugin API (default `{id, setup}`), verified loaded in 2.0.28.

## 0.2.3 - 2026-10-14

### Added
- Published on PyPI as `subtask-mcp`; `mcp-name` for the MCP Registry.

## 0.2.2 - 2026-10-14

### Fixed
- macOS: process start times read with `ps` (liveness was always unknown).
- `policy=isolated` checks that bubblewrap can really create namespaces; refused otherwise.
- OpenCode: `opencode.jsonc` is read; a config with comments is never rewritten.
- CI collects only `tests/`.

## 0.2.1 - 2026-10-14

### Fixed
- `subtask install` failed when the client's skill folder was a symlink (e.g. a broken link to an old checkout); the link is now replaced by a folder, its target untouched.

## 0.2.0 - 2026-10-14

### Added
- Engine adapters (one module per engine), probing, plugin engines via the `subtask.engines` entry point; `opencode-go` engine.
- Explainable router: admissibility filters, then an explicit utility; `routing explain|calibrate`; legacy mode kept.
- Capacity with unit, source, freshness and confidence; quota exhaustion remembered until reset.
- Evidence envelope (`result(evidence=True)`) and `verify=` checks run by subtask itself.
- Progress notifications during `wait`, `stop`, `start_many`; `wait(since=cursor)` fallback; cancellation.
- Local telemetry, `roi`, `gc`, `du`, `doctor`, `watch`; demo engine (`SUBTASK_DEMO=1`).
- `subtask install|uninstall|doctor --client claude|codex|kimi|opencode|all`; Claude and Codex plugins and marketplaces.
- Benchmark corpus (24 validated tasks) and harness; first live mini run.

### Changed
- MCP: dual-era server (2026-07-28 stateless with discovery and caching hints, plus initialize up to 2025-11-25).
- Global admission across processes; money reserved together with the slot before any work; ledger v2 in monthly files.
- Distribution renamed `subtask-mcp`; one version for package, CLI and MCP.
- Server instructions teach one `start_many` then one `wait`.

### Fixed
- `step.title` missing from the published schema.
- Kimi 2.1 jobs failed (`-p` with `--auto`).
- MAX_RUNNING could be exceeded by concurrent callers; 15 defects found by an independent review (slots, money, stop, recovery).

### Security
- Codex writes in its `workspace-write` sandbox by default (no more bypass unless `policy=worktree`).
- `policy=isolated` (bubblewrap) and `untrusted`; minimal worker environment; general secret redaction.

## 0.1.0

- Initial release.
