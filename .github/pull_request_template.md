<!-- markdownlint-disable-file MD041 -->

## What changed

<!-- One or two sentences on the change and why. Link the issue if there is one. -->

## How it was tested

<!-- Tests added or updated, and any manual checks. Tests use fixtures, never real media. -->

## iPod tested on

<!-- For changes to clickwheel/ipod/ or the sync path: model, generation and firmware, and what you checked on the device. Delete this section otherwise. -->

## Checklist

- [ ] The PR title follows Conventional Commits (`fix: ...`, `feat: ...`)
- [ ] `make lint`, `make typecheck` and `make test` pass
- [ ] Docs in `docs-mintlify/` are updated if behavior changed, and `make docs-reference` was run if a CLI command or MCP tool changed
- [ ] No library files are moved or renamed, and FLAC never goes to the iPod directly
