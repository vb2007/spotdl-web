# Setting up the self-hosted GitHub Actions runner

This project's PR tests run on a **self-hosted GitHub Actions runner installed on the same
Debian 12 host** used for deployment (`docs/DEPLOYMENT.md`, `192.168.100.200`) — not a
GitHub-hosted runner. That's deliberate: it's the same principle behind "develop locally, verify
on the real host" (see `CLAUDE.md`'s workflow rules), extended to automated testing instead of
only manual pre-merge checks.

This doc is a reproducibility record — how the runner was set up, and how to rebuild it from
scratch if the host is ever reprovisioned — not a strict "do this now" checklist, since the
runner package download and registration (`config.sh`) are already done on the real host as of
writing this. The remaining steps (running it as a persistent service, confirming the security
settings below) still need doing there.

---

## Security considerations — read this before enabling the workflow

A self-hosted runner executes arbitrary workflow-defined code **directly on this host**, with
whatever access that host's user account has — which, here, is the same physical machine
running the production Docker stack and (per the locked decision) a host-native PostgreSQL
instance potentially shared with other services. This is a materially bigger blast radius than a
GitHub-hosted runner, which is a disposable VM torn down after each job.

This repo is public. GitHub's own guidance is to avoid self-hosted runners on public repos
*specifically because* a pull request from an outside contributor can otherwise run arbitrary
code on your infrastructure via `pull_request`-triggered workflows. Since this is currently a
single-contributor project, the realistic risk today is low, but the setting that prevents it
should be verified explicitly rather than assumed:

- GitHub repo → **Settings → Actions → General → Fork pull request workflows from outside
  collaborators** — confirm this is set to **"Require approval for all outside collaborators"**
  (the stricter of the two non-"run automatically" options), not just the first-time-contributor
  default. This means any PR from an account that isn't you sits with its workflow run queued
  until manually approved from the **Actions** tab — it never runs unattended.
- Never change that setting to "Require approval for first-time contributors" or weaker while
  this runner stays registered against a production host.
- If this project ever gains outside contributors, revisit whether a self-hosted runner on the
  production box is still the right call before loosening that setting.

Beyond that repo setting, keep the blast radius contained on the host itself:

- Run the runner as a **dedicated, unprivileged OS user** — not `root`, and ideally not the same
  user that owns the deployment checkout. It needs `docker` group membership only if a workflow
  job needs `docker compose` (as of v21, it does — see below).
- The runner's own working directory is intentionally **separate from** the deployed app's
  checkout (`docs/DEPLOYMENT.md`). Actions checks out a fresh copy of the repo per job under its
  own `_work` directory — it never touches the real deploy checkout on its own; only
  `publish-deploy.yml`'s `deploy` job deliberately reaches into it, by design (see
  `docs/RELEASE_PIPELINE.md`).

> **Reality on this host, corrected here rather than left stale:** the runner actually lives at
> `/home/vb2007/gh-actionrunners/spotdl-web`, running as **`vb2007`** — the same user that owns
> the `/mnt/raid1/spotdl-web` deploy checkout, not a dedicated `github-runner` account as this
> section originally recommended. That's a real deviation from the isolation advice above, not a
> documentation typo; `vb2007` is also in the `docker` group already, which is what makes v21's
> `docker compose`/`docker build`/`docker push` steps work without further setup. Revisit the
> dedicated-user separation if this project ever gains outside contributors (see the repo setting
> above) — not urgent for a single-maintainer public repo today, but worth not repeating as the
> default for a *new* project's runner.

---

## 1. Download and register the runner (already done)

From the GitHub repo → **Settings → Actions → Runners → New self-hosted runner**, which gives a
one-time registration token and the exact `curl`/`tar` commands for Linux x64. In outline, this
is what already happened on the host (see the reality note above for the actual path/user used):

```bash
sudo useradd -m -s /bin/bash github-runner   # dedicated unprivileged user, recommended but NOT
                                              # what this host actually did — see the note above
sudo -iu github-runner
mkdir -p /opt/actions-runner && cd /opt/actions-runner    # requires the directory owned by github-runner
# (download + extract the runner tarball GitHub's UI gives you)
./config.sh --url https://github.com/vb2007/spotdl-web --token <REGISTRATION_TOKEN>
```

