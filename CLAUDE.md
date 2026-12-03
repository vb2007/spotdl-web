## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost). Its cache is per checkout (untracked since v70: it keys ids by absolute path).

## Project: spotdl-web

A self-hosted web wrapper around the **spotdl** Python library. Users submit Spotify album/playlist/artist/track URLs; the app
downloads everything in the background, treating YouTube-Music rate limiting as an expected, permanent condition rather than a failure.

**Core goal: get everything by dodging rate limits, even if it takes an extremely long time.** That inverts normal web-app priorities —
durability beats throughput. A track may legitimately sit in the queue for days, and that is correct behavior, not a stall.

**Status:** masters v1–v5 (v00–v70) are complete and shipping to `spotdl.vb2007.hu`. **Master v6 (v71+) is open**: it moves
auth onto `vb2007.hu-api` v3 (MFA, then "Sign in with vb2007.hu", upstream status and API keys) and takes upstream changes as they come.

### Where things are

| What | Where |
|---|---|
| Current roadmap (open), upstream dependency ledger, Amendments / v5's slot model + rebase protocol | `plan/master-v6/00-master-plan.md` / `plan/master-v5/00-master-plan.md` |
| Per-version plans (finished masters' are historical, never edited) | `plan/master-vN/vNN-*.md`; agent prompt template `plan/master-v6/IMPLEMENTATION_PROMPT.md` |
| **Accumulated gotchas, v01–v70** | **`docs/GOTCHAS.md`** — read the relevant section (via its topic index, never end to end) before touching an area, and verify a referenced file or function still exists before acting on it |
| Deploy runbook (Debian host) / local dev runbook | `docs/DEPLOYMENT.md` / `docs/LOCAL_DEV.md` |
| CI (self-hosted runner) / release pipeline (versioning, GHCR, deploy, rollback) | `docs/CI_SELF_HOSTED_RUNNER.md` / `docs/RELEASE_PIPELINE.md` |
| Product brief / frontend design system | `PRODUCT.md` / `frontend/src/DESIGN.md` |

### Workflow rules (do not deviate without asking)

- **One feature per agent, in order.** Never one out of order (the sequencing is deliberate). From v5, up
  to 4 slices of the **same wave** run in parallel, each in its own worktree and slot stack, per the master
  plan's parallel model and rebase protocol (wave 0: v49 ∥ v50, v49 merged first). Subagents stay in a slice.
- **Branch per version**: `dev-<feature-name>` from `main`, one PR into `main` per version (a "version" is a feature slice, not a release).
- **"Done when" is a literal checklist.** Every bullet needs its own concrete evidence gathered *this
  session*; one scenario passing never proves a differently shaped one (v05's album, v11's bump
  endpoint). Re-read the plan's list fresh before saying merge-ready.
- **A PR isn't merge-ready until every change is re-tested against the real stack** (local compose,
  real Postgres, real network), not just `pytest`: unit tests pass while a fix fails on the real runtime.
- **Mocked verification is not verification.** A feature touching the network, a proxy or the database needs one real
  end-to-end run. Login included: at least one identity signs in through the real "Sign in with vb2007.hu" (v73: the real
  authorize page on vb2007.hu, the dev client `spotdl-dev` on `api.vb2007.hu`; e2e's global setup does it with Playwright; reuse
  the slot identities, never turn MFA on a shared one), not only the direct-session-mint fallback (GOTCHAS v15). Skip only if it is unreachable.
- **Upstream code changes go in as detailed template issues** in `vb2007.hu-api`/`-vue` (a full IdP included); config-only ones go over SSH or to the owner.
- **Context comes from graphify, not exploration agents** (`query`/`path`/`explain` first; `update .` after code changes).
- **Every version slice bumps the one shared app version**: identical `major.minor.patch` (master . slice, e.g. v21 →
  `2.21.0`) in `backend/pyproject.toml` and `frontend/package.json`, both bumped even if one side changed, plus `uv lock`;
  CI's `version` job enforces it (a PR touching neither needs no bump, cuts no release; `extension/` has its own version).
  **A new required compose variable (`${VAR:?}`)** follows `docs/RELEASE_PIPELINE.md`'s "Adding a required env var" checklist
  and goes under the PR's "Deploy notes" (preflight and CI's drift check fail on it).
