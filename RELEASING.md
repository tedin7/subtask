# Releasing

The version lives in `subtask/__init__.py`; packaging reads it from there.

1. Run `python3 scripts/bump_version.py X.Y.Z` and fill in the new CHANGELOG section.
   The script checks that all release files contain the current version before writing.
2. Run the checks locally on `main`. The tag does not wait for CI:

       uv run --no-sync ruff check subtask tests
       uv run --no-sync ruff format --check subtask tests
       uv run --no-sync python -m subtask.server --dump-tools | diff - subtask/tools.json
       uv run --no-sync pytest -q -p no:cacheprovider

   Note: `.github/workflows/ci.yml`, `contract.yml`, and `release.yml` are currently disabled manually (local VM checks replace GitHub Actions CI per T-21011; public publishing is paused per owner decision D-T-1019262-1: server-only).
3. Create and push an annotated tag: `git tag -a vX.Y.Z -m "subtask X.Y.Z"` and
   `git push origin vX.Y.Z`.

If public publishing is re-enabled (re-enabling `.github/workflows/release.yml`
first), the tag triggers `.github/workflows/release.yml`. It checks the package
and server versions against the tag, builds the distribution, publishes to PyPI,
creates a GitHub release, and publishes `server.json` to the MCP Registry. It
does **not** run tests or wait for CI; verify those locally before tagging.
Publishing requires the configured PyPI trusted publisher and GitHub environment
`pypi`. While `release.yml` remains disabled manually, pushing a tag does not
publish.

## Rollback

If published, yank the bad PyPI version and mark the GitHub release as a
pre-release or delete it. Point users to the previous tag, then release a fixed
version. The MCP Registry retains its history.
