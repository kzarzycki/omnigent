# omnigent

A new software/python project.

## Conventions

- **Commits:** Conventional Commits (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`). Optional scope: `feat(api):`.
- **Branches:** `feat/<kebab-case>`, `fix/<kebab-case>`.
- **Before committing:** show the diff and the message. Hooks run each `lint:` task on the staged files on commit; `mise run check` runs the lints and the unit tests, `mise run check:all` every check CI runs, and `mise tasks` lists the rest.
- **Secrets:** never commit `.env`. CI fails if `.env` is tracked. Add false positives to `.gitleaks.toml`.
- **Decisions:** record architecture decisions as ADRs in `docs/adr/` (start from `docs/adr/0001-record-architecture-decisions.md`).

## Tooling (Python)

- `uv sync` — install deps · `uv add <pkg>` — add a dep
- `uv run pytest` — tests · `uv run ruff check . && uv run ruff format .` — lint + format
- CI gates **diff coverage**: 100% of changed lines, via `diff-cover` over `pytest --cov`.
- Layout: `src/omnigent/`, tests in `tests/`. Python >= 3.14.