- **Develop locally, deploy to verify; minimize SSH** (the host runs Matrix/Synapse, Vaultwarden); batch host actions.

### Development environments

Two environments share the physical Postgres server but **never a database**: local dev uses
**`spotdlwebtest`**, production **`spotdlweb`** (v32). The dev override sets `SPOTDL_ENV=dev` on every
backend service, and `app/config.py` refuses to boot any of them, `migrate` included, against a
production database name (`spotdlweb`, also the old template name `spotdl_web`) or an unparseable URL.
Never remove the marker or set it in production (any value but `dev` is refused). Dev uses test identities only, the
dev `ADMIN_EMAIL` included, never the real admin account; create/reset steps are in `docs/LOCAL_DEV.md`'s "Dedicated dev database".

| | Local dev (`docs/LOCAL_DEV.md`) | Agent slot 1–4, slot 5 for out-of-wave patches (v50, `docs/LOCAL_DEV.md` "Parallel agent stacks") | Debian host (`docs/DEPLOYMENT.md`) |
|---|---|---|---|
| `.env` template | `.env.dev.example` | `.env.agent`, generated by `scripts/agent_stack.sh <slot> env` from the worktree's dev `.env` (test identities only) | `.env.example` |
| Compose invocation | `docker compose up` (override applies — hot reload) | `scripts/agent_stack.sh <slot> up` (adds `docker-compose.agent.yml`; ports `800<slot>`/`517<3+slot>`; `worker-dl` only under the `realdl` lock) | `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build` (the overlay is mandatory) |
| Postgres | Dev DB `spotdlwebtest`, reached over LAN by its real address | Its own `postgres` container (production's major), DB `spotdlweb_s<slot>`, never the LAN server | Prod DB `spotdlweb`, reached via `host.docker.internal` |

Redis and the other containers are per environment. The `DATABASE_URL`s differ in host, database
name and role; never copy one's into another.

## Locked decisions (settled — don't re-litigate without asking)

| Area | Decision |
|---|---|
| Backend | Python 3.12, FastAPI + Celery |
| Task queue | Celery + Redis (Redis dockerized) |
| Database | PostgreSQL, non-dockerized on the Debian 12 host |
| Frontend | SvelteKit + TypeScript |
| Live updates | SSE (WebSocket later if genuinely needed) |
| Ingress | Cloudflare Tunnel only — no port forwarding, ever |
| Auth | Own session cookie + allowlist; identity from `vb2007.hu-api` as identity provider: "Sign in with vb2007.hu" (v73, auth code + PKCE, vb2007.hu-api#575; v71's password proxy deleted). The user signs in on vb2007.hu with any method; spotdl exchanges the one-time code server-to-server and never sees a password. An off-list identity gets one refusal whatever the upstream said of it |
| Rate-limit handling | Per-track ladder **+** global circuit breaker |
| Proxy strategy | Direct first → on failure wait out the ladder → *then* proxy |
| Dedup | Global ledger keyed on Spotify track ID + disk reconciliation |
| Deployment | Docker Compose stack on Debian 12 |
| CI | Self-hosted GitHub Actions runner on the production host; chained in-run, no `workflow_run` (v49) |
| Worker concurrency | `worker-dl` stays `--concurrency=1` — concurrency *is* rate-limit exposure |

### Master v2 additions

| Area | Decision |
|---|---|
| User identity | Real `users` table, row created on first successful login (or, v75, a key's first use). The `allowed_emails` table (v69, managed by the admin on `/users`; `ALLOWED_EMAILS` only seeds it once) gates *who may log in*; `users` governs *what they own and may do*. Removal ends sessions and streams at once (a key is refused on its next request: the allowlist is read every time) and holds unstarted jobs |
| Admin | `is_admin`, always allowed to sign in and unremovable from the allowlist (v69). Source (v72): upstream `isSuperuser`, read at each login (`false` revokes, a failed read never changes it); `ADMIN_EMAIL` is a dev-only override under `SPOTDL_ENV=dev`. Upstream state (v74): beat's `sync_upstream_status` reads suspensions/deletions/usernames/`isSuperuser` by client-authenticated status (API-3, never an `admin:read` key); suspended or deleted ends sessions and streams (vb2007.hu refuses its keys itself, v75) and pauses watches but holds no job (a demoted no-row admin's are held, as at login; more than half at once: nobody, and an alert); admin granted only to a listed address, never the last admin demoted; no verdict changes nothing; off when `UPSTREAM_STATUS_SYNC_SECONDS=0` (the dev default) |
| Data separation | **DB-level only.** Jobs/tracks are per-user; downloaded files stay in one shared library |
| Dedup under multi-user | Stays global — a track another user already downloaded resolves instantly as `skipped_duplicate`. Never re-fetch the same audio per user |
| Ownership column | On `jobs` only; tracks inherit via `job_id`. A denormalized copy would be a second source of truth that can drift |
| Queue fairness | Unchanged: global `jobs.priority DESC, scheduled_at ASC` |
| Settings split | Output config, proxies and worker controls are **admin-only**; per-user settings (retention, keyboard, language, clock) are open to everyone |
| `LookupError` | Terminal, never auto-retried. Only the UI label changed — "Not found", never "Given up" |
| Log retention | Soft-archive via `jobs.archived_at`, never hard delete. Per-user threshold |
| Live view | SSE scoped per user (`spotdl:events:{user_id}`) |
| Search/sort | Server-side, always. Cursor pagination, not offset |

### Master v4 additions

| Area | Decision |
|---|---|
| Production data | **Not disposable** (v2's "destructive migrations allowed" is over). No API back-compat needed, but a migration that drops/rewrites data says so in its plan and takes a `pg_backup` first |
| Alerts | One Matrix room (host's Synapse, bot token) for pipeline and app alerts (breaker, failure spike, stale beat, library sweep); unconfigured = off; an alert never blocks work and a failed send is dropped |
| Rollback | Restores the last healthy `persist=true` release's commit **and** tag together (`.last-good`); if the DB is ahead of it, falls back to the pre-deploy commit + tag when that knows the schema (v33.1); never across a migration the target doesn't know |
| UI work | Every UI slice goes through the impeccable skill; refinement of the existing world (v39). All monitoring information is kept for the **admin**; operator detail (breaker pill, full filters, attempt diagnostics, priority/bump, which the API also refuses a non-admin since v48) is admin-only and absent from non-admin DOM; non-admins get a simpler view |
| Browser tests | Playwright suite run locally against the real stack (desktop, mobile, `hu` projects); no CI browser job (the runner is the prod host) |
| Keyboard | Full mouse-free operation, bindings designed for **Hungarian QWERTZ** (no AltGr, no `Y`/`Z`, match `event.key`); single-key shortcuts inert in text inputs and turn-off-able per user; every new interactive element is keyboard-reachable |
| i18n | `hu` + `en`, full coverage, every new string in both message files. Signed out the browser decides (`navigator.languages` → `en`); signed in, a language saved on `/account` wins, and its "automatic" choice follows the browser again (no `/login` switch, nothing adopted at sign-in). Formats = UI language + browser region, with a per-user 12h/24h override by the same rules. Backend stays language-neutral (error `code`s); track metadata/raw errors/alerts/logs untranslated |
| Library sweep scope | A sweep repoints every user's moved tracks but archives only the **sweeping admin's own** settled jobs (v48, F34) |

### Master v5 additions

| Area | Decision |
|---|---|
| Parallel agents | ≤4 per wave, own worktree + compose project + **local Postgres container** each (never the LAN DB); `worker-dl` only under the host-wide realdl lock; owner merges a wave in slice order; version must rise |
| Firefox extension | `extension/`, MV3, own semver (`manifest.json`), AMO-signed unlisted XPI; session cookie first, API key fallback: a vb2007.hu `vbk_` key with the app scope `<client id>:submit`, made on vb2007.hu (`/account` deep-links its form), checked by client-authenticated introspection cached ~60 s under the token's hash, an outage `503 upstream_unavailable` (v75; v53's own `sdw_` keys and table dropped); a key reaches only submit, its own jobs' read-back and `me`, never admin (deny-by-default, `test_key_boundary.py`); Spotify-URL allowlist, cascades resolved server-side |
| Admin scope | `view = mine \| all \| others` (admin only; `all_users` = alias of `all`) |

## Architecture

```
Cloudflare Tunnel ──> cloudflared ──> web (SvelteKit + nginx, same-origin /api proxy)
                                         └─> api (FastAPI: auth, jobs, SSE)
                                                │
      ┌─────────────────────────────────────────┼──────────────────────────┐
      │                                         │                          │
  PostgreSQL                                 Redis                 worker-meta (-Q meta: beat housekeeping,
 (host, source of truth)              (broker + pub/sub)            alert sends)
      │                                         │                  worker-expand (-Q expand: expansion,
      │                                         │                   library sweep; v34.1)
      │                                         │                  worker-dl  (-Q downloads, --concurrency=1)
      └──── scheduled_at ──── beat (dispatch_due_tracks, every 30s)
```

### Invariants — break these and things fail silently

- **Never use Celery `eta`/`countdown` for backoff.** ETA tasks are prefetched into worker memory;
  a restart during a 24h wait loses or duplicates them. `tracks.scheduled_at` in Postgres is the
  *only* schedule source of truth; beat polls it and Celery is purely the executor.
- **`worker-dl` runs `--concurrency=1 --prefetch-multiplier=1`.** Deliberate.
- **Every spotdl entry point goes through `expansion._ensure_spotify_client()`.** `SpotifyClient`
  is a process-wide singleton that raises on a second `.init()`.
- **Every proxy URL that is logged or persisted goes through `proxies.redact()`.** spotdl's own
  error messages echo credentials.
- **Every enum column uses `values_callable`**, and every migration creating a native enum has an
  explicit `DROP TYPE` in `downgrade()`.
- **Every frontend route needs both the SvelteKit `ssr`/`prerender` exports and its own nginx
  `location` block.** Missing either half ships a 404 that only appears on hard navigation (since
  v62 the page still renders, from the 404 fallback, under status 404: `nginxRoutes.test.ts` checks it).
- **Compose override files merge list keys and replace mapping keys.** Use `!override` when a list
  must replace. Verify with `docker compose config`, never assume.
- **Never load queue data with a per-job or per-row request loop.** One bulk request, always.

### Master v2 invariants

- **Data separation is a security property; it fails silently.** Any change to queries, endpoints
  or events re-runs `pytest backend/tests/test_ownership.py` plus the gating cases in `test_jobs.py`,
  `test_settings_retention.py`, `test_proxies_router.py`, `test_worker.py`, `test_settings_router.py`,
  `test_stats.py`, `test_admin_gating.py` and `test_key_boundary.py` (v70), **and** `scripts/verify_separation_sse.sh` on a running stack, covering
  **direct-id endpoints**. Non-owner access returns **404, not 403**. An admin route answers a non-admin
  404 (`require_admin_hidden`) where its path names an id, and on `/api/admin/stats`, `/api/admin/alerts`
  (v59) and the test-alert send; 403 (`require_admin`) on the other, id-free admin actions (v56). A module-level frontend store is a data surface
  too: reset it on logout or identity change (`queue.reset()`), never just re-fetch.
- **The SSE stream is a data surface.** `publish_*_event` takes the owning user as a **required**
  argument; verify by raw-capturing `curl -N /api/stream`, never via the UI. Every change that
  can move a job's rollup status also calls `job_status.publish_change` after its commit (once
  per job), or the dashboard's off-page state chips drift silently (v62); e2e fixtures too (v70).
- **`downloaded_tracks` is never touched by archiving or retention** (a dropped ledger row means a
  re-download). **A `waiting` job is never archived on age alone**: eligibility is measured from the
  newest track `updated_at`, not `job.created_at`.

### Master v3 invariants

- **Nothing is ever deleted on the target library filesystem** (`/mnt/raid1/media/music`). The sort
  & move deletes only the *source copy* on the downloads volume, after the target is confirmed.
- **Moving a file must repoint `downloaded_tracks.file_path`** in the same transaction — for every
  ledger row sharing that file (v48). `reconcile_disk()` prunes rows whose file is missing, and a
  move looks exactly like a deletion — get this wrong and the track silently re-downloads.
- **"Already exists" is folder + filename only** — never content, bitrate or duration (a re-download
  at another bitrate still counts as present).
- **File-download availability keys on the file existing at its recorded path, never on
  `archived_at`.** A retention-archived job still has its file and stays downloadable.
- **`yt-dlp` and `yt-dlp-ejs` float to latest together** (v23.1, PO tokens); everything else is pinned.
- **Proxy escalation does not cover IP-reputation bot-checks** (v23; v29 adds the other IP family as a
  rung). **A proxy/family flag reaching `download_track` is not proof it reached the network** (until v30
  every "proxy" attempt went out directly): verify the real destination (`socket.connect`/tcpdump).

## Track state machine

```
pending ──> queued ──> downloading ──> completed
                │            │
                │            ├─> AudioProviderError ─> waiting (scheduled_at = now + ladder)
                │            │                          └─> queued (via beat) ... ∞
                │            ├─> LookupError ──────────> lookup_failed  (terminal, never retried)
                │            └─> other error ─────────> waiting (same ladder)
                └─> skipped_duplicate
any ──> cancelled
```

### Retry engine numbers

- **Per-track ladder** (`AudioProviderError`): `15m → 1h → 4h → 12h → 24h`, then 24h forever.
  Never gives up. `LADDER_SECONDS` overrides it for testing.
- **Global circuit breaker**: 5 consecutive breaker-feeding failures (`audio_provider` or
  `no_output`, any track) trip a pause — `30m → 2h → 6h` escalating. Every trip and every manual
  release starts a fresh streak; escalation resets only on the first success (v40.1). While
  tripped, `dispatch_due_tracks` dispatches nothing. Terminal verdicts and proxy transport failures
  never feed it.
- **Proxy escalation**: attempt 1 is always direct. On failure, wait out the ladder delay *first*;
  only the following attempt uses a proxy. A failing proxy gets its own `cooldown_until`. A proxy
  is TCP-probed before use, and a proxied attempt that dies at its proxy doesn't consume the
  track's rung (v40.1).
- **Pacing hook** (`PACING_MIN_SEC`/`PACING_MAX_SEC`, `MAX_SEC=0` = off, `MIN` > `MAX` rejected at
  startup): randomized delay in `download_track` after the cancel/breaker/dedup gates, before the
  attempt. The first dial to turn if 429s stay frequent; raising it means also raising
  `STALE_TRACK_AFTER_SECONDS` (beat's stale sweep can't tell "paced" from "stuck").

### Job rollup status (v2) — two derived axes, never one stored flag

**Lifecycle**: `expanding` · `held` (v69: `held_at` set, owner removed before it started; wins while it's expanding or has
a track to run, never over `failed`/`cancelled`) · `failed` (expansion errored, zero tracks) · `cancelled` · `active` (≥1 track
`pending`/`queued`/`downloading`) · `waiting` (no active, ≥1 `waiting`) · `settled` (all terminal). **Outcome**, only once
`settled`: `complete` (all `completed`/`skipped_duplicate`) vs `partial` (≥1 `lookup_failed`/`cancelled`): a 10-track album
with 1 `LookupError` is "Done — 9 of 10", never "failed" or a bare green tick. Both axes are derived in SQL, never stored.

## Version roadmap

Masters v1–v5 (v00–v70) are complete. Master v6 is open: v71 (upstream login, ships first) and v72 (identity) need no upstream
change; v73–v75 consumed their upstream issues (API-1/VUE-1 for v73, API-3 for v74, API-2/VUE-2 for v75). Slices live in `plan/master-vN/` (Amendments); findings in `docs/GOTCHAS.md`.

## Maintaining this file

Loaded into **every** session's context: keep it under ~250 lines, holding only what an agent must
know *before* doing anything (rules, locked decisions, invariants, where to find the rest).
- **New findings and war stories go in `docs/GOTCHAS.md`** under a version heading, with a one-line
  entry in its topic index (a stale gotcha is corrected in place with a dated note, never deleted).
- **Change this file only when a rule, locked decision, invariant, or roadmap position changes**,
  editing the existing line, never appending a section or a session summary.
