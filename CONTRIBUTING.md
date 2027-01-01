# Contributing

You need [uv](https://docs.astral.sh/uv/), Python 3.12 or newer, and PostgreSQL.

## Checks

CI runs these on every pull request. Run them before you push:

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

The tests need their own database. They **empty it** on each run and apply the
migrations themselves, so the database name must end in `_test`. The
database user must be a superuser or have `CREATEROLE`.

```sh
export ADBANDIT_TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5432/adbandit_test
```

## Changes

- Keep each commit to one logical change, and say why in the message.
- Add a test for any change in behavior.
- Take extra care with spending limits, approvals, network tokens and workspace
  isolation. A mistake there costs a customer money or privacy.