`config.sh` prompts for a runner name (default: hostname) and labels (default: none extra) — every
workflow in this repo targets the always-present `self-hosted` label only, so no custom labels
are required. The real runner registered against this repo is named `vbServer`.

## 2. Install OS-level runner dependencies

The extracted runner package ships a helper for the handful of system packages the runner binary
itself needs (independent of anything this project's tests need):

```bash
cd /opt/actions-runner   # or wherever config.sh actually ran, per the note above
sudo ./bin/installdependencies.sh
```

## 3. Run it as a persistent service, not an interactive session

`./run.sh` alone only runs in the foreground, tied to the SSH session that started it — it dies
the moment that session closes. Install it as a systemd service instead so it survives reboots
and SSH disconnects:

```bash
cd /opt/actions-runner   # or wherever config.sh actually ran
sudo ./svc.sh install github-runner   # runs as the github-runner user, not root
sudo ./svc.sh start
sudo ./svc.sh status
```

> On this host, the runner is instead kept running as a long-lived `./run.sh` process under the
> `vb2007` user (alongside this project's other self-hosted runners — `vb2007hu-api`,
> `discordbot`, `nfctools-app`) rather than the `svc.sh`-installed systemd unit this section
> recommends. It shows **online** in the GitHub UI either way; the systemd install above is the
> more resilient option (survives a shell/session being torn down without something else keeping
> `run.sh` alive) and is worth adopting on this host if it's ever seen going unexpectedly
> **Offline**.
>
> **Corrected 2026-10-27 (v60):** it *is* the `svc.sh` install by now. The host's process tree
> shows `runsvc.sh` (parent: PID 1, started at boot) → `RunnerService.js` → `Runner.Listener run
> --startuptype service`, under `vb2007`, at `/home/vb2007/gh-actionrunners/spotdl-web` (runner
> 2.338.0, self-updating). The other repos' runners on the host (`vb2007hu-api` ×4,
> `vb2007hu-vue`, `discordbot`, `nfctools-app`, `zuti-clicker`) run the same way, each its own
> process with its own registration, so they never take this repo's jobs.

## 4. Verify registration

GitHub repo → **Settings → Actions → Runners** should show the runner listed with a green
**Idle** status (already confirmed for `vbServer`, labels `self-hosted, Linux, X64`). If it shows
**Offline**: check `sudo ./svc.sh status` + `journalctl -u actions.runner.* -n 50` if it's
installed as a systemd service, or confirm the `run.sh` process is still alive otherwise (see the
note above).

## 5. Project test dependencies

This project's *test* dependencies are handled entirely inside the workflow
(`.github/workflows/ci.yml`) — **nothing needs manually apt-installing on the host
for Python itself**, which is a deliberate choice, not an oversight; see why below.

