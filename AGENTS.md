# Working on Koji

Koji turns documents into structured data. A schema names the fields a document
type has; a pipeline parses the document, finds where each field is, and reads
it. The goal is to read fields as well as a model reading the whole document
would, at a fraction of its cost: cheap, targeted methods first, and a model
only where they can't tell.

## Layout

| Path | What |
|---|---|
| `api/` | The API server (Hono, TypeScript). Extraction lives in `api/src/extract`, pipelines in `api/src/ingestion`, routes in `api/src/routes`. |
| `dashboard/` | The web app (Next.js). |
| `packages/db` | Postgres schema (Drizzle), migrations in `packages/db/drizzle`, row-level security in `drizzle/0001_rls.sql`. |
| `packages/score` | `@koji/score`: comparing an extracted value with the expected one. The Python CLI calls it too. |
| `packages/pipeline`, `packages/types`, `packages/ui`, `packages/api-spec` | Shared TypeScript. |
| `cli/` | The `koji` command (Python). |
| `services/parse`, `services/parse-modal` | The parse service (Python, docling), for Docker and for Modal. |
| `sdk/` | The Python SDK. |
| `tests/` | Python tests. |
| `docs/` | Public documentation. |

## Tests

```bash
pnpm install --frozen-lockfile
pnpm -r test                                    # every TypeScript package
pnpm --filter @koji/score build && pip install -e ".[dev]"
pytest -m "not slow"                            # Python
ruff check cli/ services/ tests/ && ruff format --check cli/ services/ tests/
```

Tests that need Postgres call `startTestDatabase()` from `@koji/db/test-database`,
which gives each test file its own migrated database. With
`KOJI_TEST_DATABASE_URL` set to a superuser connection it creates the database on
that server; without it, it starts a container through Testcontainers, which
needs Docker. A new database test uses that helper, never its own container or a
shared database: files run in parallel, and a shared database lets one file see
another's rows.

A bug fix starts with a test that fails because of the bug.

## Conventions

- Commit and PR titles follow Conventional Commits (`feat(extract): …`,
  `fix(parse): …`).
- A user-visible change adds an entry at the top of `CHANGELOG.md` and bumps the
  version: a patch for a fix, a minor version for a feature. The version is in
  `pyproject.toml`, `uv.lock` (the `koji` package), `cli/main.py`,
  `services/parse/main.py` and `api/src/routes/health.ts`, and in the PR title, as
  in `fix(parse): … (0.113.2)`. Bump from the version on main when you open the PR.
  Changes to tests, CI and internal structure don't bump it.
- A schema change comes with a migration from `pnpm --filter @koji/db generate`.
  A merge to main deploys hosted Koji and applies its migrations to that database,
  so a migration must be safe on a database full of data and must never be edited
  once merged.

## This repository is public

Koji is open source; the hosted service is built on it in a separate, private
repository. Issues, PRs, commits and comments here are public. Never put customer
names, customer documents or data from them, internal prices or plans, or
anything about the private repository's code in them. Test fixtures are invented
or come from public documents.
