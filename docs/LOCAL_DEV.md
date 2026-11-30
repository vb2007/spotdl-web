# Local development environment

This is the primary environment for day-to-day work: your own PC, Docker already installed,
fast iteration with hot reload. **The Debian production host (`docs/DEPLOYMENT.md`) is a
separate, final deployment target** — not where you debug a broken feature. Bouncing every
fix through a `git pull` + rebuild + SSH-log-check cycle on that box doesn't scale as a
develop loop; do that locally instead, and only touch the Debian host to verify a version is
genuinely ready to merge.

Postgres itself is never dockerized, never duplicated (locked decision): both environments
reach the same physical Postgres server on the Debian host over the network. **They never share
a database.** Local dev uses its own dedicated dev database, **`spotdlwebtest`**, and production
keeps its own (`spotdlweb`). Redis and every other container run entirely locally and are never
shared with the deployed instance either. See [Dedicated dev database](#dedicated-dev-database)
below for how it's created, built and reset, and why this is enforced rather than just advised.
The one exception is an implementation agent's **slot stack** (master v5, v50): it runs its own
throwaway Postgres container, never the LAN server. See
[Parallel agent stacks](#parallel-agent-stacks-v50).

---

## 1. Configure `.env`

```bash
cp .env.dev.example .env
```

Fill in the real Postgres password for the dev database's role (the URL's database name must
stay `spotdlwebtest`, see [Dedicated dev database](#dedicated-dev-database)) and `ADMIN_EMAIL`, a
**test account**, never the owner's real admin address (v17+; always allowed to sign in since
v69, so it no longer has to appear in `ALLOWED_EMAILS`, which only seeds a fresh database; since
v72 a dev-only override, honored only under `SPOTDL_ENV=dev`, which the override compose file sets:
production follows the upstream's `isSuperuser`, and no test identity is api.vb2007.hu's superuser). Everything else in `.env.dev.example` is already dev-appropriate out of the box —
notably `LADDER_SECONDS` is pre-shortened to seconds instead of hours, since testing the real
retry ladder shouldn't take literal days.

**Sign-in (v73).** `UPSTREAM_OAUTH_CLIENT_ID=spotdl-dev` and `UPSTREAM_OAUTH_CLIENT_SECRET` are the
dev client at the identity provider, registered on `api.vb2007.hu` (ask the owner for the secret;
never commit it). It accepts the callbacks `http://localhost:5173`–`5178/login/callback` and
`http://127.0.0.1:5173`–`5178/login/callback`, so `UPSTREAM_AUTH_BASE_URL` must be
`https://api.vb2007.hu` (a local `vb2007.hu-api` has no dev client unless one is added to its own
`OAUTH_CLIENTS`). The callback comes back to the `FRONTEND_ORIGINS` entry you started on (a
sign-in's binding cookie belongs to that host), so sign in on the origin you browse.

`worker-meta` bind-mounts `./proxies.txt` (see `docker-compose.override.yml`), so a file needs
to exist at the project root before `docker compose up` or Docker creates an empty directory
there instead (silently breaking `sync_from_file()` — see the v07 gotchas in `docs/GOTCHAS.md`):

```bash
cp proxies.txt.example proxies.txt
```

An empty (or comment-only) `proxies.txt` is fine — proxy rotation just has nothing to draw
from, and every attempt falls back to direct.

## 2. Bring up the stack

Unlike the production host, you *want* `docker-compose.override.yml` here — it's what gives
you `uvicorn --reload` and `vite dev` with bind-mounted source, so edits show up without a
rebuild:

```bash
docker compose up
```

(No `-f docker-compose.yml` exclusion — that flag is specifically to *avoid* the override on
the production host. Here, the override is the point.)

**The first `up` after v52 needs `--build`** (`docker compose up --build`): the dev `web` image
became a dependencies-only stage that runs as uid 1000, and Compose won't rebuild an image it
already has. `web` refuses to start on the old one and says so. Before that first `up` (and on a
fresh clone), also `mkdir -p frontend/node_modules frontend/src/lib/paraglide frontend/.svelte-kit`:
Docker creates a missing mountpoint of `web`'s volumes root-owned, and the host-side
`npm run check`/`lint`/`build` then can't write it (`scripts/agent_stack.sh up` does this for a
slot). `web` keeps its own `.svelte-kit`, so a route added while it runs gets its `./$types` on
the host only with the next host `npx svelte-kit sync` (or `npm run check`).

**One gap this trades away:** the override runs `vite dev` for `web`, not nginx — anything whose
correctness depends specifically on nginx behavior (a new `internal` location, a new `location`
block) can't be exercised through this stack at all; verifying that kind of change needs
`docker compose -f docker-compose.yml up` (bypassing the override) or the deployed host instead.
File downloads (`GET /api/tracks/{id}/file`) are the one exception: `frontend/vite.config.ts`'s
`devFileDownloadFallback` plugin recognizes that route specifically and serves the file itself
in dev, so it works through the normal override stack too (see `docs/GOTCHAS.md`'s v27 entry for
why that needed doing, and why it wasn't the original design).

## 3. Verify

```bash
curl -s http://127.0.0.1:8000/api/health
```

Ports bound to `127.0.0.1` is fine and expected here too — this is your own machine, nothing
about the Cloudflare-Tunnel-only ingress rule changes; it just happens to not matter locally
since nothing here is reachable from anywhere else regardless.

## 4. Seeding a second user for multi-user testing (v17+)

Since v69, sign in as the dev `ADMIN_EMAIL` and add the second address on `/users` (`g u`): it can
sign in at once, with no restart. `ALLOWED_EMAILS` only seeds a fresh database (the first `migrate`
imports it); editing it later does nothing but make `api` log a startup warning. `ADMIN_EMAIL` stays
whichever test account should be the dev operator.

The second identity's `users` row is created automatically on its first successful sign-in. Since
v73 that is "Sign in with vb2007.hu" in a browser, through the real authorize page, so the identity
must be an account on the upstream the dev client is registered with (`api.vb2007.hu`; see
`docs/GOTCHAS.md`'s v17 standing rule). Reuse an existing test identity (a slot's are in
`.git/agent-stack/e2e.s<slot>.env`) rather than registering one.

> **2026-11-25 (v71): registration changed.** It's two steps now: `POST /auth/register
> {username, email, password}` mails a 6-digit code (`202`), then `POST /auth/register/verify
> {email, code, username, password}` creates the account (`201`). `api.vb2007.hu` refuses
> reserved and example domains (every `example.com` address), so a live identity needs a real
> mailbox and someone to relay its code. A local `vb2007.hu-api` started without `SMTP_HOST` and
> `MAIL_FROM` (outside production) prints every mail, code included, and accepts `.test`,
> `.example`, `.invalid` and `.localhost` addresses: `SMTP_HOST= MAIL_FROM= APP_IP=0.0.0.0 node
> dist/index.js` in its checkout (after `yarn build`; `APP_IP` so the `api` container reaches it
> at `host.docker.internal:3000`). Plain alphanumeric usernames (a hyphenated one used to 500).
> Never turn MFA on for a shared identity: an MFA test account is its own (GOTCHAS v71).

For a quick non-real-login identity instead (no password needed, but skips exercising
the actual auth path), mint a session directly:

```bash
docker compose exec api python -c "
from app.db import SessionLocal
from app.services.users import get_or_create_user
from app.services.sessions import create_session
db = SessionLocal()
user = get_or_create_user(db, 'second@example.com')
# v69: every cookie request re-checks the allowlist, so the address needs its row too.
from app.models import AllowedEmail
db.merge(AllowedEmail(email=user.email))
session = create_session(db, user.id)
db.commit()
print(session.token)
"
# then: curl -H 'Cookie: SPOTDL_SESSION=<token>' http://127.0.0.1:8000/api/jobs
```

## 5. Exercising sort & move locally (v28)

Never point `library_target_dir` at the real ~120k-track directory for a first run (the plan's
own words) — `docker-compose.override.yml` already wires a throwaway local stand-in for exactly
this, gitignored the same way `./downloads` is:

```yaml
worker-expand:      # v34.1: the sort sweep itself runs here
  volumes: !override
    - ./test-library:/mnt/raid1/media/music
worker-meta:        # boot-time reconcile_disk() checks ledger rows that point into the library
  volumes: !override
    - ./test-library:/mnt/raid1/media/music
worker-dl:          # v38: the dedup gate must see moved files
  volumes: !override
    - ./test-library:/mnt/raid1/media/music:ro
web:
  volumes: !override
    - ./test-library:/mnt/raid1/media/music:ro
```

`./test-library` starts out empty (create it if `docker compose up` didn't already). As admin,
point the app's own `library_target_dir` setting at the *container path* the mount above uses —
not some other path, or the sweep writes into the container's ephemeral overlay filesystem
instead of the bind mount, "succeeds," and nothing shows up on disk or through nginx:

```bash
curl -b <admin cookie jar> -X PATCH http://127.0.0.1:8000/api/settings/library \
  -H "Content-Type: application/json" \
  -d '{"library_target_dir":"/mnt/raid1/media/music"}'
```

Download a track, `POST /api/library/sort` as admin, and confirm the file landed under
`./test-library/<Artist> - <Album> - (<Year>)/` on the host, every `downloaded_tracks` row
pointing at that file had its `file_path` repointed (v48: two ledger rows, say a single and its
album cut, can share one file), and `GET /api/tracks/{id}/file` still serves it afterward (v31
proved this exact sequence — see `docs/GOTCHAS.md`'s v31 section). The sweep archives only the
sweeping admin's own settled jobs among those it moved (v48); another user's job keeps its
repointed track and stays unarchived.

## 6. When a version is ready

Push the branch and open/update the PR as usual. Before merging, do one final check on the
real target per `docs/DEPLOYMENT.md` — that's the only remaining reason to touch the Debian
host mid-development, and it should be a confirmation, not a debugging session.

## Dedicated dev database

**Rule (v32):** local dev runs against `spotdlwebtest`, never against production's database. This
used to be one shared database, and it went wrong exactly as predicted: v22's local test jobs
showed up in production's tables, and in v31 local `worker-meta`'s boot-time `reconcile_disk()`
pruned a real production `downloaded_tracks` row, because the file it pointed at only exists on
the deployed instance's own downloads volume (`docs/GOTCHAS.md`'s v31 and v32 sections).

**Enforced, not advised.** `docker-compose.override.yml` (dev only) sets `SPOTDL_ENV=dev` on every
backend service: `api`, `migrate`, `worker-dl`, `worker-meta`, `worker-expand` and `beat`. `app/config.py` then
refuses to start any of them when `DATABASE_URL` names a production database
(`PRODUCTION_DATABASE_NAMES`: `spotdlweb`, plus `spotdl_web`, the name `.env.example` documents),
and also when the database name can't be determined at all: an unparseable URL, or no database in
it. That's fail closed: "can't tell" never reads as "safe". Alembic's `env.py` re-checks the exact
URL it migrates. A refused service exits non-zero with the message below. On a plain
`docker compose up` you'll see it only in `migrate`'s log, because every other backend service
waits on `migrate` completing successfully and so never starts. To see each one refuse on its own,
use `docker compose run --rm --no-deps <service>`:

```
SPOTDL_ENV=dev but DATABASE_URL points at the production database 'spotdlweb'; refusing to start
-- point DATABASE_URL at spotdlwebtest, see docs/LOCAL_DEV.md
```

Production never sets the marker (the override file never applies there), so the guard is a no-op
in production. The flip side: the guard only protects processes that carry the marker, i.e.
containers started through the override. A host-side `alembic`/`python` run, or a local
`docker compose -f docker-compose.yml …` (which skips the override), has no marker and no guard.
Keep the local `.env` pointed at `spotdlwebtest` regardless. `SPOTDL_ENV` is reserved: **never set it in production**, not even to `prod`. Any value
other than `dev` is refused everywhere, so a typo can never silently disable the guard. The guard keys on "is it production", never on the dev name, so renaming the dev
database later doesn't break it.

**What the owner creates, once.** The database and its role live on the shared Postgres server,
created by the owner with Postgres superuser rights, never by an agent. `spotdlwebtest` exists
since 2026-10-01, owned by the same role as production's database. A fresh one follows the
`CREATE DATABASE … OWNER …` pattern of `docs/DEPLOYMENT.md` §2. The schema needs `pg_trgm`
(v18's trigram indexes), which the migration creates itself when the owning role is allowed to.

**How the schema gets built.** By the app itself: the one-shot `migrate` service runs
`alembic upgrade head` on every `docker compose up`, so an empty database becomes a current one
on first boot. Don't hand-write tables, and never restore a production dump into it: the dev
database starts empty on purpose, and nothing from production is copied in.

**How to reset it.** Drop and recreate it (owner, superuser), then `docker compose up` and let
`migrate` rebuild it. If only the schema is in a bad state, a disposable round-trip works too,
with the app services stopped so nothing writes mid-migration:

```bash
docker compose stop api worker-meta worker-expand worker-dl beat
docker compose run --rm --no-deps migrate sh -c "alembic downgrade base && alembic upgrade head"
docker compose up -d
```

**A fresh dev database means fresh `users` rows.** Every identity gets its row again on its first
successful login, and `is_admin` comes from the local `.env`'s `ADMIN_EMAIL` (a test account; v72:
the dev override, while every other identity's follows its upstream `isSuperuser`).
File-sourced proxies come back on `worker-meta`'s next boot through `sync_from_file()`. Manual
(UI-added) proxies, jobs and settings start empty.

## Browser end-to-end suite (v37)

A committed Playwright suite (`frontend/e2e/`, config in `frontend/playwright.config.ts`) drives a
real Chromium against the **running local stack**: the dev `web` origin, the real backend, the dev
database, real SSE. Nothing is mocked and nothing is started for you. It's the regression net for
the v39–v47 UI rework, so run it before calling any frontend change done.

**One-time setup**

1. Two **test** identities that log in through the real upstream: one is the dev `.env`'s
   `ADMIN_EMAIL`, the other isn't, and both may sign in (in `ALLOWED_EMAILS` before the first `migrate`, or added on `/users` since v69). Register fresh ones freely
   (§4). Never the owner's real account. Keep both **dedicated to the suite**: every run cancels
   whatever they have in flight and archives the rest of their jobs, so manual admin testing
   belongs on another account (the dev `ADMIN_EMAIL` can be switched back for it).
2. `cp frontend/e2e/.env.e2e.example frontend/e2e/.env.e2e` and fill in both. The copy is
   gitignored (`git check-ignore frontend/e2e/.env.e2e` confirms it).
3. `cd frontend && npx playwright install chromium`.

**Run it** with the stack up (`docker compose up`):

```bash
cd frontend
npm run test:e2e            # the baseline specs, desktop (1280×800) and mobile (390×844), plus the hu project
npm run test:e2e:network    # opt-in: the one @network spec, a real YouTube download
E2E_STRICT=1 npm run test:e2e   # v43: fail, never skip, spec 12's tests that step aside on a busy stack
```

`E2E_BASE_URL` overrides the origin (default `http://127.0.0.1:${WEB_PORT:-5173}`, v52), for example
to aim at the production-style `web` image. It must stay a loopback origin, and the config refuses anything
else: setup and teardown check the local stack's database, so the browser must drive that stack.
v52 (D6): the suite uses `127.0.0.1`, not `localhost`. Compose publishes `web` on `127.0.0.1` only,
and `localhost` can resolve to `[::1]` first, where another project's dev server may be listening
(it once captured the whole suite). Chromium keeps the `Secure` session cookie on
`http://127.0.0.1`; Playwright's own request contexts don't, so global setup saves the two sessions
without the flag (`e2e/global-setup.ts`).

**Retries and failures (v52, D5):** `retries: 0` is deliberate. A flake fails the run rather than
passing on a second try, and every failure keeps a trace and a screenshot under `frontend/test-results/`
(`npx playwright show-trace <trace.zip>`), and `frontend/playwright-report/` holds the HTML report.
Diagnose a flake from its trace; don't re-run it into a pass.

**How it stays cheap on the real stack**

- Global setup signs both identities in once through the real "Sign in with vb2007.hu" (v73:
  Playwright drives vb2007.hu's own authorize page, each identity in a fresh browser context, then
  saves only its `SPOTDL_SESSION`), plus the TOTP identity (`E2E_MFA_*`) when the run has one,
  cancels anything they left in flight, archives the rest ("clear log"), and seeds one job each.
  The specs reuse those sessions; the ones about signing in (1, 14, 16, 20, 23, 27, 28) drive the
  authorize page themselves. vb2007.hu's pages are English in every project. A TOTP step is used
  once across the run's processes and every slot (`/tmp/spotdl-web-totp-step`).
- Every job a default run creates is a track **already in the dev ledger** (`skipped_duplicate`,
  resolved in milliseconds by `worker-dl`'s dedup gate) or a Spotify id that doesn't exist (a
  `failed` expansion). The tracks are listed in `e2e/support/stack.ts`'s `LEDGER_TRACKS`, and they
  must stay in the ledger with their files under `./downloads`. Global teardown **fails the run**
  if either identity made a network download attempt while it ran.
- Spec 9 (v38) also needs two ledger rows the library sort has moved into `./test-library`
  (`in_library`, file present) that the admin identity never submitted. It picks them itself and
  fails, asking for a sort, if there aren't two.
- The specs run one at a time (`workers: 1`): they share one queue, one beat and one `worker-dl`.
  A full run takes a few minutes, mostly beat's 30 s dispatch pass.
- The `@network` spec needs `E2E_NETWORK_TRACK_URL`, a track that is **not** in the dev ledger
  yet. A passing run adds it, so each pass names a fresh one, for example
  `E2E_NETWORK_TRACK_URL=https://open.spotify.com/track/<id> npm run test:e2e:network`. It refuses
  a track that's already there rather than passing on a duplicate.

**Writing specs:** select by role, label and accessible name (`getByRole`, `getByLabel`), never
by CSS class. The v40–v43 restyles must not rewrite the suite. If an element has no accessible
name, give it one in the component: that's an accessibility fix, not a test hack. Every project
pins its locale, because accessible names are text: `desktop` and `mobile` run at `en-US`, and
v46's `hu` project (desktop viewport, `hu-HU`) runs only the keyboard spec (14) and the Hungarian
smoke (15), reading names from the same message files the app renders. Spec 16 (i18n) drives its
own per-locale contexts and runs on `desktop` only. Specs are named `*.e2e.ts` so vitest's default `*.spec.ts`/`*.test.ts`
include never picks them up.

**Why local-only, with no CI browser job:** the self-hosted CI runner *is* the production host,
which also runs real services (Matrix/Synapse, Vaultwarden). Browsers and test traffic don't
belong there. The suite also needs the dev stack's database, ledger files and two upstream test
accounts, none of which exist on the runner. CI still lints and typechecks `e2e/` (`npm run lint`,
`npm run check`). Since v46 both also run `scripts/check-messages.mjs` (`en.json`/`hu.json` hold
the same keys with the same inputs), and `lint` adds `scripts/scan-literals.mjs` (no hard-coded
user-visible string outside the message files). Running it is part of each UI version's local checks.

## Parallel agent stacks (v50)

Master v5 runs up to four implementation agents at once, each in its own git worktree. Each one
brings up its own **slot stack** beside the owner's default one, through one script:

```bash
scripts/agent_stack.sh <slot> env      # write .env.agent from the worktree's .env
scripts/agent_stack.sh <slot> up       # (re)write .env.agent, build, start, wait until healthy
scripts/agent_stack.sh <slot> ps|logs|psql
scripts/agent_stack.sh <slot> run <cmd...>     # <cmd> aimed at the slot (its compose project, files, ports)
scripts/agent_stack.sh <slot> pytest [args]    # the backend suite, in the slot's api container, on the slot's Postgres
scripts/agent_stack.sh <slot> e2e [args]       # the full Playwright suite against the slot
scripts/agent_stack.sh <slot> realdl <cmd...>  # worker-dl on, under the host-wide lock, for <cmd>
scripts/agent_stack.sh <slot> down [--volumes]
```

| Slot | Compose project | API | Web | Database |
|---|---|---|---|---|
| 1 | `spotdlweb-s1` | `127.0.0.1:8001` | `127.0.0.1:5174` | `spotdlweb_s1` in the project's own `postgres` container |
| 2 | `spotdlweb-s2` | `127.0.0.1:8002` | `127.0.0.1:5175` | `spotdlweb_s2` |
| 3 | `spotdlweb-s3` | `127.0.0.1:8003` | `127.0.0.1:5176` | `spotdlweb_s3` |
| 4 | `spotdlweb-s4` | `127.0.0.1:8004` | `127.0.0.1:5177` | `spotdlweb_s4` |
| 5 | `spotdlweb-s5` | `127.0.0.1:8005` | `127.0.0.1:5178` | `spotdlweb_s5` (v54.2: out-of-wave patch slices only, so a patch can be verified while a wave holds 1–4) |
| owner | the checkout's directory name | `127.0.0.1:8000` | `127.0.0.1:5173` | LAN `spotdlwebtest` |

v52 (D6): `127.0.0.1` rather than `localhost`, which can resolve to `[::1]` first, where another
project's dev server may be listening (Docker publishes every port on `127.0.0.1` only).
Chromium keeps the `Secure` session cookie on `http://127.0.0.1`.

**Setting one up.** In a fresh worktree (`git worktree add -b <branch> ../spotdl-web-wt/<branch>
origin/main`), copy the owner's dev `.env` in (`cp ../../spotdl-web/.env .`), then `up` (it also
creates `frontend/.env` from its template, which `$env/static/public` needs). `env` and `up` also
comment out the copied `.env`'s `DATABASE_URL`: the worktree's own plain `docker compose up` would
otherwise run the branch's migrations on the owner's `spotdlwebtest`, and without it every backend
service refuses to start. The script refuses:

- a slot other than 1–5;
- the shared main checkout (a slot runs only from a linked worktree);
- a slot whose containers or database volume belong to another worktree (`env`, `up` and `down`
  hold a per-slot lock, `/tmp/spotdl-web-slot<slot>.lock`, so two worktrees can't claim one free
  slot at once);
- a worktree whose `.env` names a production database (`spotdlweb`, `spotdl_web`; in the path or any
  `dbname=`), or whose `DATABASE_URL` uses `$` interpolation the check can't follow;
- `up worker-dl`, and (best effort) `run` with a command that names `worker-dl` with a starting verb,
  or mentions `--profile`, `realdl` or `COMPOSE_PROFILES` anywhere (even as a `grep` pattern);
- switching a worktree to another slot while it still owns its old slot's database volume.

**What `.env.agent` holds.** `env` derives it from the worktree's `.env`, gitignored, mode 600:

- the slot's `COMPOSE_PROJECT_NAME`, `API_PORT`, `WEB_PORT`, `FRONTEND_ORIGINS` and `SPOTDL_ENV=dev`;
- its database (`AGENT_PG_DB`, `AGENT_PG_USER`, `AGENT_PG_PASSWORD`; the overlay builds every
  backend service's `DATABASE_URL` from them, so `.env.agent` carries none);
- fresh random `REDIS_PASSWORD`, `SESSION_SECRET` and Postgres password (kept by later `env` runs,
  since the database volume was initialised with that password);
- the slot's test identities only: `ALLOWED_EMAILS=v5s<slot>admin@example.com,v5s<slot>user@example.com`,
  `ADMIN_EMAIL=v5s<slot>admin@example.com` (`AGENT_EXTRA_EMAILS=a@example.com,…` before `env` adds more,
  test identities only: each at example.com/.net/.org or a `.test`, `.example` or `.invalid` domain;
  v69: `AGENT_ADMIN_EMAIL=a@example.com` replaces the slot's admin address, for a slot whose upstream
  admin account was lost). **Since v69 the list is imported only on the slot database's first
  `migrate`**: an identity added later goes in through `/users` as the slot's admin, or with a
  `down --volumes` reset and a new `up` (which imports the list again);
- copied from `.env`, only engine and download tuning plus the upstream login: `UPSTREAM_AUTH_BASE_URL`
  (the real `vb2007.hu-api`), `SPOTIFY_CLIENT_*`, `LADDER_SECONDS`, `STALE_TRACK_AFTER_SECONDS`, pacing,
  format, bitrate and `DOWNLOAD_OUTPUT_DIR`, `PROXY_FILE`, `COOKIE_FILE`, `YOUTUBE_PLAYER_CLIENTS`. Never `.env`'s
  identities, Matrix token, tunnel token or database.

**The overlay.** `up` runs `docker compose --env-file .env.agent -f docker-compose.yml -f
docker-compose.override.yml -f docker-compose.agent.yml` (exported as `COMPOSE_PROJECT_NAME`,
`COMPOSE_FILE` and `COMPOSE_ENV_FILES`, so the e2e suite's own `docker compose` calls hit the slot
too). `docker-compose.agent.yml` is never part of a production invocation. It:

- adds a `postgres` service matching production (18.6 on Debian, so glibc's `en_US.UTF-8`
  collation, read from `spotdlwebtest` on the same server; Alpine's musl sorts text differently),
  with a named volume and a healthcheck, and no host port unless `.env.agent`
  has `PG_PORT` (`PG_PORT=55431 scripts/agent_stack.sh 1 up`; `PG_PORT= … up` removes it);
- points every backend service's `DATABASE_URL` at it and makes them wait for its healthcheck;
  `migrate` builds the schema on first `up`, as on the owner's stack;
- reads `.env.agent` instead of `.env` in every backend container;
- puts `worker-dl` in the `realdl` profile, so a slot never downloads by default;
- gives the project network its own IPv6 `/64` (`fd00:dead:beef:<slot>::/64`): the dev override
  pins one subnet, and two networks can't share it.

Everything else is already per slot: the project name prefixes every container, network and
named volume (Redis's data included), and `./downloads`, `./test-library` and `./proxies.txt` are
relative to the worktree (`up` creates them, so Docker doesn't create them root-owned).

**Logins.** **v73 (2026-11-30):** a slot signs in through the real "Sign in with vb2007.hu", the
dev client on `api.vb2007.hu` (`UPSTREAM_OAUTH_CLIENT_*` and `UPSTREAM_AUTH_BASE_URL`, copied from
`.env`), so its identities are live `api.vb2007.hu` accounts, which need a real mailbox to register.
Slot 1's (`.git/agent-stack/e2e.s1.env`) are the owner's Gmail aliases; `AGENT_ADMIN_EMAIL` takes
reserved domains only, so after each `up` its admin is put back by hand (`ADMIN_EMAIL=` in
`.env.agent`, then `scripts/agent_stack.sh 1 run docker compose up -d api worker-meta worker-expand
beat`; `up` rewrites `.env.agent`) and the user is allowlisted with a row (`agent_stack.sh 1 psql`).
What follows is the pre-v73 procedure, against the upstream `.env.agent` names. Register its two identities there once, with a
plain alphanumeric username (§4). From the host, a `host.docker.internal:3000` upstream is
`localhost:3000`:

```bash
SLOT=1
UPSTREAM="$(sed -n 's/^UPSTREAM_AUTH_BASE_URL=//p' .env.agent | sed 's/host\.docker\.internal/localhost/')"
for role in admin user; do
  curl -sS -X POST "$UPSTREAM/auth/register" -H 'Content-Type: application/json' \
    -d "{\"username\":\"v5s${SLOT}$role\",\"email\":\"v5s${SLOT}$role@example.com\",\"password\":\"<a fresh password>\"}"
done
```

Then put them in `frontend/e2e/.env.e2e.s<slot>` (same keys as `.env.e2e.example`, gitignored).
The first `e2e` also saves that file as `<git common dir>/agent-stack/e2e.s<slot>.env` (the main
checkout's `.git/agent-stack/`, shared by every worktree), and a later worktree without its own
file uses that one: the next slice in the slot can't register the same addresses again. All four
slots' identities were registered and saved during v50, so a slot's first agent needs no setup.
**v69 (2026-11-02):** slot 3's were lost in a cleanup, and `api.vb2007.hu` now refuses to register
an address whose domain can't receive mail (every `example.com` one). Slot 3 therefore reuses slot
5's saved accounts (`AGENT_ADMIN_EMAIL=v5s5admin@example.com AGENT_EXTRA_EMAILS=v5s5user@example.com`,
and `.env.e2e.s3` holds slot 5's credentials); slot stacks share no data, so this is safe.
`e2e` exports that file's keys, so they win over a `frontend/e2e/.env.e2e` in the worktree, but
the suite still reads that file for any key the slot file lacks: keep the slot file complete, or
the worktree free of `.env.e2e`.

In a browser, use one profile (or private window) per stack: cookies aren't scoped by port, so
the session cookie of `127.0.0.1:5174` and the owner's `127.0.0.1:5173` overwrite each other, and
each stack then answers the other's token with 401.

**Other commands against the slot.** Anything that should hit the slot rather than the owner's
stack runs under `run`, which exports the same `COMPOSE_*` variables and `API_PORT`/`WEB_PORT` and
runs the command from your current directory (the worktree root, for the relative paths below):
`scripts/agent_stack.sh 1 run scripts/verify_separation_sse.sh` (its default base URL follows
`API_PORT`), `scripts/agent_stack.sh 1 run docker compose exec api sh`.

**Real YouTube traffic: the realdl lock.** At most one *agent* stack on this machine talks to
YouTube at a time (the owner's default stack keeps its own `worker-dl`, outside the lock: the
agents together add one dev stack's exposure). `realdl <cmd…>` takes
`flock -n /tmp/spotdl-web-realdl.lock`, refuses while any other slot's `worker-dl` still runs,
writes its holder (slot, worktree, pid, start time, command) into the file, rebuilds and starts
`worker-dl`, waits until it answers a ping, runs the command, then removes `worker-dl` and
releases the lock, however the command ends:

- Ctrl-C, SIGTERM or SIGHUP to the script ends the command and everything it started (as SIGTERM)
  and then cleans up; a second Ctrl-C during the cleanup doesn't cut it short (the removal runs in
  its own session), and `worker-dl` runs under an init (`init: true`), so it stops at once even
  when interrupted in its first seconds;
- the command doesn't inherit the lock, so if the script itself is killed outright (SIGKILL, which
  nothing can trap), the lock frees while the command and that slot's `worker-dl` may still run;
  every other slot's `realdl` refuses (both before starting its own `worker-dl` and again once it
  answers) until
  it's gone (`scripts/agent_stack.sh <slot> down` there).

A second `realdl` from any slot fails at once, naming the holder: wait and retry, never start
`worker-dl` by hand. A track whose job is unfinished and whose Spotify id isn't in the ledger
really downloads once `worker-dl` runs: beat keeps re-dispatching it into the slot's Redis while
`worker-dl` is off (its stale-track reclaim). `realdl` says how many there are before it starts `worker-dl`.

**e2e on a slot.** The suite needs `worker-dl` (every seeded job settles there as a duplicate, and
setup and teardown ask the worker itself what it's running), so `e2e` runs under the realdl
lock too, although a default run makes no network attempt; it refuses to start while the slot
has unfinished tracks outside the ledger or a job still expanding (above), which could. The suite was written against the owner's
long-lived dev database, so before it runs, `seed` (`scripts/agent_seed.py`, idempotent) recreates
what a fresh slot lacks:

- a ledger row and a one-second silent stand-in file for every track a default run submits
  (`LEDGER_TRACKS` in `frontend/e2e/support/stack.ts`, spec 12's `CANCEL_TRACKS` and
  `SUBMISSION_TRACKS`, spec 14's
  `HELD_TRACKS` and `NEIGHBOUR_TRACK`), under `./downloads/agent fixture/`, plus spec 9's two
  tracks the library sort moved, under `./test-library/agent fixture/`;
- the e2e admin's history: 120 archived jobs (spec 14 pages through three pages of 50), a 14-track
  album (spec 14's twelve-or-more-track job) and a track whose attempt recorded a network path
  (spec 3, which since v52 adds its own fixture when it finds none it can use);
- v70: the e2e user's own archived one-track job with a completed attempt and its ledger file,
  moved to an hour ago on every run (spec 14's "my stats" journey needs a chart, and a chart needs
  a track of the user's tried in the window).
  Only `e2e` passes the user to the seed (it has loaded the slot's identities); a bare `seed`
  skips it.

A new spec that leans on more of the owner's data needs that data added to the seed too. Then `npm run test:e2e`
runs from the worktree's
`frontend/` (run `npm ci`, `npm run check`, which compiles the messages the specs import, and
`npx playwright install chromium` there once) with
`E2E_BASE_URL=http://127.0.0.1:<web port>`.

**`pytest`** runs the backend suite inside the slot's `api` container, from the worktree's
`backend/` (the overlay mounts it read-only at `/src`), with pytest pinned to `uv.lock`'s
versions and a clean environment, as on the host. Since v51 the suite runs on **real Postgres**,
never SQLite:

- Each run creates a database of its own on the slot's Postgres (`spotdlweb_s<slot>_test_<random>`),
  builds the schema with Alembic `upgrade head` (the run's header lists every migration), and
  drops it at the end. Two runs at once, on one slot, two slots or beside CI, never share one.
  Ctrl-C and SIGTERM still drop it. A run killed outright leaves it behind: SIGKILL, or the `api`
  container stopped mid-run (Docker signals only the container's main process, then kills the
  rest). `down --volumes` clears those. Without a terminal (`-T`, an agent's or a pipe's call),
  Ctrl-C ends only the `docker exec` client: the run goes on in the container, unseen, and still
  drops its database when it finishes.
- `TEST_DATABASE_URL` names the server and the database name stem. `agent_stack.sh` sets it to the
  slot's Postgres; set it yourself to override that. Before any test, the suite refuses (exit 4) a
  `TEST_DATABASE_URL` that is unset, names a database without `test` in its name (or a name over
  40 bytes), names a production one (`app/config.py`'s v32 guard: `spotdlweb`, `spotdl_web`),
  names a server other than a slot's `postgres` or a loopback one (`localhost`, `127.0.0.1`,
  `::1`) on an explicit port other than 5432 (on the production host, loopback's 5432 is
  production's own Postgres), picks the database or server with `?dbname=`/`?service=`/`?host=`/`?hostaddr=`/`?port=`, or
  needs %-escaping (Alembic's config reads `%` as interpolation, and would crash printing the
  URL, password included).
  Then, connected, it refuses a server that holds `spotdlweb`, `spotdl_web` or `spotdlwebtest`:
  that server is production's, whatever address reached it (on the production host, the CI
  runner, loopback reaches it too), and `spotdlwebtest` passes the name checks.
- Outside a slot (a host venv), use any disposable server, never the LAN one (production's):
  `docker run -d --rm -e POSTGRES_USER=spotdl -e POSTGRES_DB=spotdl_test -e
  POSTGRES_HOST_AUTH_METHOD=trust -p 127.0.0.1::5432 postgres:18.6-bookworm`, then
  `TEST_DATABASE_URL=postgresql+psycopg://spotdl@127.0.0.1:<port>/spotdl_test pytest` (the port is
  `docker port <container> 5432`'s). That is the CI job's setup.
- Isolation is per test. `db_session` (the default) runs the test in one transaction and rolls it
  back; the code's own commits become savepoints inside it. `committed_db` really commits and
  truncates every table afterwards: it's for the real-concurrency tests, whose sessions must see
  each other's commits and locks. `tests/concurrency.py` has the helpers (a `Gate` to stop one
  session at a named point, a `Thread`, and `blocked_or_done`, which reads Postgres' lock waits).
  When a test ends, `committed_db` opens its gates and joins its threads before truncating (and
  before `monkeypatch` undoes the test's stubs), so a failed race test can't leave a parked
  transaction blocking the next one, or resume one with the real publish. A `db_session` test
  that opens a connection of its own (an unpatched `SessionLocal`) fails: it would read past the
  test's rows and commit outside the rollback. (It watches `app.db`'s engine; an engine a test
  builds itself, like the alerts watchdog's, isn't covered.)
- The run's database is set to `lock_timeout = '30s'`, so a lock a broken test leaves held fails
  the next test that needs it instead of hanging the run, and to `timezone = 'UTC'` (with
  `PGTZ=UTC` on every connection, which outranks a role's own setting), so every session reads
  timestamps in UTC
  whatever the server's own setting: several tests compare aware datetimes, and 15 of them failed
  against a disposable server running in `Europe/Budapest` before that.
- `committed_db` can't be combined with `db_session`, or with any fixture built on it (`client`,
  `authenticated_client`, `admin_client`, `owner`, `make_user`, `session_cookie`,
  `count_queries`): the test fails at setup saying so. Its teardown truncates and ends every other
  session, which `db_session`'s open transaction can't survive. A race test calls the endpoint or
  task function directly with committed sessions, as `test_jobs.py`'s does.
- A race the move to Postgres exposes, or that a real-connection test reproduces before its
  owning slice fixes it, is an `xfail(strict=True)` naming that slice: the stale-track reclaim's
  E2 was one, for v55 (`test_beat_task.py`, removed when v55 fixed it). *(v70: the only strict
  xfail left is a control, `test_library_race.py[without-lock]`: it proves the race test sees the
  race when v57's lock is off.)*
- **The SQLite engine path is removed, not kept behind a flag** (owner-visible decision, v51): a
  second dialect nobody runs by default is exactly where the "lock was requested" tests came from,
  and on Postgres the suite is no slower.
- **Budget:** the full default run stays under **30 s of pytest time** on a slot (v51 measured
  8.5 to 11.4 s for 608 tests; SQLite took 10.4 s for 602). Nothing is marked slow or skipped, in
  CI or locally. A concurrency test whose interleaving breaks fails after `concurrency.TIMEOUT`
  (15 s) instead of hanging. If a later slice pushes the run past the budget, mark its slow tests
  and record it here.
  *(2026-11-04, v70: raised to **90 s** (owner's choice). The suite had grown to 1,655 tests and
  73 s on merged main (67 s in CI), past 30 s since v60, unrecorded. Three tests waited on real
  timeouts, a real `download_track.delay` (19 s of Celery broker retries) and two real 2 s TCP
  proxy probes; stubbed, the run is 52 s with no test above 3 s. The rule that matters more: no
  test waits on a real network or broker timeout. `pytest --durations=10` finds one.)*

**Teardown and reset.** `down` stops and removes the slot (`worker-dl` included); the database
and Redis volumes stay, so `up` comes back with the same data. `down --volumes` drops them, and
the next `up` builds a fresh database. A slot's database volume is labelled with its worktree, so
the next slice to use the slot can't silently inherit it: drop it with `down --volumes` from the
old worktree, or `docker volume rm spotdlweb-s<slot>_pgdata spotdlweb-s<slot>_redis-data` (since v52 also `spotdlweb-s<slot>_web-node-modules`, `_web-paraglide` and `_web-svelte-kit`) once that
worktree is gone (only the database volume carries the label; the Redis one holds the old queue). A
slot left up by a worktree that was removed without `down` is refused with the `docker` commands
that clear it. If a
worktree lost its `.env.agent`, `down [--volumes]` still works there: it removes the slot by its
compose labels instead.

**Root-owned frontend files (fixed in v52).** Before v52 the dev `web` container ran Vite as root
and wrote `.svelte-kit/` and `project.inlang`'s cache into the worktree root-owned. It now runs as
uid 1000 with its own `.svelte-kit` volume, and refuses to start over root-owned files a pre-v52
container left in the bind mount. `up` builds the new `web` image first and hands any such files
(including the host's own `.svelte-kit/`) back to you before starting the stack, so a worktree
from before v52 needs nothing by hand.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Every container fails at startup with `failed to add the host <=> sandbox pair interfaces: operation not supported` (or any other veth/bridge networking error) | A kernel update landed via the package manager but the machine hasn't rebooted into it yet — the running kernel's module directory (including `veth`) has already been deleted from disk in favor of the new one | Compare `uname -r` against the installed kernel package version (`pacman -Q linux` on Arch) and check `/lib/modules/$(uname -r)/` exists; if it doesn't, reboot |
| `web` fails with `Bind for 127.0.0.1:5173 failed: port is already allocated`, even though nothing else is using that port | `docker-compose.override.yml`'s `ports:` list *merges* with `docker-compose.yml`'s instead of replacing it (list-type keys merge by default across compose files — `command`/`build` don't, so this is easy to miss), so `web` ends up with two host bindings to the same address | Confirmed fixed for `web` via the `!override` merge tag on its `ports:` key — if you add a *new* port mapping to any service in the override, check `docker compose config` for duplicates rather than assuming a plain list will replace the base file's |
| Stack was working, comes back broken after `docker compose down && up` with no config changes | Check `docker compose config` for the resolved service definitions before assuming it's a code regression — compose-file merge behavior is a common source of surprises that look like app bugs | |
| `migrate` exits at boot (and api/workers/beat never start, since they wait on it) with `SPOTDL_ENV=dev but DATABASE_URL points at the production database …` or `… can't be parsed` / `… names no database` (v32) | The local `.env`'s `DATABASE_URL` points at production's database, or is malformed. The dev guard refuses rather than risk production rows | Point `DATABASE_URL` at `spotdlwebtest` (see [Dedicated dev database](#dedicated-dev-database)). Never remove `SPOTDL_ENV` from the override to get past it |
| Signed in on the dev stack, but no admin pages (v72+; before v72 a missing `ADMIN_EMAIL` failed `migrate` with a `pydantic.ValidationError` instead) | `ADMIN_EMAIL` is unset in `.env`, or the process doesn't run under `SPOTDL_ENV=dev` (a plain `-f docker-compose.yml` invocation): production ignores it | Add `ADMIN_EMAIL=you@example.com` to `.env`, recreate the backend containers, sign in again |
| After editing a backend file, `api` logs `Waiting for connections to close` and stops answering (v48) | `uvicorn --reload` waits for every open response before restarting, and an `/api/stream` SSE response (a browser tab, a `curl -N`, a Playwright run) never ends on its own | Fixed in v52: the dev `api` runs with `--timeout-graceful-shutdown 3`, so the reload goes ahead after 3 s and open streams reconnect. If it still hangs, `docker compose restart api` |
| A backend change works through `api` but a task still runs the old code | Before v52, Celery workers didn't hot-reload: they keep the Python they imported at boot | Fixed in v52 for `worker-dl`, `worker-meta` and `worker-expand`: `scripts/dev/reload.py` restarts them on a `.py` change under `backend/app` (their logs show `dev-reload: changed: …`). `beat` isn't wrapped: `docker compose restart beat` after editing its schedule. A worker whose edit broke its import exits, and Docker restarts it until the edit is fixed (`dev-reload: celery exited on its own (…)` in its log). A `docker compose run` one-off on a worker service that isn't a `celery … worker` command is `exec`ed as is, never watched |
| A frontend dependency change doesn't show up in `web` (v46) | `web`'s `node_modules` is a volume (`docker-compose.override.yml`), which outlives an image rebuild | Since v52, `docker compose restart web`: the dev command compares `package-lock.json` with the stamp of the lockfile `node_modules` was installed from, and runs `npm ci` into the volume when they differ (its log says so). A plain `up -d` doesn't restart a container whose image didn't change, so restart it. No `--renew-anon-volumes` |
| Every host `npm run check` reloads the open dev pages, or the e2e setup fails with `the dev web container lost its own /app/…` (v52) | `frontend/node_modules`, `frontend/src/lib/paraglide` or `frontend/.svelte-kit` was removed on the host while `web` ran: Linux detaches a container's volume when its mountpoint is removed, so `web` now shares the host's copy | `mkdir -p` the removed directory (as yourself: Docker would recreate a missing mountpoint root-owned), then `docker compose restart web`, which remounts its volumes (in an agent slot `scripts/agent_stack.sh <slot> run docker compose restart web` does both). Don't `rm -rf` those three while `web` runs |
| `web` exits at once, logging `root-owned files in frontend/, left by a dev web container from before v52` | Before v52 the dev `web` ran as root and left root-owned files in the bind mount; it now runs as uid 1000 and can't write them | Run the `docker compose run … chown` command it prints, once, then `docker compose up -d web`. The host's own `frontend/.svelte-kit/` may hold root-owned files too (host `npm run check` then fails with `EACCES`): `docker compose run --rm --no-deps -u root -v "$PWD/frontend:/host" web chown -R 1000:1000 /host/.svelte-kit` |