- **Python 3.12**: Debian 12 ships Python 3.11 by default, which doesn't satisfy this project's
  `requires-python = ">=3.12,<3.13"` (`backend/pyproject.toml`). The first real run of this
  workflow tried `actions/setup-python@v5` for this and failed outright:
  ```
  ##[error]The version '3.12' with architecture 'x64' was not found for Debian 12.
  ```
  `actions/setup-python`'s downloadable builds are keyed to the exact OS images GitHub's own
  *hosted* runners use (specific Ubuntu/Windows/macOS versions) — its manifest
  (`actions/python-versions`) simply has no entry for bare Debian, so it can never work here
  regardless of which Python version is requested. This is a real limitation of that action on
  non-Ubuntu self-hosted Linux runners, not a config mistake to retry differently.

  The fix: use **`uv`'s own Python management** instead
  (`uv python install 3.12` / `uv venv --python 3.12`), which downloads a portable,
  distro-agnostic CPython build (the same
  [python-build-standalone](https://github.com/astral-sh/python-build-standalone) project
  `pyenv`/`rye` use) rather than one of GitHub's OS-specific packages. It works identically
  regardless of which Linux distro or version the runner host is on, so there's no Debian
  package (backports or otherwise) to track or install — verified locally end-to-end
  (`uv python install 3.12` → `uv venv --clear --python 3.12 .venv` → `uv pip install --python
  .venv/bin/python ".[dev]"` → `.venv/bin/pytest -v`, all 32 tests passing) before this fix was
  pushed, not just assumed from reading `uv`'s docs.
- **`uv` itself**: installed via the official standalone installer script
  (`curl -LsSf https://astral.sh/uv/install.sh | sh`), not `pip install uv` — this needs no
  system Python at all (it downloads a static binary directly), which matters now that
  `actions/setup-python` is gone from this workflow and a working system `pip` can no longer be
  assumed. Installs to `$HOME/.local/bin` by default; the workflow appends that to
  `$GITHUB_PATH` so later steps can just call `uv` directly.
- **Everything else** (`fastapi`, `spotdl`, `pytest`, etc.) comes from `uv pip install
  ".[dev]"` against `backend/pyproject.toml`, same as local dev's `backend/.venv` — needed
  instead of plain `pip install .` because plain `pip` can't see `pyproject.toml`'s `[tool.uv]
  override-dependencies` (spotdl hard-pins fastapi/uvicorn for its own unused bundled web UI —
  see `CLAUDE.md`'s v04 gotchas), the same reason `backend/Dockerfile` uses `uv` too.

If a future project dependency genuinely needs an OS-level package (e.g. `ffmpeg`, if a test
ever exercises a real `Downloader` — see below), install that one specific package via apt on
the runner host and document it here, following the same pattern used for Android
platform-tools on other projects' runners — the point of this section is that Python 3.12
itself isn't one of those cases, not that apt has no place in runner setup at all.

**Nothing else needs installing on the host for this test job specifically** — no PostgreSQL, no
Redis, no `ffmpeg` binary:

- **PostgreSQL comes as a job-scoped service container (v51).** Until v51 every test ran on an
  in-memory SQLite engine, which ignores `FOR UPDATE`, has no native enums and compares
  differently, so a fixed race could only be "proven" by asserting that a lock was requested.
  The `pytest` job now declares a `services: postgres:` container on production's version
  (`postgres:18.6-bookworm`, v50's pin). The runner creates it before the first step, on a
  per-job Docker network, waits for its health check (`pg_isready`), and removes it after the
  last step, a cancelled run included. Its port is published as `127.0.0.1::5432`: loopback only
  (this runner *is* the production host), on a host port Docker picks, so concurrent jobs never
  collide and nothing else on the host is touched. The job reads the chosen port from
  `${{ job.services.postgres.ports['5432'] }}` into `TEST_DATABASE_URL`. No password is set
  (`POSTGRES_HOST_AUTH_METHOD=trust`, loopback only), so no credentialed URL literal reaches the
  repository for GitGuardian to flag (`docs/GOTCHAS.md`, v44). `backend/tests/conftest.py` then
  creates a database of its own on it, migrates it with Alembic `upgrade head` (the log lists
  every migration under `test database: alembic upgrade head:`), runs the suite, and drops it.
  The production Postgres on this host is never contacted: the conftest sets `DATABASE_URL` to the
  run's own database before the app is imported, refuses a loopback URL without an explicit port
  or on 5432 (production's, here) before connecting anywhere, and, once connected, refuses a
  server that holds a production database.
- **What the runner's Docker setup needs for that (#71).** The runner pulls and starts service
  containers **itself**, before any step runs, with its own process environment: the Docker CLI
  config it uses is the runner user's shared `~/.docker/config.json`, which every repository's
  runner on this host shares. The job-private `DOCKER_CONFIG` that `publish-deploy.yml`'s
  `publish`/`deploy` jobs set (#71) is set by a step, so it can't apply to that pull, and it
  doesn't need to: `postgres` is a public Docker Hub image, pulled anonymously. Two things follow:
  1. The shared config must not carry a broken `docker.io` credential or a `credsStore` whose
     helper isn't installed. Either fails the service pull (`denied`/`unauthorized`, or `error
     getting credentials`) before the job's first step, with nothing in the job's own control to
     fix it. The fix is on the host, as the runner user: `docker logout` (docker.io), or removing
     the dead `credsStore`. It is the same class of failure as v21's stale GHCR login.
  2. Docker Hub rate-limits anonymous pulls per IP. The runner re-pulls the image on every job;
     after the first pull the layers are cached and only the manifest request counts, one per
     `pytest` job, far below the limit.
  Verified on this runner by v51's PR run (the "Initialize containers" step's log).
- **No Redis**: `REDIS_URL` is a placeholder; every test that publishes an event monkeypatches
  the publish.
- No test constructs a real `spotdl.download.downloader.Downloader` or calls a real Spotify/
  YouTube endpoint — `SpotifyClient.init`, `get_simple_songs`, `Downloader`, and
  `search_and_download` are all monkeypatched at the call site in every test that touches them.
  `ffmpeg` is only ever needed inside a real `Downloader`, which the test suite never builds.

**If a future test needs another service for real**, add it the same way: a job-scoped
**service container** with a loopback, Docker-picked port, never this host's own instance.

## 6. What the workflows actually run

Since v49 there are **five** workflow files. Each event starts exactly one run: a PR runs "CI",
a push to `main` runs "Release & Deploy" (which calls `ci.yml`, `release.yml` and
`publish-deploy.yml` as jobs of that same run), and the schedule runs "Nightly". Before v49 the
three files were chained by workflow-completion triggers (`workflow_run`), and every CI run left
two empty, skipped runs behind. See `docs/RELEASE_PIPELINE.md` for the full chain diagram and
design rationale. This section covers what each one does mechanically on the runner; that doc
covers *why* they're wired the way they are.

### What queues on the one runner, and why nothing cancels (v49)

There is **one** runner (`vbServer`), so it runs one job at a time, from every workflow and
every PR alike. A CI run is five check jobs plus `summary` and takes 4–9 minutes; a merge's
"Release & Deploy" adds `plan`, the release, `resolve`/`publish`/`deploy` and `notify` on top.
Jobs wait in GitHub's queue and the runner takes them roughly in the order they became ready, so
two runs started close together interleave job by job.

Nothing cancels anything:

- **No `concurrency` group in any workflow.** `cancel-in-progress` on `main` let a second merge
  cancel the first merge's run mid-release (P13). And even with `cancel-in-progress: false`,
  GitHub keeps only one *pending* run or job per group and cancels the older one, so a group
  would still cancel a waiting deploy or PR run (`docs/GOTCHAS.md`, v33 and v49).
- **Every PR push gets one complete run.** That costs runner time, so agents push in batches
  (`plan/master-v5/IMPLEMENTATION_PROMPT.md`): when the PR opens, once per review round, and
  after each rebase. A superseded PR run is never cancelled, so cancel it by hand from the
  Actions UI if it's clearly wasted.
- **Two merges in a row run in full, both of them.** Their deploys can't overlap (one runner),
  and if the older one's deploy happens to run last, its version guard turns it into a no-op
  instead of downgrading production (`docs/RELEASE_PIPELINE.md`, "No cancelling, no stale
  deploys").

A second runner would change this: two deploys could then run at once against the one host.
Adding one needs a non-cancelling lock around the deploy job first.

### `ci.yml` — "CI"

One workflow file, five jobs, covering everything a PR needs checked. (v12 briefly split
`compose-config`/`frontend` into their own `deploy-checks.yml` before folding them back in here —
right below is exactly the "rather than standing up a separate workflow preemptively" advice this
section already gave; worth listening to it next time before re-learning it.)

- Triggers on every pull request (any target branch — this project only ever PRs into `main`),
  manual `workflow_dispatch` (useful for smoke-testing the runner setup itself without opening a
  PR), and `workflow_call` (v49): "Release & Deploy" runs these same checks as its first job on
  every push to `main`. No `push` and no `schedule` trigger any more.
- No `concurrency` group (v49): every PR push gets its own complete run (see "What queues on the
  one runner" above).
- **`version` job** (v21): runs `.github/scripts/check_version.py`, hard-failing on drift between
  `backend/pyproject.toml` and `frontend/package.json`, or (on a `pull_request`, comparing against
  `origin/<base-ref>`) when the diff touches `backend/`/`frontend/` without bumping the version —
  the CI-enforced half of `CLAUDE.md`'s versioning rule. `release.yml` reads this same script's
  stdout as the single source of the version string for the tag it cuts.
- **`pytest` job** (`runs-on: self-hosted`, working directory `backend/`): a `postgres` service
  container (v51, section 5) → checkout → install
  `uv` → `uv python install 3.12` → fresh venv + `uv pip install ".[dev,report]"` → `pytest -v`
  generating three report formats (`test-reports/junit.xml`, `report.html`, `report.ods` — see
  Section 8) → uploads each as its own artifact, even on test failure.
- **`summary` job** (v21.1, renamed from `publish-report`): `needs: [version, pytest,
  compose-config, frontend]`, `if: always()` — fans in from **every** job, not just `pytest`, so
  the run's dependency graph reads as one pipeline instead of `pytest`→`publish-report` plus two
  disconnected siblings (the original v12 shape — see `docs/GOTCHAS.md`'s v12 entry for why that
  happened and stayed unnoticed). Publishes a combined table of all four jobs'
  `needs.<job>.result` first, then downloads `pytest`'s three artifacts (`continue-on-error:
  true` — a cancelled/pre-artifact `pytest` failure shouldn't take down the other three jobs'
  results) and renders `junit.xml` as a markdown table via `$GITHUB_STEP_SUMMARY`
  (`.github/scripts/junit_to_summary.py`, stdlib-only — this job doesn't set up the backend venv
  at all). Its own pass/fail status only reflects whether the summary was published, not whether
  any of the four checks passed — each already reports its own conclusion on the PR's checks
  list; this job's job is purely to make the Summary page match that. Since v49 its first step
  also lists the failed checks as the workflow's `failed` output, which "Release & Deploy"'s
  notice names.
- **`compose-config` job** (v12): static-only validation of `docker-compose.yml` merged against
  both `docker-compose.override.yml` (the real local-dev invocation) and
  `docker-compose.prod.yml` (the real deploy invocation), plus a syntax check of
  `frontend/nginx.conf` against the real nginx binary. Deliberately never runs `up`/`build`/
  `pull` — those would collide with the real production stack running on this same self-hosted
  host. `docker compose ... config` needs an actual `.env` file to exist on disk (for the
  `env_file: .env` directive to resolve) even though nothing in it is ever read for real — the
  job creates one from `.env.example` first for exactly that reason, not to seed real config.
- **`frontend` job** (v12): `actions/setup-node@v7` (see the version-history note in Section 5 —
  same "verify `action.yml` directly, don't assume from a version bump" standard applies to every
  action pin in this file) → `npm ci` → lint (`prettier --check` + `eslint`) → type-check
  (`svelte-check`) → `npm run build`. `PUBLIC_API_BASE_URL: ""` is set at the *job* level, not
  per-step — `svelte-check` needs it too (it runs `svelte-kit sync` first, which generates
  `$env/static/public`'s exports from whatever `PUBLIC_*` vars exist at that moment), not just
  the later `Build` step.

### `release-deploy.yml` — "Release & Deploy" (v49)

Runs on every push to `main`, plus `workflow_dispatch` (the whole chain again on `main`; with
`redeploy`, the current release is deployed again). Jobs,
in order: `checks` (calls `ci.yml`) → `plan` (reads the version with `check_version.py` and
checks with `git ls-remote --tags origin` whether `vX.Y.Z` is already tagged) → `release` (calls
`release.yml`, only when the tag is missing) → `deploy` (calls `publish-deploy.yml`, only after
this run's own release, or for a `redeploy` dispatch) → `notify` (one `curl` to Matrix on any failed job, or after a real
deploy). A merge with no version bump is one run whose `release` and `deploy` show as skipped
jobs.

### `release.yml` — "Release" (v21, callable since v49)

Called by "Release & Deploy" with the exact commit to release, plus its own `workflow_dispatch`
for cutting a release of `main` on demand (it deploys nothing; see `docs/RELEASE_PIPELINE.md`).
One job: resolve the version via `check_version.py` → check whether `vX.Y.Z` is already tagged
on the remote (`git ls-remote --tags origin`, not a local `git tag -l` — this is a fresh checkout
every run) → if not, build a deploy bundle (`docker-compose*.yml`, `.env.example`,
`proxies.txt.example`, `scripts/`) and `backend/requirements.txt`, then
`gh release create --generate-notes --latest=<newest?> --target <commit>` ("Latest" only when no
newer `v*` tag exists, v49).

### `publish-deploy.yml` — "Publish & Deploy" (v21, callable since v49)

Called by "Release & Deploy" with the release's commit and tag, plus `workflow_dispatch` (`ref`
input — branch, tag, or commit) for deploying anything to the host on demand, ahead of a PR
merging. Four jobs: `resolve` (picks release-mode vs. manual-mode and computes the version/image
tags/persist flag), `publish` (builds + pushes `ghcr.io/vb2007/spotdl-web-{backend,frontend}`,
needs `docker` group membership — see the reality note in the Security section above for why
`vb2007` already has it), `deploy` (updates `/mnt/raid1/spotdl-web` in place, pre-migration
`pg_backup.sh`, health gate via `.github/scripts/wait_for_stack_health.sh`, automatic rollback on
failure), and `notify` (a dispatch only; called, the caller's `notify` reports). Full mechanics,
idempotency rules, and every manual-recovery lever are in **`docs/RELEASE_PIPELINE.md`** — this
doc intentionally doesn't duplicate that level of detail.

### `nightly.yml` — "Nightly" (v49)

The daily `17 4 * * *` schedule, plus `workflow_dispatch`. One job, `yt-dlp-freshness` (moved
unchanged from `ci.yml`): builds the backend image and compares the `yt-dlp` and `yt-dlp-ejs` it
actually got against PyPI's latest. A failure posts a Matrix notice (`notify`, `curl` only).
The build passes `--build-arg FLOAT_REFRESH=<run id>-<attempt>` (v75.1), as `publish-deploy.yml`'s
backend build does: without it the Dockerfile's upgrade step is a cached layer that never re-runs,
which is what failed Nightly from 2026-12-06 to 12-18.

**"Not acquired" (v60).** Now and then GitHub marks a job of a run "cancelled" with *"The job was
not acquired by Runner of type self-hosted even after multiple attempts"*: the job never started,
so it neither passed nor failed. It hit the daily run six times between 2026-09-12 and 10-15,
always the first job of a run whose jobs queued at once (the then-daily `ci.yml`), and never a
PR run. The runner's own log (`_diag/Runner_*.log`) shows the cause is on GitHub's side, with
the runner online and the host idle: the broker handed the job out while the runner was taking
a sibling job of the same run (10-04, 10-15), or before its long poll came back (10-10: nothing
for 61 s, then a late retry refused with `acknowledge … NotFound` and `acquirejob … Conflict`).
Nothing on the host can prevent that, and a `concurrency` group is ruled out (v49), so Nightly
handles it after the fact: its `notify` reads the job from the API, and when it's cancelled with
no runner, no steps and that annotation, it sends a **⚠️ "didn't run"** notice instead of ❌, and
dispatches Nightly once more with `retry=true` (a run with that input never re-dispatches, so it
can't loop). A job cancelled by hand while queued has no such annotation and still reads as ❌.
Every doubt falls back to ❌ without a re-dispatch: an API error, or the annotation not there yet
when `notify` reads it. If `notify` itself is the job that isn't acquired, nothing is sent at
all, as before.
Since v49 Nightly is a single job, so the race needs another run queued at the same moment and
should be rarer.

Only the backend has real *tests* today (the frontend job above is lint/typecheck/build, not a
test runner — `frontend/package.json` has no test script as of v09) — extend `pytest` with a
second matrix entry, or the `frontend` job with an actual test step, once that changes.

## 7. Caching across runs — already automatic, no workflow change needed

On a GitHub-*hosted* runner, every job starts on a fresh disposable VM, so caching the
downloaded Python interpreter and packages requires an explicit `actions/cache` step. **This
self-hosted runner doesn't need that**: it's the same persistent host and the same OS user
account (`$HOME`) for every job — only the git working tree gets reset (`actions/checkout`'s
`clean: true` default runs `git clean -ffdx` there each run, which is what wipes the
workspace-local `backend/.venv` — nothing to do with uv's own cache). `uv` stores its downloaded
interpreters and packages under `$HOME` (`uv python dir` → `~/.local/share/uv/python`, `uv cache
dir` → `~/.cache/uv` by default), so they simply persist on disk across runs already, for free.

Verified with two consecutive real runs on the actual runner, not assumed from reading `uv`'s
docs — first run (cold, nothing cached yet on this host):

```
Downloading cpython-3.12.13-linux-x86_64-gnu (download) (32.6MiB)
 Downloaded cpython-3.12.13-linux-x86_64-gnu (download)
Installed Python 3.12.13 in 476ms
...
Downloading pydantic-core (2.0MiB)
Downloading pillow (6.6MiB)
Downloading curl-cffi (10.6MiB)
... (91 packages resolved, most downloaded individually)
```

Second run, moments later, same runner:

```
Python 3.12 is already installed
...
Resolved 91 packages in 15ms
Installed 91 packages in 19ms
```

Zero `Downloading` lines the second time — every package and the interpreter itself came from
the on-disk cache. **This also answers the "won't a version bump break the cache" question**:
`uv` names its Python installs by full version (`cpython-3.12.13-linux-x86_64-gnu`, visible in
the log above) and its package cache by exact name+version+hash, so bumping
`requires-python`/the workflow's hardcoded `3.12`, or bumping any dependency in
`backend/pyproject.toml`, just adds new cache entries alongside the old ones — it can't corrupt
or silently reuse a stale version, because a different version is a different cache key
entirely, not an overwrite of the same one.

If this ever needs revisiting (e.g. scaling out to multiple self-hosted runners later, where
each runner would have its own separate `$HOME` and thus its own separate cache instead of a
shared one): that's a real future consideration, but not one to solve preemptively while there's
only one runner.

## 8. Human-readable test reports

Beyond the raw `pytest -v` terminal log, every run also produces (via the `report` optional-
dependencies group in `backend/pyproject.toml` — `pytest-html`, `pytest-excel`, `odfpy`, and
pytest's built-in `--junit-xml`):

- **`report.html`** — a self-contained HTML page (`pytest-html`, `--self-contained-html`): one
  file, no external assets, safe to open directly from the downloaded artifact.
- **`report.ods`** — an OpenDocument Spreadsheet (`pytest-excel`, `--excel-report=...ods`) with
  one row per test: suite, name, result, duration, timestamp. `pytest-excel` writes via pandas'
  `DataFrame.to_excel()`, which auto-selects the write engine from the file extension — `odfpy`
  is what makes an `.ods` path genuinely produce ODS rather than an xlsx file with the wrong
  extension slapped on; verified with `file report.ods` → `OpenDocument Spreadsheet` and
  re-reading it back with `pandas.read_excel(..., engine="odf")`, not just trusted from the
  plugin's own (Excel-oriented) docs.
- **`junit.xml`** — the standard machine-readable format; this is what `summary`'s job
  summary is generated from, and what any future tool (a badge, a dashboard, `dorny/test-
  reporter`-style PR annotations) should consume instead of re-parsing pytest's own output.

**Each of these three is its own separate artifact** (`junit.xml`, `report.html`, `report.ods` —
named after the file itself), not one zip bundling all three. `actions/upload-artifact`'s
`archive: false` input uploads a single raw file as-is instead of zipping it, at the cost of one
file per artifact — exactly the trade wanted here. `summary`'s download step uses
`pattern: "*"` + `merge-multiple: true` to grab all three into one flat directory without having
to keep an explicit artifact-name list in sync between the upload and download steps.

Find them on the run's **Summary** page (Actions → this run → Artifacts, bottom of the page) —
each downloads and opens directly (`report.html` in a browser, `report.ods` in any spreadsheet
program that reads OpenDocument — LibreOffice Calc, Excel with the ODS filter, Google Sheets via
upload). The rendered markdown table on the Summary page itself (from `summary`) is
enough for an at-a-glance pass/fail count and a list of failing tests without downloading
anything.

Verified locally before wiring into the workflow (not assumed from the plugins' docs): ran
`pytest --junit-xml=... --html=... --self-contained-html --excel-report=...ods` for real against
a clean checkout, confirmed `report.ods` is a genuine OpenDocument Spreadsheet with one row per
test and `report.html` contains a real results table, and — deliberately breaking one test
temporarily — confirmed `junit_to_summary.py` renders a correct "Failed tests" table with the
real assertion message and exits `1`, then restored the test file with no diff left behind.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Runner shows **Offline** in the GitHub UI | systemd service not running | `sudo ./svc.sh status`; `sudo ./svc.sh start` if stopped; `journalctl -u actions.runner.* -n 50` for why it died |
| Workflow run stays queued forever | No idle self-hosted runner available, or it's registered to the wrong repo | Confirm **Idle** status in Settings → Actions → Runners; re-run `config.sh` if it was registered against a different repo/org |
| A job ends "cancelled" with *"not acquired by Runner of type self-hosted even after multiple attempts"*, no steps, no runner name | GitHub's broker lost the job's assignment to the one runner (see `nightly.yml` above, v60); the job never ran | Nightly re-dispatches itself once and says so (⚠️). Anywhere else, re-run the failed jobs (`gh run rerun <id> --failed`) |
| `##[error]The version '3.12' ... was not found for Debian 12` | `actions/setup-python`'s manifest has no build for bare Debian (only specific GitHub-hosted OS images) — hit on this workflow's first real run | Already fixed: the workflow uses `uv python install 3.12` instead (Section 5) — if this reappears, something re-added `actions/setup-python` for a Python version step |
| A PR's workflow run sits "waiting for approval" | Expected for outside-collaborator PRs (see Security considerations above) | Review the diff, then approve manually from the PR's **Checks** tab — never approve a fork PR's run without reading its workflow-file changes first, since that file itself is part of the diff |
| `uv pip install ".[dev]"` fails with a fastapi/uvicorn conflict | `pyproject.toml`'s `[tool.uv] override-dependencies` didn't get picked up | Confirm the install used `uv`, not plain `pip` — the workflow's `.venv/bin/uv pip install` step, not `.venv/bin/pip install` |
| `pytest` fails on a fresh runner but passed locally | Dependency versions drifted between the runner's fresh venv and a stale local `backend/.venv` | Trust the runner — recreate the local venv (`rm -rf backend/.venv && uv venv` equivalent) and compare |
| Runner works, but a *new* test needs real Postgres/Redis/ffmpeg | Expected — the current suite deliberately avoids needing any of these (see Section 5) | Add a GitHub Actions service container or point at the host's existing Postgres, scoped to that new test only |
| `summary` fails with "artifact not found" | The `pytest` job never reached one of its three "Upload ..." steps (e.g. it failed before `mkdir -p test-reports`, or the whole job was cancelled) | Check the `pytest` job's own logs first — this is a downstream symptom, not the root cause |
| Job summary is missing but the artifact download succeeded | `junit_to_summary.py` itself errored (bad XML, wrong path) | Check `summary`'s "Publish backend test detail" step logs directly — it's `|| true`'d so the job stays green even here, which trades a hard failure for needing to actually look |
| `report.ods`/`report.html` artifacts missing but `junit.xml` is there | `pytest-html`/`pytest-excel` not installed — `uv pip install` used `.[dev]` instead of `.[dev,report]` | Confirm the "Install Python 3.12 and dependencies" step installs the `report` extra, not just `dev` |
| `report.ods` exists but a spreadsheet program can't open it / errors | Missing `odfpy` — without it, pandas would raise at write time rather than silently writing an xlsx file with the wrong extension, so this should fail loudly in the `pytest` job, not show up as a bad download | Confirm `odfpy` is listed in `backend/pyproject.toml`'s `report` extra |
| Manually inspecting a run's artifacts with `gh run download` extracts `report.ods` into loose files (`content.xml`, `mimetype`, `META-INF/`...), or `gh run download -n junit.xml`/`-n report.html` fails outright with `zip: not a valid zip file` | **`gh` CLI tooling quirk, not a workflow bug** — `gh run download` unconditionally tries to unzip every downloaded artifact; `actions/upload-artifact`'s `archive: false` (used by all three of this workflow's artifacts) stores the raw file as-is, which either isn't a zip at all (`junit.xml`, `report.html` → outright failure) or, for `report.ods` specifically, *is* a zip internally (ODF's own container format) → `gh` unzips one level too many and hands you its internal XML parts instead of the file itself. Confirmed by reading the real `summary` job's own log — `actions/download-artifact@v8` correctly logs `Downloading raw file (non-zip)` and leaves all three files intact; this only bites a human re-downloading via the CLI afterwards, not the pipeline itself | Use the **web UI**'s per-artifact download link instead (Actions → run → Artifacts) — that gives a real `.zip` containing the untouched file, one normal unzip away from `report.ods`/`report.html`/`junit.xml`. If scripting this, fetch `GET /repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip` directly (e.g. via `gh api ... > file.zip`) and unzip it yourself exactly once, rather than `gh run download` |
