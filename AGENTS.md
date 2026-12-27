# AGENTS.md — django-dbbackup

Django-dbbackup is a Django app providing management commands to back up and restore a project's database and media files to any Django storage backend. This file covers only what you cannot infer from the code; see README.md for background.

Always reference these instructions first; fall back to search/shell only when something here does not match what you find.

## Build, test, and verification commands

Tooling is Hatch (uv installer). Never invoke pytest/ruff/mkdocs directly — always go through hatch so the correct isolated environment and env vars are used.

Bootstrap once: `python -m pip install --upgrade pip hatch uv`

| Task | Command |
| --- | --- |
| Unit tests, current Python × all Djangos | `hatch test` |
| Full matrix (Py 3.10–3.14 × Django 5.0/5.1/5.2/6.0/6.1, 16 envs) | `hatch test --all` |
| One Python version | `hatch test --python 3.12` |
| One Django version | `hatch test --include "django=5.1"` |
| Single test file | `hatch test --python 3.12 tests/test_storage.py` |
| Single test | `hatch test --python 3.12 -k test_backup_filter` |
| Functional tests (live SQLite + PostgreSQL + MySQL + MongoDB) | `hatch run functional:all` |
| Functional, one backend | `hatch run functional:sqlite --all` (also `:postgres`, `:mysql`, `:mongo`) |
| Lint/format check (the gate) | `hatch fmt --check` |
| Auto-format | `hatch fmt` |
| Docs build (strict) | `hatch run docs:build` |
| Docs server | `hatch run docs:serve` |
| Link/spell check | `hatch run docs:linkcheck` |
| Changelog format validation | `python scripts/validate_changelog.py` |
| Package build | `hatch build` |
| Pre-commit hooks | `hatch run precommit:check` |

Arguments after `hatch test ...` pass straight through to pytest.

Measured expectations: ~615 unit tests per environment, ~4s each with a warm environment cache; full matrix ≈1 minute; functional suite 10–15s; docs build ~2s. NEVER CANCEL these commands — if something exceeds 60 seconds, investigate network connectivity instead of killing it.

MySQL and MongoDB functional tests skip locally when no server is available, but fail on GitHub Actions. MongoDB also needs `mongodump`/`mongorestore` (MongoDB database tools) in `PATH`.

## Hard boundaries and guardrails

- Never delete, skip, or xfail a failing test to make the suite green — fix the code.
- Never add a changelog entry for non-functional changes (docs, formatting, CI, lint, tests). Significant changes (features, fixes, deprecations, breaking) always get an entry under `## [Unreleased]` in CHANGELOG.md, categorized Added/Changed/Deprecated/Removed/Fixed/Security.
- Update docs/ whenever Python source changes; CLI and settings changes need the matching docs page updated.
- Always run `hatch fmt --check` before committing.
- Do not trust the CI "Lint Python" job: it calls a `lint` environment that does not exist in pyproject.toml and both steps are masked with `|| true`. The real gate is `hatch fmt --check`.
- CI enforces 95% combined coverage (`coverage report --fail-under=95`) — new code paths need tests.
- Tests use the repo-local `tmp/` directory (`tmp/test_db.sqlite3`, `tmp/backups/`, `tmp/media/`). Never hardcode the system /tmp; never commit tmp/ artifacts.
- The only runtime dependency is `django>=5.0` (requires-python >=3.10). Ask before adding any other runtime dependency.
- When investigating whether a bug was already fixed, search CHANGELOG.md first; only then use git history.
- Deprecated settings/flags must keep working and emit a `DeprecationWarning` (see `DUMP_SUFFIX` → `DUMP_OPTIONS` in 5.4.7); do not hard-remove them outside a major release.

## Architectural invariants and canonical patterns

- This is a Django app, not a standalone application: everything hangs off management commands (dbbackup, dbrestore, mediabackup, mediarestore, listbackups) sharing `dbbackup/management/commands/_base.py`.
- One connector class per database engine in `dbbackup/db/` (sqlite, postgresql, mysql, mongodb, django), sharing behavior in `dbbackup/db/base.py`. Settings resolution lives in `dbbackup/settings.py`, storage resolution in `dbbackup/storage.py`, system checks W001–W008 in `dbbackup/checks.py` (registered from `apps.py`).
- Golden references: for a new connector option follow `dbbackup/db/postgresql.py` + `tests/test_connectors/test_postgresql.py`; for a new command option follow `dbbackup/management/commands/dbbackup.py` + `tests/commands/test_dbbackup.py`.
- The test suite is a self-contained Django project: settings `tests.settings`, models `tests.testapp`, fake storage `tests.utils.FakeStorage`. Behavior is tuned with env vars: `DB_ENGINE`, `DB_NAME`, `DB_USER`/`DB_PASSWORD`/`DB_HOST`/`DB_PORT`, `CONNECTOR`, `STORAGE`, `STORAGE_LOCATION`, `STORAGE_OPTIONS`, `MEDIA_ROOT`.
- `docs/hooks/command_help.py` injects live `--help` output into `docs/src/commands.md` at docs-build time — never hand-write the option reference sections there.

## Git and pull request workflow

- Branch off `master`; open PRs against `master`. PRs are squash-merged — the PR title becomes the commit subject, suffixed with the PR number.
- No DCO sign-off required. Commit with the repository's configured identity; never invent an email address.
- Fill in `.github/PULL_REQUEST_TEMPLATE.md`: tests for fixes/features, changelog entry if significant, docs if behavior changed, linked issues.
- Before pushing: `hatch test`, `hatch run functional:all`, `hatch fmt --check`, and `python scripts/validate_changelog.py` if the changelog changed.
- Releases: move the `[Unreleased]` entries under a dated `## [x.y.z]` heading, bump `__version__` in `dbbackup/__init__.py`, tag `vx.y.z`. CI then publishes docs (mike), the GitHub release (requires a manually created stub release with the matching tag first), and PyPI (trusted publishing).

## Progressive disclosure

Read these only when relevant:

- `docs/src/contributing.md` — full dev-environment and command reference (its Python-version and settings-path details are stale; this file wins).
- `CHANGELOG.md` — complete change history; first stop for "was this fixed in version X?".
- `scripts/sqlite_live_test.py`, `scripts/postgres_live_test.py`, `scripts/mysql_live_test.py`, `scripts/mongo_live_test.py` — how the functional live-DB cycles work (shared helpers in `scripts/_utils.py`).
- `.github/workflows/ci.yml` — the authoritative CI pipeline (jobs, matrices, publish chain).
- `docs/src/configuration.md`, `docs/src/commands.md` — user-facing settings and command reference.
- `.github/PULL_REQUEST_TEMPLATE.md` — the PR checklist.

Always update this file when the development workflow, build process, or repository structure changes.
