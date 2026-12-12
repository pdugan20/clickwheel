# Contributing

## Setup

Install [uv](https://docs.astral.sh/uv/) first (`brew install uv` or the
[standalone installer](https://docs.astral.sh/uv/getting-started/installation/)),
then:

```bash
git clone https://github.com/pdugan20/clickwheel.git
cd clickwheel
make dev
```

This runs `uv sync` (dev + mcp extras) and sets up pre-commit hooks. Run tools
via `uv run …` (e.g. `uv run pytest`), or use the `make` targets.

## Project rules

clickwheel works on real music libraries and iPods, so a few rules apply to
every change. The full list is in [AGENTS.md](AGENTS.md).

- Never move or rename files in the music library. Plex and other tools read
  the same files, so metadata changes are written in place.
- `clickwheel scan` only reads files and writes to the SQLite index.
- FLAC never goes to the iPod directly, because stock firmware can't play it.
  The only supported route is `clickwheel convert`, which writes MP3 copies
  outside the library.
- CLI output goes through the helpers in `clickwheel/output.py`. A pre-commit
  hook blocks direct `console.print()` calls.
- New library or iPod behavior goes in `clickwheel/actions.py` first. CLI
  commands and MCP tools are thin wrappers around it.
- `clickwheel/ipod/` is vendored code. Change it only to fix a bug in the iPod
  database writer.
- Tests use fixtures and stubs, never real media or a real iPod.

## Optional extras

The base install covers the core commands. Other features need extras:
`artwork` (Pillow, numpy), `plex` (plexapi), `mcp` and `applemusic`.
`make dev` and CI install only `dev` and `mcp`, so:

- Code that runs from a base install must not import a package that only an
  extra provides. Import it inside the function that needs it, on a path that
  only runs when the feature is in use.
- Tests for code that needs `artwork`, `plex` or `applemusic` must stub the
  package (see the `_plexapi_stub` fixture in `tests/test_plex.py`), or they
  fail in CI.

## Running Tests

```bash
make test
```

Tests run with coverage reporting. The minimum threshold is 60% (excluding vendored `clickwheel/ipod/`).

## Changes that touch the iPod

CI can't run against a real iPod. For changes to `clickwheel/ipod/` or the
sync path, say in the pull request which iPod model, generation and firmware
you tested on, and what you checked on the device (for example, that tracks
play and artwork shows). Models differ, especially in how they store artwork.

## Linting and Formatting

```bash
make lint                            # check only
make format                          # auto-fix
make check-all                       # lint + test + shellcheck + shfmt
```

## Commit Messages

This project uses [Conventional Commits](https://www.conventionalcommits.org/).
Commitlint enforces this via a pre-commit hook.

### Format

```text
<type>: <description>
```

### Types

- **feat** — new feature or command
- **fix** — bug fix
- **perf** — performance improvement
- **docs** — documentation changes
- **chore** — maintenance, dependencies, CI
- **ci** — CI workflow changes
- **build** — packaging and build changes
- **refactor** — code changes that don't add features or fix bugs
- **revert** — reverts an earlier commit
- **test** — adding or updating tests
- **style** — formatting, linting fixes

### Examples

```text
feat: add scrobble command for Last.fm play tracking
fix: correct playlist artist grouping in SQL query
docs: update README install instructions for pipx
chore: add pytest CI job for ubuntu and macos
test: add unit tests for scrobble dedup logic
```

### Rules

- Use lowercase for the subject line
- Keep the header under 100 characters
- No period at the end of the subject

## Pull Requests

- Pull requests are squash-merged, and the PR title becomes the commit message
  and changelog entry, so it must follow the commit format above. CI checks it.
- Leave **Allow edits by maintainers** on, so a maintainer can push small fixes
  to your branch.
- CI on a first-time contributor's pull request waits for a maintainer to
  approve the run.
- Maintainers also run an automated Codex review. Fix or reply to each comment
  and resolve the thread, because open review threads block the merge.

## Documentation

The docs site (Mintlify) lives in `docs-mintlify/`. The **CLI** and **MCP tool**
reference pages are **generated from source** — never edit them by hand:

```bash
make docs-reference   # regenerate reference/cli.mdx + reference/mcp-tools.mdx
make docs             # live-preview (needs the Mintlify CLI: npm i -g mint)
make docs-links       # check for broken links
```

If you add/change a CLI command or MCP tool, run `make docs-reference` and
commit the result — CI ("Docs Reference Freshness") fails if the committed
reference has drifted from the code. See
[docs/projects/docs-site/](docs/projects/docs-site/) for the plan.

## Building

```bash
make build
```

## Releasing

See [docs/releasing.md](docs/releasing.md) for how versioning and releases work.

## Pre-push Checks

Run the full validation suite before pushing:

```bash
./scripts/pre-push-checks.sh
```

This checks lint, tests, shell scripts, and debug artifacts.
