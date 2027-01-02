# Ad Bandit

[![CI](https://github.com/TociNwaoha/AD-Bandit/actions/workflows/ci.yml/badge.svg)](https://github.com/TociNwaoha/AD-Bandit/actions/workflows/ci.yml)

The back end for a platform that lets a small business run ads on several
networks from one place, with hard limits on what can be spent.

The name comes from the
[multi-armed bandit](https://en.wikipedia.org/wiki/Multi-armed_bandit): the
problem of splitting money between uncertain options while learning which one is
best. That is the job of the budget optimizer planned for a later phase.

**Status:** customers can connect Google Ads and Meta to import campaigns and
daily results. Ad Bandit only reads from them, and this is tested against
stand-in servers, not yet a real account. Launching works only on a simulated
network, so it cannot spend real money yet. TikTok is planned.

## What works today

- **Connections:** customers sign in at Google or Meta, and campaigns and daily
  results are imported every hour. The networks are reported side by side.
- **Campaigns:** on the simulated network, one brief becomes a campaign, an
  ad group and ads, and goes from draft to live to reported.
- **Approvals:** launches, budget changes and resumes wait for an admin. Pausing
  never waits.
- **Spending limits:** a daily cap per campaign, a monthly cap per workspace,
  and one call that pauses everything. They cover campaigns launched here, not
  imported ones.
- **Sign-in:** a hosted page where invited people sign in with a password. Customers
  can delete what was read from a network, and so can Meta on their behalf.
- **Teams:** workspaces with viewer, editor, admin and owner roles.
- **History:** an audit log the application can add to but not edit, and an undo
  for changes that were carried out.
- **Brand memory:** a brand profile, lessons learned and a log of experiments,
  stored for the AI agent planned later.

## How it fits together

```mermaid
flowchart TB
    client[API client] --> api[FastAPI]
    api -->|change and job, one transaction| db[(PostgreSQL)]
    db -->|claims due jobs| worker[Worker]
    worker -->|results| db
    worker -->|launches and reads| sim[Simulated network]
    real[Google Ads, Meta] -->|campaigns and results, read only| worker
```

The API never calls an ad network to change a campaign. It records the change,
and the worker carries it out after approval.

Each network sits behind one of two interfaces in
[`base.py`](src/adbandit/networks/base.py): a `Source` can be signed in to and
read, and a `Network` can also launch and change campaigns. Google and Meta are
sources for now, so the code has no way to change a campaign there.

## Design decisions

**The job queue lives in PostgreSQL.** A change and the job that carries it out
are saved in the same transaction, so neither can exist without the other. It
also means one less system to run. Workers claim jobs with
`FOR UPDATE SKIP LOCKED`, and a job whose worker died is picked up again when
its lease runs out. See [`jobs.py`](src/adbandit/jobs.py).

**A retry must not buy the same ad twice.** A create that times out may still
have worked. Every item is created under a known key, and the worker looks for
that key before creating anything. See [`worker.py`](src/adbandit/worker.py).

**Nothing goes live until it matches the plan.** Items are created switched off,
read back and compared with what was approved. A mismatch stops the launch, and
a launch that fails partway is paused.

**Limits are checked three times:** on request, on approval, and just before the
change reaches the network. Each check locks the workspace, so two approvals
cannot both use the last of the budget. See
[`guardrails.py`](src/adbandit/guardrails.py).

**The database separates customers, not just the code.** Row level security
limits each session to one workspace, so a query that forgets its filter returns
nothing instead of another customer's data. A test fails if a new workspace
table has no policy. See [`db.py`](src/adbandit/db.py).

**Passwords are slow to guess and sessions can be ended.** Passwords are hashed
with Argon2, and repeated attempts are refused. Sessions live in the database
as hashes, so signing out works at once and a leaked table signs nobody in. See
[`passwords.py`](src/adbandit/passwords.py).

**A sign-in belongs to the browser that started it.** Otherwise someone could
send a victim a link that connects the victim's ad account to the sender's
workspace. Network tokens are stored encrypted, and disconnecting deletes them
at once. See [`connections.py`](src/adbandit/api/connections.py).

## Try it

With [uv](https://docs.astral.sh/uv/) installed, one command starts the API, the
worker, a small web page and a private PostgreSQL database, with nothing else to
set up:

```sh
uv run --group local adbandit-local
```

It asks for Google and Meta app details. Press Enter to skip them; the
simulated network works without them, through the API. Then open
<http://localhost:8000>.

To keep it running on a server with Docker, write the settings once, then start
it. This one does need Google and Meta app details:

```sh
deploy/setup.sh
docker compose up -d --build
```

> [!WARNING]
> Both of these are for one person trying Ad Bandit. The page signs in
> **without a password**, so never put it on a public address. On a server it
> listens only on `127.0.0.1`; reach it through an SSH tunnel, as
> [AGENTS.md](AGENTS.md) shows.

To put it on a public https address, where people sign in with a password, run
`deploy/go-public.sh` on that server and follow what it prints. Accounts are
opened by invitation, from the server's command line.

## Set it up for development

You need [uv](https://docs.astral.sh/uv/), Python 3.12 or newer, and PostgreSQL
with an empty database named `adbandit`. The database user must be a superuser
or have `CREATEROLE`.

```sh
uv sync
cp .env.example .env
```

In `.env`, set `ADBANDIT_TOKEN_KEYS` and `ADBANDIT_AUTH_DEV_SECRET` as its
comments describe, and change `ADBANDIT_DATABASE_URL` if your database login
differs. Then create the tables and start the API:

```sh
uv run alembic upgrade head
uv run uvicorn adbandit.api.app:app --reload
```

Start the worker in a second terminal:

```sh
uv run adbandit-worker
```

Connecting Google or Meta also needs an app registered with that network. Its
settings are listed in `.env.example`; the simulated network needs none.

The interactive API docs are at <http://localhost:8000/docs>. To call the API,
make a sign-in token that lasts an hour:

```sh
uv run python -c "
import time, jwt
from adbandit.config import get_settings
print(jwt.encode({'sub': 'dev', 'email': 'dev@example.com', 'email_verified': True,
                  'aud': 'adbandit', 'exp': int(time.time()) + 3600},
                 get_settings().auth_dev_secret, algorithm='HS256'))"
```

## Tests

The tests run against a real PostgreSQL database. They cover the failures that
would cost money: lost answers from a network, a worker that dies mid-job, two
approvals racing for the same budget, and a pause that arrives during a launch.
Google and Meta are replaced by stand-in servers.
[CONTRIBUTING.md](CONTRIBUTING.md) has the commands.

## Roadmap

1. **Foundation** (done): accounts, limits, approvals, job queue, simulated network
2. **Read** (built, to be checked against real accounts): connect Google and
   Meta, and import campaigns and results
3. **Launch:** create and manage real campaigns
4. **Decide:** TikTok, sales data, the budget optimizer and the brand agent, as
   suggestions a person approves
5. **Sell:** billing, onboarding and a private beta
