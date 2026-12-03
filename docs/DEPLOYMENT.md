# Deploying spotdl-web to the Debian 12 host

Target host: **192.168.100.200** (Debian 12 "bookworm"), reachable on the local network.
The real deploy checkout lives at **`/mnt/raid1/spotdl-web`** — this diverges from earlier
versions of this doc, which described `/opt/spotdl-web`; corrected here rather than moved,
since moving a live deploy directory isn't worth the churn. Likewise `DOWNLOADS_DIR` on this
host is `/home/vb2007/spotdl`, not the `/srv/spotdl-web/downloads` this doc originally
suggested — the two paths below don't have to match yours if you're setting up a *new* host,
they're documented here as ground truth for *this* one.

**As of v21, deployment is automated** — see [Automated deployment](#automated-deployment-v21)
below, the primary path now. The manual steps further down (originally "Upgrading an existing
deployment to v12") remain as the fallback for when the pipeline itself needs debugging, or
for a genuinely fresh host.

Ports are intentionally **not** exposed beyond the host's loopback interface (see
[Firewall / network notes](#firewall--network-notes)) — the locked decision is Cloudflare
Tunnel as the only ingress, ever. Verification happens over SSH or through the tunnel
itself, not by curling the LAN IP directly.

Run every command below on the target host (`ssh <you>@192.168.100.200`) unless marked
otherwise.

---

## Automated deployment (v21+)

Every merge into `main` (that bumped the version — see `CLAUDE.md`'s versioning rule) flows
through one GitHub Actions run, "Release & Deploy", on the self-hosted runner on this same
host: **checks → release → publish & deploy** as jobs of that run (v49). The last of those pulls the freshly-published
`ghcr.io/vb2007/spotdl-web-backend`/`-frontend` images onto `/mnt/raid1/spotdl-web` and
restarts the stack, with a pre-migration `pg_backup.sh` run and automatic rollback if the new
stack doesn't come up healthy. Full pipeline detail, GHCR package layout, idempotency, and
every manual-recovery lever live in **`docs/RELEASE_PIPELINE.md`** — this doc doesn't duplicate
that, only what's specific to this host.

### Before merging a version that adds a required env var

> ⚠️ **A new `${VAR:?}` in a compose file must be in this host's `/mnt/raid1/spotdl-web/.env`
> before the version that adds it is merged.** Otherwise its deploy stops at the preflight,
> naming the missing variable, with nothing on the host changed: the release is cut, but
> production stays on the old version until the key is added and the failed jobs are re-run.
> That PR lists the key and the value production needs under **"Deploy notes"**. The whole
> checklist, templates and CI drift check included, is
> [`docs/RELEASE_PIPELINE.md`, "Adding a required env var"](RELEASE_PIPELINE.md#adding-a-required-env-var);
> the recovery when it's missed is "A deploy needs a new `.env` variable" under
> [Rollback / recovery](#rollback--recovery-v21-v33).

**Deploying a branch before merging its PR:** the "Publish & Deploy" workflow also accepts
`workflow_dispatch`, so you don't have to merge first to try something on the real host:

```bash
gh workflow run "Publish & Deploy" --repo vb2007/spotdl-web -f ref=<branch-or-tag-or-sha>
```

This builds a throwaway `manual-<short-sha>` image (never `:latest`, so a plain
`docker compose pull` never picks it up by accident) and deploys it immediately — always, with
no skip/idempotency checks, since it's an explicit on-demand request. It stays until the next
release is deployed, or until `gh workflow run "Release & Deploy" -f redeploy=true` puts the
current release back (v49; an unbumped merge no longer does).

**Manual fallback**, if the pipeline itself is broken and you need to get a specific known-good
version running directly:

```bash
cd /mnt/raid1/spotdl-web
git fetch origin --tags
git checkout --detach v2.21.0   # or whatever tag/commit you need
sed -i 's/^IMAGE_TAG=.*/IMAGE_TAG=2.21.0/' .env   # match the tag, no leading "v"
./scripts/pg_backup.sh
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
```

If GHCR itself is unreachable, build from source instead of pulling — see the local-build
commands in §4 of
[Upgrading an existing deployment](#upgrading-an-existing-deployment-manual-fallback) below.

---

## Upgrading an existing deployment (manual fallback)

### 1. Pull the merged code

```bash
cd /mnt/raid1/spotdl-web
git pull origin main
```

### 2. Update `.env`

Diff your existing `.env` against `.env.example` and add whatever's new for v12:

| Key | What to set it to |
|---|---|
| `FRONTEND_ORIGINS` | `https://spotdl.vb2007.hu` (see §4 below — same-origin in prod, but still worth setting correctly as the fallback allowlist) |
| `UPSTREAM_OAUTH_CLIENT_ID` (v73, required) | `spotdl`: spotdl's client at vb2007.hu-api's identity provider ("Sign in with vb2007.hu"), registered in that API's `OAUTH_CLIENTS` with the redirect URI `https://spotdl.vb2007.hu/login/callback` (`FRONTEND_ORIGINS`' first entry plus `/login/callback`, matched exactly), scopes `["submit"]` and `accountStatus: true`. Compose refuses to render without it |
| `UPSTREAM_OAUTH_CLIENT_SECRET` (v73, required) | That client's secret, the one whose SHA-256 is its `secretHash` upstream (made with vb2007.hu-api `docs/oauth.md`'s one-liner; the upstream keeps only the hash). A wrong one: sign-ins answer "unavailable" and `api` logs `Upstream refused spotdl's client credentials`, and after 10 of those the upstream locks this address out for 15 minutes at a time, so sign-ins answer "too many attempts" and `api` logs `Upstream token exchange rate-limited … (check UPSTREAM_OAUTH_CLIENT_ID/_SECRET)` |
| `DOWNLOADS_DIR` | A real host path, e.g. `/home/vb2007/spotdl` (this host's actual value) — read only by `docker-compose.prod.yml`, see §3 |
| `LIBRARY_DIR` (v28) | A real host path for the actual music library the sort & move sweep (on `worker-expand` since v34.1; `worker-meta` mounts it too, for `reconcile_disk`) writes into and `web` serves file downloads from read-only — e.g. `/mnt/raid1/media/music` (this host's actual value since 2026-10-11; before that it was the empty test folder `/mnt/raid1/media/test`). `docker-compose.prod.yml`'s `${LIBRARY_DIR:?...}` crash-loops the stack at `up` time if this is unset, by design. See the new "Set up the library directory" step below §3 |
| `STALE_TRACK_AFTER_SECONDS` | Leave at the `.env.example` default (`1800`) for real production use — see §7's restart-survival test for why you might *temporarily* lower it during verification |
| `YOUTUBE_PLAYER_CLIENTS` (v31.1, v54.2) | Optional; `app/config.py` defaults to `default` (yt-dlp's own client choice), the same as `.env.example`. v54.2 moved off v31.1's `android,web,mweb`, which by 2026-10 got no audio-only stream (GOTCHAS v54.2). Retune only if a yt-dlp player client starts failing |
| `MATRIX_HOMESERVER_URL` / `MATRIX_ACCESS_TOKEN` / `MATRIX_ROOM_ID` (v36) | Optional; unset means app alerts are off. See [App alerts](#app-alerts-v36) |
| `UPSTREAM_STATUS_SYNC_SECONDS` (v74) | Optional; unset is `300` (`0` under `SPOTDL_ENV=dev`), and `0` turns the sync off. See [vb2007.hu's account state](#adding-a-second-or-third-user-v17-managed-in-users-since-v69) below. Needs `"accountStatus": true` on the `spotdl` client in vb2007.hu-api's `OAUTH_CLIENTS` |

A key a newer version *requires* (`${VAR:?}` in a compose file) has to be here before that
version is merged: see [the callout above](#before-merging-a-version-that-adds-a-required-env-var).
If it isn't, the deploy's preflight names it before anything on the host moves; see "A deploy
needs a new `.env` variable" under [Rollback / recovery](#rollback--recovery-v21-v33).

**No longer needed:** a `frontend/.env` file, and a manual `alembic upgrade head` step —
both are now automatic (see §4 and §5 below). If you have a leftover `frontend/.env` from
an earlier version, it's harmless but no longer read by anything; safe to delete.

### 3. Migrate the downloads directory (one-time, before first boot with the new bind mount)

`docker-compose.prod.yml` switches `worker-dl`/`worker-meta`/`worker-expand`'s `/downloads` mount from the
base file's Docker-managed named volume to a real host directory — so downloaded files
are directly browsable/backup-able and survive `docker compose down -v`. This must happen
**before** the first `up` against the new compose files, or `reconcile_disk()` will find
the (correctly) empty new directory, refuse to prune (a v12 safety guard added
specifically for this), and log an error rather than silently deleting your dedup ledger —
but you still need to actually move the files over for downloads to keep working without
re-fetching everything.

```bash
# Confirm the exact volume name first -- it's <project-name>_downloads, and the project
# name is derived from the compose project (normally the directory name, "spotdl-web").
docker volume ls | grep downloads

sudo mkdir -p /home/vb2007/spotdl   # or wherever you're pointing DOWNLOADS_DIR
docker run --rm \
  -v spotdl-web_downloads:/from \
  -v /home/vb2007/spotdl:/to \
  alpine sh -c 'cp -a /from/. /to/ && echo "copied $(ls /to | wc -l) entries"'

# Non-root containers (v12) run as uid/gid 1000 by default (backend/Dockerfile's
# APP_UID/APP_GID build args) -- chown to match, or worker-dl/worker-meta/worker-expand will
# get permission-denied writing new downloads.
sudo chown -R 1000:1000 /home/vb2007/spotdl
```

If your deploy user ended up with a different uid than 1000 and you'd rather match that
than chown the directory, rebuild with `--build-arg APP_UID=<uid> --build-arg
APP_GID=<gid>` on the backend image instead — see step 4's local-build commands.

**`LIBRARY_DIR` (v28)** is a separate, second bind mount — the real music library
(`docker-compose.prod.yml` maps it to `/mnt/raid1/media/music` in `worker-meta` and `worker-expand`
read-write, and in `web` and `worker-dl` read-only; v38: the dedup gate on `worker-dl` must see
moved files) that the admin-only sort & move sweep moves completed downloads into. Unlike
`DOWNLOADS_DIR`, there's no one-time volume migration here — it's your existing library directory,
set once in `.env`. It still needs the same uid 1000 write access, or the sweep's `copy_verify`
fails every row with a permission error:

```bash
sudo chown -R 1000:1000 <LIBRARY_DIR>   # only if it isn't already owned by that uid/gid
```

The folder template (`{artist} - {album} - ({year})` by default), the quarantine toggle, and the
quarantine directory are **admin settings**, not env vars — configured post-deploy from `/settings`
(`app_settings.get_library_settings`'s get-or-create defaults apply until an admin changes them),
the same pattern as v13's output-config settings. `LIBRARY_DIR`/`.env` only decides *where the bind
mount points*, never the folder layout inside it.

Confirm both mounts landed correctly after `up`: `docker compose exec worker-meta ls -la /downloads
/mnt/raid1/media/music` should show the real library's existing folders, writable by the container.

**Changing `LIBRARY_DIR` later** (2026-10-11: test folder → live library) is an `.env` edit plus a
recreate, always with the production overlay:

```bash
sed -i 's|^LIBRARY_DIR=.*|LIBRARY_DIR=/mnt/raid1/media/music|' .env
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec worker-dl ls /mnt/raid1/media/music | head -3
```

Never run `up` with only `-f docker-compose.yml` here: without the overlay, compose builds local
images, creates empty `spotdl-web_library`/`spotdl-web_downloads` named volumes instead of the bind
mounts, and fails on the network cloudflared still holds, leaving the app stopped (see
`docs/GOTCHAS.md`'s v38 entry). The app never deletes or overwrites anything under the library: the
sweep skips an existing destination, and every `unlink` acts on the `/downloads` copy.

### 4. Bring up the stack with the production overlay

```bash
cd /mnt/raid1/spotdl-web
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build
```

(2026-10-19, v48: this used to read `up -d --build`. Since v21 the overlay swaps every service's
`build:` for a GHCR `image:` at `.env`'s `IMAGE_TAG` (`build: !reset null`), so `--build` builds
nothing.) **GHCR unreachable?** Build both images locally under the exact tags the overlay
expects, the same way `publish-deploy.yml`'s `publish` job does, then `up` without `pull`:

```bash
TAG="$(grep -E '^IMAGE_TAG=' .env | tail -n1 | cut -d= -f2-)"
docker build -t "ghcr.io/vb2007/spotdl-web-backend:$TAG" ./backend    # + --build-arg APP_UID=/APP_GID= if needed
docker build -t "ghcr.io/vb2007/spotdl-web-frontend:$TAG" --build-arg PUBLIC_API_BASE_URL= ./frontend
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build
```

This is a different invocation from pre-v12 versions in three ways:
- **`-f docker-compose.prod.yml`** is new — carries resource limits, the `DOWNLOADS_DIR` and
  `LIBRARY_DIR` bind mounts from step 3, the GHCR image tags (v21) and the IPv6 network (v29).
- **`--profile tunnel`** now actually starts `cloudflared` for real, using the
  `CLOUDFLARE_TUNNEL_TOKEN` already sitting in `.env` from earlier testing.
- You no longer need a separate `frontend/.env` before this — `web`'s `PUBLIC_API_BASE_URL`
  build arg defaults to `""` (same-origin, see §5), baked in by `docker-compose.yml`
  itself. A fresh checkout can run this command with zero additional frontend config.

**Do not** add `-f docker-compose.override.yml` — that file is dev-only (bind-mounted
source, hot reload) and was never meant to run here; omitting `-f` for it (as above) is
correct, not an oversight.

A new **`migrate`** service now runs `alembic upgrade head` automatically and every other
service waits for it to exit `0` before starting — the old manual "confirm Alembic wiring"
step from earlier versions of this doc is gone; it happens on every `up` now, on its own.

### 5. Configure the Cloudflare Tunnel (Zero Trust dashboard)

Ingress is same-origin: the `web` container's nginx serves the built frontend *and*
reverse-proxies `/api/*` to the `api` service internally (see `frontend/nginx.conf`) — so
the tunnel only needs to know about **one** service, `web`, not two. There is no path
rule to get right in the dashboard.

1. Go to [the Zero Trust dashboard](https://one.dash.cloudflare.com/) → **Networks →
   Tunnels**.
2. Open the tunnel whose token is already in this host's `CLOUDFLARE_TUNNEL_TOKEN`.
3. **Public Hostname** tab → **Add a public hostname**.
4. Subdomain: `spotdl`, Domain: `vb2007.hu` (→ `spotdl.vb2007.hu`).
5. Service **Type: HTTP**, **URL: `web:80`** — the compose service name and nginx's
   internal port; `cloudflared` reaches it over the compose network the same way it
   already reaches `api` today, never `localhost`.
6. Save. DNS + the edge certificate can take a minute to become reachable.

Optional but recommended, since this makes the app genuinely internet-reachable with no
other gate in front of it:
- A **Cache Rule** bypassing cache for `spotdl.vb2007.hu/api/*` (extensionless paths are
  already unlikely to be cached by Cloudflare's default rules, but this makes it explicit
  rather than relying on that default).
- A **Rate Limiting** rule on `spotdl.vb2007.hu/api/auth/login` (e.g. 5 requests/minute per
  IP) — there's no rate limiting anywhere in the app itself, and this endpoint proxies
  credentials to the upstream auth API.

### 6. Verify

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
```

Expect every service `healthy` except `beat` (deliberately has no healthcheck — see its
comment in `docker-compose.yml`) and `migrate`/`cloudflared` (one-shot / no healthcheck
defined). If anything is `unhealthy`, `docker compose logs <service>` — output is now
structured JSON (v12), so `docker compose logs api | jq .` is worth doing over raw
scrollback. `docker compose logs` only reaches back to the last deploy (a deploy recreates every
container); for anything older, `scripts/prod_logs.sh`, see [Logs](#logs-v60).

From the host:
```bash
curl -s http://localhost:8000/api/health
```
Expect `{"status":"ok"}`.

Through the real tunnel, from your own machine (not the host):
```bash
curl -I https://spotdl.vb2007.hu/login   # expect 200, not 404 -- see the SPA-fallback note below
curl -N https://spotdl.vb2007.hu/api/stream --max-time 20   # expect a ": heartbeat" line within ~15s (requires a valid session cookie to get past auth -- a 401 with no heartbeat is still a meaningful check that the proxy itself is reachable)
```

`GET /login` returning `200` instead of `404` is a real, previously-shipped bug this
version fixes (stock nginx has no route for the extensionless `/login` path to the
prerendered `login.html` file) — worth confirming explicitly, not assuming.

Both bind mounts, present and writable by the container user (v28):
```bash
docker compose exec worker-meta ls -la /downloads /mnt/raid1/media/music
```
Should show the real library's existing artist/album folders, not an empty directory —
an empty result here with real ledger rows already in the database means `LIBRARY_DIR`
or `DOWNLOADS_DIR` is misconfigured in `.env`, not that the library is actually empty.

---

## Ongoing maintenance

- **Backups**: install the cron job below once; see [Backups](#backups) for the restore
  drill you should also do at least once to actually trust it.
  ```bash
  crontab -e
  # add:
  0 3 * * * /mnt/raid1/spotdl-web/scripts/pg_backup.sh >> /home/vb2007/spotdl-web-pg-backup.log 2>&1
  ```
- **`cloudflared` image**: deliberately left on a floating tag (see its comment in
  `docker-compose.yml`) since Cloudflare periodically deprecates old client versions.
  Re-pull it every so often rather than letting it silently age:
  ```bash
  docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel pull cloudflared
  docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d cloudflared
  ```
- **Disk/image pruning**: `.github/workflows/publish-deploy.yml`'s `deploy` job already runs
  `docker image prune -f` / `docker builder prune -f --keep-storage 5GB` after every successful
  automated deploy (v21) — the periodic manual check below is now a belt-and-suspenders
  fallback, not the only thing keeping this in check:
  ```bash
  docker system df
  docker image prune -f
  docker builder prune -f --keep-storage 5GB
  ```

### Logs (v60)

Every production container logs to the host's **journald** (`docker-compose.prod.yml`, a
`logging: driver: journald` on every service, tagged with the container name and the compose
project/service labels). Before v60 they used the base file's `json-file`, whose files live in
the container's own directory and go with it, so a deploy (which recreates every container)
erased everything before it, and an alert that never arrived (O1, 2026-10-18) couldn't be traced.
Lines from that json-file era weren't migrated and are gone. Local dev keeps json-file.

- **Read across deploys**, on the host:
  ```bash
  cd /mnt/raid1/spotdl-web
  scripts/prod_logs.sh 24                 # every service, the last 24 hours
  scripts/prod_logs.sh 6 worker-dl beat   # just these services
  PROD_LOGS_OPTS="-p err" scripts/prod_logs.sh 48   # stderr only (priority 3), two days
  ```
  It filters journald on the `COM_DOCKER_COMPOSE_PROJECT`/`_SERVICE` fields, so containers
  replaced by a deploy are included. `docker compose logs <service>` still works, for the
  current containers only.
- **Access.** Docker's entries are in the system journal, which `vb2007` can't read: it's in
  neither `systemd-journal` nor `adm`. Once (then log in again):
  `sudo usermod -aG systemd-journal vb2007`. Until then the script falls back to `sudo -n
  journalctl` when that works, and otherwise says what to do.
- **Retention.** journald's own, host-wide; this app adds no rotation of its own. The journal is
  persistent here (`/var/log/journal` exists, so it survives reboots too) and
  `/etc/systemd/journald.conf` sets nothing, so the defaults apply: at most 10% of the root
  filesystem and never more than 4 GiB (`SystemMaxUse`), while keeping 15% of it free, also
  capped at 4 GiB (`SystemKeepFree`), and no age limit. On 2026-10-27 the whole journal took 2.0 GiB and reached
  back to 2026-07-11, while this stack wrote about 0.7 MB of logs a day (`docker compose logs
  --since 24h`, all services), so its share is negligible and the window is months, set by
  everything else on the host. To pin it, set `MaxRetentionSec=` and/or `SystemMaxUse=` in a
  drop-in (`/etc/systemd/journald.conf.d/`) and `sudo systemctl restart systemd-journald`; that
  applies to every service on the host, so check with the other apps' needs first.
- **Two deploys to see it work.** The first deploy with journald can't show anything from before
  itself (that was json-file); from the second one on, `prod_logs.sh` reaches back past each
  deploy.
- **Who can read them.** json-file logs were readable only through docker (root-equivalent); the
  journal is readable by every member of `systemd-journal` and `adm` too. On this host that's
  nobody but root until `vb2007` is added.
- **If journald stalls.** Docker's default log `mode` is blocking: a journald that stops reading
  (a hung or restarting `systemd-journald`) makes the containers' writes to stdout block until it
  recovers. Left at the default on purpose, since `non-blocking` drops lines under pressure,
  which is what this change is meant to stop.
- **Rate limit.** journald drops a flood above 10 000 messages per 30 s per unit, and every
  container's output arrives through `docker.service`, so all journald-logging containers share
  one budget. This stack writes a few thousand lines a day; a dropped burst shows up in the
  journal as "Suppressed N messages from docker.service".

### Memory limits (v72.1)

`docker-compose.prod.yml` caps every long-running service (the one-shot `migrate` has no limit).
Docker gives each capped container a swap allowance equal to its limit by default, but **the limits are sized to fit without swap**: this host's swap
fills (975/975 MiB on 2026-11-26), and then each limit is a hard RAM cap. Before v72.1,
`worker-meta`'s boot peaked at 827 MiB against 768M and only fit while swap had room. On
2026-11-26 it OOM-looped through a deploy and its rollback (docs/GOTCHAS.md, v72.1).

- **Spot an OOM loop:** a container whose `RestartCount` keeps climbing, with `oom` events:
  ```bash
  docker inspect -f 'restarts={{.RestartCount}} health={{.State.Health.Status}}' spotdl-web-worker-meta-1
  docker events --since 30m --until "$(date +%s)" --filter container=spotdl-web-worker-meta-1 --filter event=oom
  ```
- **Read a container's real peak** (the cgroup's high-water mark since it started; cgroup v2):
  ```bash
  C=$(docker inspect -f '{{.Id}}' spotdl-web-worker-meta-1)
  cat /sys/fs/cgroup/system.slice/docker-$C.scope/memory.peak   # bytes
  ```
  Expect about 570–620 MiB for `worker-meta` since v72.1, and about 220 MiB for `beat`.
- **Stopgap for a loop** (a rollback target older than `6.72.1` still has the heavy probe): raise
  the running container's limit in place. It lasts until the next recreate, a deploy included:
  ```bash
  docker update --memory 2g --memory-swap 2g spotdl-web-worker-meta-1
  ```

---

## Rollback / recovery (v21, v33)

The automated pipeline (`.github/workflows/publish-deploy.yml`) rolls back on its own when a
fresh deploy fails its health gate. Since v33 that rollback restores the previous release's
**commit and `IMAGE_TAG` together** (from `/mnt/raid1/spotdl-web/.last-good`), and it refuses to
start the old stack at all when the failed deploy already migrated the database past what the old
image knows. `docs/RELEASE_PIPELINE.md`, "Rollback", has the exact semantics. Every failure, and
every real deploy, posts to the Matrix room ([Matrix alert bot](#matrix-alert-bot-v33) below), so
you hear about it. This section is for recovering **by hand**: when the workflow itself can't run,
or when it stopped and told you to come here.

**Where things stand after a failed run.** The run's **Summary** step prints the deploy
checkout's `HEAD`, the `.env` `IMAGE_TAG` line, `.last-good` and `compose ps`, so you can read
the host's state from the Actions page without SSHing in. The Matrix message says which of these
happened:

| Rollback says | What it means | What to do |
|---|---|---|
| not needed | The preflight (or the backup) failed before anything on the host moved. | Fix the cause, typically a missing `.env` variable named in the log (see "A deploy needs a new `.env` variable" below), then re-run the failed jobs. |
| succeeded | The old commit + tag are back up and healthy. The run is still red, because the deploy failed. | Investigate at leisure, fix, re-run the failed jobs. |
| succeeded, back on … the pre-deploy version | v33.1 fallback: the database was ahead of `.last-good`, so the rollback returned to what was running before the deploy (typically a `manual-*` dispatch) instead. `.last-good` is unchanged. | As above. The host is on the pre-deploy build (usually a `manual-*` dispatch) until the next real release. |
| refused | The database is **ahead** of the rollback image. The failed deploy's checkout and containers were left exactly as they were. | "The database is ahead of the rollback image" below. |
| not started | The rollback stopped before moving anything (no rollback target recorded). The failed deploy is still in place. | Read the log, then roll back manually if needed. |
| not started (guard error) | The migration guard couldn't compare revisions (the rollback commit unreadable, Postgres unreachable, the old image unpullable, a compose error, or the new `migrate` still running after 5 minutes), so it started nothing. Since v60 a release that changed `networks:` normally doesn't end here (the guard's probe joins the live network instead of recreating it); if it still does, the error says the probe ran on that network, and the recovery is `down` (no `-v`) first, then the manual rollback below. The checkout and containers were left as they were. | Read the guard's error in the log, fix it, then re-check the guard by hand (below) before rolling back manually. |
| failed | The rollback itself broke part-way. The stack may be down. | "Roll back to a known-good version manually" below, to the target the message names (`.last-good`, or the pre-deploy version if it says so). |
| not needed, the new version passed its health gate | A step after the health gate failed (writing `.last-good`, say). The new version is up. | Check the Summary; `.last-good` may still name the previous release. |
| UNKNOWN, the deploy job reported nothing | The deploy job produced no step outcomes (the runner died, the host rebooted, a cancel before it started). | Check the host's state (HEAD, `IMAGE_TAG`, `compose ps`) before doing anything. |
| not attempted, the host may be mid-deploy | The deploy step started but no rollback ran: the run was cut off before the rollback step could start. | Check the Summary's state, then roll back manually if needed. |

**A deploy needs a new `.env` variable** (the preflight failed, naming it): add it to
`/mnt/raid1/spotdl-web/.env`, with the value the version's PR lists under "Deploy notes", then
re-run the failed run's **failed jobs** (`gh run rerun <id> --failed`; "Re-run all jobs" re-runs
`plan`, which finds the tag and deploys nothing since v49). Nothing else on the host needs undoing: the
preflight runs before the backup, the checkout and `IMAGE_TAG` ever move.

**Roll back to a known-good version manually.** `.last-good` holds the last release that came up
healthy:
```bash
cd /mnt/raid1/spotdl-web
cat .last-good                     # IMAGE_TAG=<tag> and COMMIT=<sha>
# No .last-good yet (before the first release-mode run after v33)? Pick the release instead:
#   COMMIT=$(git rev-list -n1 v<version>)   IMAGE_TAG=<version>   (no leading "v")
git fetch origin --tags
git checkout --detach --force <COMMIT from .last-good>
git reset --hard <COMMIT from .last-good>
sed -i "s/^IMAGE_TAG=.*/IMAGE_TAG=<IMAGE_TAG from .last-good>/" .env
# Before starting anything: is the database ahead of this image? (the guard is new in v33, so
# take it from main). Exit 3 = stop here and follow "The database is ahead" below.
# If the failed release changed `networks:` (v60), its stack holds a network this commit's files
# define differently, and the guard fails with "has active endpoints": take it down first
# (no -v, the data stays; the site is down until the `up` below), then run the guard.
#   docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel down
git show origin/main:.github/scripts/migration_guard.sh > /tmp/migration_guard.sh
bash /tmp/migration_guard.sh "$PWD"
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel pull
# --force-recreate (v60): after a network change, a container `up` wouldn't otherwise recreate
# (the pinned redis, cloudflared) comes back without its service name, and nothing resolves it.
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build --remove-orphans --force-recreate
bash .github/scripts/wait_for_stack_health.sh "$PWD" 420
```
Always move the commit and the tag **together**. Afterwards, if you recovered by hand onto a
*newer* healthy release than `.last-good` names, update it (`IMAGE_TAG=<tag>` and
`COMMIT=<sha>`), since only a release-mode run writes it. An old image under new compose files (or the
reverse) is exactly what broke the 2026-09-27 recovery.

**The database is ahead of the rollback image** (the migration guard refused, v33). The failed
deploy's `migrate` already upgraded the schema, so the old image's own `migrate` would refuse the
unknown revision and nothing would start. Alembic downgrades are never run automatically, by
design. You have two ways out, and a third for a data-only revision:

1. **Roll forward (usually better):** fix the failure on a branch and deploy that. The schema
   stays where it is, so no data is lost. Use this whenever the migration itself was fine and
   something else broke.
2. **Restore the pre-deploy backup, then roll back.** The run log prints its path as
   `Pre-deploy pg_backup: /mnt/raid1/spotdl-web/backups/spotdlweb_<timestamp>.dump` (`spotdl_web_…`
   before v60.1). Anything
   written to the database after that dump is lost (downloads recorded since the deploy started),
   so prefer this only when the migration itself is the problem.
   Restore into an **emptied** schema, not with `pg_restore --clean` over the live one:
   `--clean` only drops what is *in* the dump, so the tables, enum types and indexes the failed
   migration created would survive, and the next roll-forward's `migrate` would fail on
   "already exists".
   ```bash
   cd /mnt/raid1/spotdl-web
   DUMP=/mnt/raid1/spotdl-web/backups/spotdlweb_<timestamp>.dump   # from the run log
   docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel down
   # DATABASE_URL is written for the containers: drop the +psycopg suffix, and the host reaches
   # the host-native Postgres as localhost, not host.docker.internal (same as pg_backup.sh).
   DB_URL="$(grep -E '^DATABASE_URL=' .env | tail -n1 | cut -d= -f2- \
     | sed -e 's/postgresql+psycopg:/postgresql:/' -e 's/host\.docker\.internal/localhost/')"
   pg_restore --list "$DUMP" | head    # sanity: the dump is readable, before anything is dropped
   psql "$DB_URL" -v ON_ERROR_STOP=1 -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION CURRENT_USER;'
   pg_restore --no-owner --exit-on-error --dbname="$DB_URL" "$DUMP"
   ```
   The dump recreates the `pg_trgm` extension too. This runs as the role in `DATABASE_URL`,
   which owns the database. If `DROP SCHEMA` is refused anyway, run it as `postgres` but name
   the app role as the new schema's owner
   (`sudo -u postgres psql -d spotdlweb -c 'DROP SCHEMA public CASCADE; CREATE SCHEMA public AUTHORIZATION spotdlweb;'`),
   or the restore that follows fails with "permission denied for schema public".
   Then run "Roll back to a known-good version manually" above, using `.last-good`. Its
   `migrate` finds the schema at its own revision and no-ops.
3. **A data-only revision whose downgrade is a no-op: step `alembic_version` back, then roll
   back.** Some revisions change no schema and leave data the older code reads fine; v48's
   `cab1bff456eb` (it relinks ledger rows stranded by pre-v48 sweeps) is one. Then nothing is
   lost: downgrade to the rollback image's head with the failed version's image (only it knows
   the newer revision; the downgrade only rewrites `alembic_version`), then run "Roll back to a
   known-good version manually" above, whose guard now passes. `IMAGE_TAG=` on the command line
   overrides `.env`, so this works whether the checkout is still on the failed deploy or you
   already moved it to `.last-good` (the guard's exit 3 sends you here). A later roll-forward
   re-runs the revision, which repairs only what's still in its shape (rows a rolled-back sweep
   stranded again, say).
   ```bash
   cd /mnt/raid1/spotdl-web
   IMAGE_TAG=4.48.0 docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm \
     --no-deps migrate alembic downgrade d2f7a9c4e1b8   # v48's cab1bff456eb → v4.47.x's head
   ```

   **If a `manual-*` dispatch ran a migration since `.last-good` was written**, the database was
   already ahead of `.last-good` *before* this deploy, so the pre-deploy backup is ahead too and
   restoring it doesn't help on its own. Since v33.1 the pipeline handles the common case itself:
   it falls back to the version that was running before the deploy (the dispatch) when that one
   was healthy, isn't the build that just failed, and knows the schema. The message then reads
   "back on `manual-<sha>`: the pre-deploy version". When it refuses anyway, its detail line says
   why, and the pre-deploy commit + tag are in the run log ("Deploy checkout HEAD" / "Deployed
   IMAGE_TAG"):
   - **"…and of the pre-deploy version X too"**: this deploy's own `migrate` moved the schema, so
     the pre-deploy backup is exactly at the pre-deploy version's schema. Restore it (above),
     then roll back by hand to the **pre-deploy commit + tag**, not `.last-good`, or roll
     forward.
   - **"couldn't be checked"** (image unpullable, Postgres blip): the pre-deploy version may well
     be compatible. Re-check it by hand with the guard, then put it back by hand.
   - **"no fallback: … wasn't healthy, or wasn't what was running" / "… is the build that just
     failed"**: there's no good version to return to automatically. Roll forward, or restore and
     go back to the last version you know worked. Mind which backup: if an *earlier* failed run
     left this broken version up, this run's pre-deploy dump is already ahead of `.last-good`;
     the earlier run's dump (its log names it) is the one from before the schema moved.
   - **No detail at all**: the usual case, where the version running before the deploy *was*
     the rollback target: `.last-good`, or, before the first release-mode run wrote it, the `.env`
     tag + HEAD (also when `.env` had no `IMAGE_TAG`). This deploy's `migrate` moved the schema: restore the backup and roll back to
     the rollback target the message names (above).

You can re-check the guard by hand before starting anything, with the checkout and `.env`
already on the rollback commit and tag. The guard is new in v33, so take it from `main` rather
than the checkout, which may predate it:
```bash
cd /mnt/raid1/spotdl-web
git show origin/main:.github/scripts/migration_guard.sh > /tmp/migration_guard.sh
bash /tmp/migration_guard.sh "$PWD"   # exit 0: safe to start; 3: the database is still ahead
```

**The very first automated deploy fails** (nothing recorded to roll back to; the workflow says so
explicitly and exits non-zero rather than guessing): fix the underlying cause and re-run the
run's failed jobs, or fall back to [Upgrading an existing deployment](#upgrading-an-existing-deployment-manual-fallback)
to bring the stack up manually while you investigate.

---

## Matrix alert bot (v33)

The pipeline posts to one Matrix room on this host's Synapse: a message for any failed or
cancelled "Release & Deploy" run, manual "Publish & Deploy" dispatch or "Nightly" run, and one
for every real (release-mode) deploy that succeeded (v49). v36's app alerts reuse the same bot and room ([App alerts](#app-alerts-v36) below). This is a one-time setup, done by
the owner, since it touches the production Synapse. Until the three repository secrets exist,
the `notify` jobs print a warning and pass, so nothing breaks in the meantime.

The steps assume Synapse's client API is reachable at `https://<homeserver>` (the public URL your
Matrix clients use) and that you can run commands in the Synapse container. Adjust the container
name to match yours (`docker ps | grep -i synapse`).

1. **Create the bot user.** A plain non-admin account is enough. `register_new_matrix_user`
   ships with Synapse, and uses the `registration_shared_secret` from `homeserver.yaml`:
   ```bash
   docker exec -it <synapse-container> register_new_matrix_user \
     -c /data/homeserver.yaml --no-admin -u spotdl-bot http://localhost:8008
   # prompts for a password; store it in Vaultwarden
   ```
2. **Get the bot's access token** by logging in once. The token in the response is what the
   pipeline uses, so treat it like a password:
   ```bash
   read -rs BOT_PASSWORD   # the password from step 1, so it stays out of shell history
   # The body goes in on stdin (-d @-), so the password never appears in curl's argv, which
   # other users on this shared host could read via ps.
   # json.dumps escapes a password containing " or \ correctly.
   BOT_PASSWORD="$BOT_PASSWORD" python3 -c 'import json,os; print(json.dumps({"type":"m.login.password","identifier":{"type":"m.id.user","user":"spotdl-bot"},"password":os.environ["BOT_PASSWORD"],"initial_device_display_name":"spotdl-web pipeline"}))' \
     | curl -sS -X POST "https://<homeserver>/_matrix/client/v3/login" -H 'Content-Type: application/json' -d @-
   # -> {"user_id":"@spotdl-bot:<server>","access_token":"syt_...","device_id":"..."}
   ```
   Don't log the bot out afterwards: logging out revokes this token.
3. **Create the room** from your own account in Element: a new private room, for example
   "spotdl-web alerts", with **end-to-end encryption off**. The pipeline sends plain HTTP API
   messages and does no encryption, so it can't post legibly to an encrypted room. Then invite
   `@spotdl-bot:<server>`.
4. **Get the room id**: Element → room settings → **Advanced** → "Internal room ID", shaped like
   `!AbCdEf123:<server>`. Not the `#alias`.
5. **Join the room as the bot**, which accepts the invite:
   ```bash
   read -rs BOT_TOKEN   # the access_token from step 2
   # -H @file reads the header from a file, here a process substitution (printf is a builtin, so
   # the token never appears in any argv).
   curl -sS -X POST -H @<(printf 'Authorization: Bearer %s' "$BOT_TOKEN") \
     "https://<homeserver>/_matrix/client/v3/join/$(python3 -c 'import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1], safe=""))' '!AbCdEf123:<server>')"
   ```
6. **Add the three repository secrets**. `gh secret set` reads the value from stdin when you
   don't pass `--body`, so the token never lands in shell history:
   ```bash
   gh secret set MATRIX_HOMESERVER_URL --repo vb2007/spotdl-web   # https://<homeserver>, no trailing path
   gh secret set MATRIX_ACCESS_TOKEN   --repo vb2007/spotdl-web   # the access_token from step 2
   gh secret set MATRIX_ROOM_ID        --repo vb2007/spotdl-web   # the !room id from step 4
   ```
7. **Send a test message** with the same sender the workflows use:
   ```bash
   export MATRIX_HOMESERVER_URL=https://<homeserver> MATRIX_ROOM_ID='!AbCdEf123:<server>' MATRIX_TXN_ID="manual-$(date +%s)"
   read -rs MATRIX_ACCESS_TOKEN; export MATRIX_ACCESS_TOKEN
   echo "spotdl-web: Matrix alert test" | python3 .github/scripts/matrix_notify.py
   # -> matrix_notify: sent (HTTP 200), and the message appears in the room
   ```

To rotate the token, log in again (step 2), update `MATRIX_ACCESS_TOKEN` (step 6), then log the
old session out from Element's **Sessions** list. To turn alerts off, delete any one of the three
secrets.

### App alerts (v36)

The running app posts to the same room, as the same bot: circuit breaker tripped / escalated /
released, a failure spike (the last N real attempts all failing with one `error_type`), a stale
beat heartbeat, and each library sweep's result. Turn them on by adding the same three values to
the host's `.env` (they're **optional**: unset means alerts are off, and the deploy preflight
passes without them):

```bash
MATRIX_HOMESERVER_URL=https://<homeserver>
MATRIX_ACCESS_TOKEN=<a token for the bot>   # ideally its own device: log in again (step 2)
MATRIX_ROOM_ID=!AbCdEf123:<server>
```

then `docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build`
so the backend services pick them up. `worker-meta` logs `alerts: Matrix alerts are on (room ...)` (or `... are
off (<names> unset)`) once at startup. Check the wiring from **/settings → Alerts → Send test
alert** (admin only). The same panel turns each category off and sets the spike threshold (default
5 in a row) and window (60 min), the beat-stale threshold (180 s) and the cooldown (60 min: an
identical alert repeats at most once per window, kept in Redis, so a restart doesn't re-fire it).
The token is never logged and never returned by the API. A failed send is logged once and dropped;
it never touches a download.

---

## One-time host setup (already done on this host — kept for reference)

### 1. Install PostgreSQL (host-native — not a container)

Postgres is deliberately **not** dockerized; it runs directly on the Debian host and
containers reach it via `host.docker.internal` (wired in `docker-compose.yml`'s
`extra_hosts`).

```bash
sudo apt update
sudo apt install -y postgresql postgresql-contrib
sudo systemctl enable --now postgresql
```

Debian 12's own repo ships PostgreSQL 15, but this host actually runs a newer major
version via the PGDG apt repo — **don't assume a version or hardcode a config path**:

```bash
psql --version
sudo -u postgres psql -c "SHOW config_file;"
sudo -u postgres psql -c "SHOW hba_file;"
```

### 2. Create the role and database

```bash
sudo -u postgres psql -c "CREATE ROLE spotdlweb WITH LOGIN PASSWORD 'changeme';"
sudo -u postgres psql -c "CREATE DATABASE spotdlweb OWNER spotdlweb;"
```

The role and the database are both **`spotdlweb`**, as on this host (checked against the host's
`.env` in v60; this section, §3's `pg_hba.conf` line and `.env.example` said `spotdl_web` until
then). Local dev's `spotdlwebtest` is owned by the same role. `app/config.py` treats `spotdlweb`,
and the old template name `spotdl_web`, as production names.

If you need to change the password later, use `\password <role>` inside an interactive
`psql` session rather than passing it on the command line — special characters (`!`,
etc., which this project's own real password contains) can't be mangled by shell quoting
or history expansion that way.

### 3. Let Docker containers reach Postgres

**Do not hardcode `172.17.0.1`** (the default bridge's gateway) — `docker compose up`
creates its own project-scoped bridge with a different subnet, and `host.docker.internal`
(via `extra_hosts: host-gateway`) is the address that actually resolves correctly
per-container regardless of which subnet Compose picked.

```bash
PGCONF=/etc/postgresql/18/main/postgresql.conf   # whatever `SHOW config_file` printed
sudo sed -i "s/^#\?listen_addresses\s*=.*/listen_addresses = '*'/" "$PGCONF"

PGHBA=/etc/postgresql/18/main/pg_hba.conf   # whatever `SHOW hba_file` printed
echo "host    spotdlweb    spotdlweb    172.16.0.0/12    scram-sha-256" | sudo tee -a "$PGHBA"
sudo systemctl restart postgresql
```

Postgres reads `pg_hba.conf` top-to-bottom, first match wins — if a broader rule already
exists above this one (this host also runs Matrix/Synapse, Vaultwarden, etc.), the
appended line is dead weight, harmless but worth checking with `sudo cat "$PGHBA"` if
something doesn't behave as expected.

### 4. Install Docker + the Compose plugin

```bash
sudo apt update
sudo apt install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg
echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"   # newgrp docker, or log out/in
```

### 5. Clone the repo

```bash
# This host actually ended up at /mnt/raid1/spotdl-web (a RAID array, not /opt) --
# pick whatever real path makes sense for your host; /opt is only this doc's example.
sudo mkdir -p /mnt/raid1/spotdl-web
sudo chown "$USER" /mnt/raid1/spotdl-web
git clone https://github.com/vb2007/spotdl-web.git /mnt/raid1/spotdl-web
cd /mnt/raid1/spotdl-web
```

### 6. Configure `.env`

```bash
cp .env.example .env
```

Fill in `DATABASE_URL`, `REDIS_PASSWORD`/`REDIS_URL`, `SESSION_SECRET`, `ALLOWED_EMAILS` (optional
since v69, an import source only: the first `migrate` copies it into the allowlist table, see "Adding
a second (or third) user" below; on a fresh install list the admin's address in it, since v72 the
admin is whoever vb2007.hu-api calls its superuser and an address with no row can't sign in to
become it),
`FRONTEND_ORIGINS`, `DOWNLOADS_DIR`, `LIBRARY_DIR` (v28 — see the
"Upgrading" section's §3 for the chown step it needs too), and `CLOUDFLARE_TUNNEL_TOKEN` — see
the "Upgrading" section above for what each should be for this app's real values, and
`.env.example`'s own comments for anything not covered there.

> **Proxy list (v07+):** `worker-meta` bind-mounts `./proxies.txt` read-only. Create it
> (`cp proxies.txt.example proxies.txt`) before bringing the stack up, or Docker creates
> an empty *directory* there instead, breaking `sync_from_file()` on boot.

### 7. Bring up the stack

Same command as the "Upgrading" section's step 4 — see there.

---

## Adding a second (or third) user (v17+; managed in `/users` since v69)

Every allowlisted person gets their own private queue and job history (`jobs.user_id`, enforced
end to end — see `CLAUDE.md`'s "Master v2 invariants").

**Since v69 the admin manages who may sign in at `/users`** (admin only; `g u`): type the address,
press Enter, and that person can sign in with their vb2007.hu account on their next attempt. No
`.env` edit, no restart, no redeploy. The app sends no invitation. Removing an address there signs
the person out everywhere at once (their open live stream included), revokes their browser-extension
keys, and holds their jobs that haven't started yet (lifecycle "held: owner removed", visible to the
admin in the "others" view); jobs already started run to the end. Their `users` row, jobs and files
stay, and adding the address again restores the same account and resumes the held jobs.
The admin is always allowed and can't be removed (v72: keyed on `users.is_admin`).

**The admin follows the upstream (v72).** `is_admin` is set from vb2007.hu-api's `isSuperuser` on
each login: `true` grants it, `false` revokes it (that user's admin pages answer 403/404 on their
next request, and an open "all users" live view closes and comes back as their own), and a failed
or odd read changes nothing. `ADMIN_EMAIL` is no longer read in production (only under
`SPOTDL_ENV=dev`); the host `.env` line is harmless, and **keep it while a rollback to a release
older than v72 is possible**: those require it and refuse to boot without it. If the admin is ever
lost, the cause is upstream: every login whose `GET /user` says `isSuperuser: false` clears the flag
again, so **the durable fix is vb2007.hu-api's `SUPERUSER_EMAIL`** (config on the upstream host),
after which that account's next login grants it, provided its address is on the allowlist (the
login reads it before the upstream's answer). `UPDATE users SET is_admin = true WHERE email =
'<address>';` only bridges until that account's next login, or (v74) the status sync's next run (at most
`UPSTREAM_STATUS_SYNC_SECONDS`) unless they're the last admin. Give the address a row on `/users` first,
or a later `isSuperuser: false` cuts it off. **Every admin is unremovable on
`/users`** (v72 keys "the admin" on `is_admin`), so an admin the upstream no longer calls a
superuser keeps admin until their next login or v74's next sync. To end it at once: add their address on `/users`
first (201 if they had no row, 409 if they had one; either way they now have one), then by hand
`UPDATE users SET is_admin = false WHERE email = '<address>';` (their open views close within 15 s,
the stream's re-check), and, to cut them off entirely, remove the address on `/users`, which ends
their sessions, holds their unstarted jobs and (v75) has their extension keys refused. A bare `UPDATE`
on an admin with no row would leave them off the list with their pending downloads untouched (their
keys are refused at their next use, the allowlist being read on every key request).

**vb2007.hu's account state reaches spotdl (v74).** Every `UPSTREAM_STATUS_SYNC_SECONDS` (300 s by
default), beat's `sync_upstream_status` (on worker-meta) asks vb2007.hu-api about every `users` row in one
client-authenticated call (`POST /oauth/accounts/status`, 200 addresses a request; never an `admin:read`
key). What it does:

- **Suspended or deleted upstream** (including an address changed upstream, which answers "no account"
  for the old one): their sessions end, their open live streams close and vb2007.hu itself refuses their
  extension keys (v75), like a removal on `/users`, but their allowlist row stays and **no job is held**: their jobs
  keep running. Their open tab goes to `/login`, which says the vb2007.hu account is suspended (a
  deleted account's: that their access was removed, so they can ask you to list a new address).
  Unsuspended upstream, they simply sign in again.
- **Their watched playlists and artists pause** while the account is suspended or gone (`users.upstream_unavailable_at`),
  so a gone account queues nothing new; they resume by themselves once the upstream says it's active
  again, or at the user's next sign-in. Their existing jobs keep running.
- **A new username** is written (a blank one never is).
- **`isSuperuser` changed**: admin is granted or revoked as a login would (v72), but **granted only to an
  address on `/users`** (the login never reads an off-list identity's flag), and never to a suspended one.
  **The sync never demotes the last admin** (it logs `is the last admin … left to their next sign-in`),
  nor ends their access: their own next sign-in applies the upstream's answer, as before v74. So a sole
  admin who changes their vb2007.hu address keeps their session: add the new address on `/users` before
  it ends (else: `INSERT INTO allowed_emails (email) VALUES ('<new address>');`, then sign in). A deleted account loses
  admin too. A demoted admin with no row on `/users` is cut off as on `/users` (jobs held, adding the
  address resumes them).
- **The mass cut-off guard:** an answer that would cut off or demote more than half the users with
  access or admin (and more than one) in one run cuts off and demotes nobody. worker-meta logs `cutting
  off none of them (the mass cut-off guard)` and the Matrix room gets an `upstream_sync` alert, again
  after each alert cooldown while it lasts. Check the upstream; if it's real, end their access by hand
  on `/users`.
- **No answer** (unreachable, `5xx`, `429`, a refused or unregistered client, a malformed body) changes
  nothing. worker-meta logs it once, then once every 10 minutes while it lasts, and after an hour of it
  the Matrix room gets one `upstream_sync` alert (when alerts are configured).

Each run logs `sync_upstream_status: N account(s) answered; … cut off, … renamed, … admin gained, …
admin lost`. **Prerequisite:** the `spotdl` client's entry in vb2007.hu-api's `OAUTH_CLIENTS` has
`"accountStatus": true` (config on the upstream host, then recreate its `api` container); without it
every run logs `the client isn't registered upstream with accountStatus: true`. **To turn it off:**
`UPSTREAM_STATUS_SYNC_SECONDS=0` in `.env`, then recreate `beat` and `worker-meta` (`docker compose -f
docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build beat worker-meta`).

**`ALLOWED_EMAILS` is import-only.** The v69 migration copied it (plus `ADMIN_EMAIL`) into the
`allowed_emails` table once, on the first `migrate` of that release; after that the app ignores
it. `api` logs one warning at startup (a count, never the addresses) when the env list holds an
address the table doesn't: "ALLOWED_EMAILS is ignored since v69, manage users in /users". Keep the
line until the import has been checked in `/users`, then it may be deleted. **Before a rollback to a
release older than v69** (a `downgrade` past the v69 migration drops the table): the old releases
read `ALLOWED_EMAILS` again and refuse to boot unless `ADMIN_EMAIL` is in it, and every address added
on `/users` since is gone, so put the current list back into `.env` first. A fresh database (a
new install) imports it the same way on its first `migrate`.

The new person's `users` row is created automatically on their first successful login
(`services.users.get_or_create_user`) — nothing to seed by hand. They are never admin unless
vb2007.hu-api calls them its superuser (`isSuperuser`, v72). Confirm with:

```bash
curl -sS -X POST http://localhost:8000/api/auth/login -H "Content-Type: application/json" \
  -d '{"email":"<new-address>","password":"<their-real-password>"}' -D - -o /dev/null
# expect: HTTP 200 and a Set-Cookie: SPOTDL_SESSION=... line
```

---

## Firewall / network notes

- `api` (`8000`) and `web` (`5173`→`80`) are published as `127.0.0.1:<port>:<port>` in
  `docker-compose.yml` — reachable only from processes on the host itself, never the LAN
  or the internet directly. This is deliberate: Cloudflare Tunnel is the only ingress,
  ever, including for ad hoc testing.
- To check the deployment from your own machine without SSHing in, use an SSH tunnel
  rather than opening the port:
  ```bash
  ssh -N -L 8000:localhost:8000 <you>@192.168.100.200
  # then, on your machine: curl http://localhost:8000/api/health
  ```
- Postgres (`5432`) should never be reachable from the LAN either — `pg_hba.conf`'s
  scoping to `172.16.0.0/12` is what actually rejects a LAN client. Defense in depth:
  ```bash
  sudo ufw allow OpenSSH
  sudo ufw default deny incoming
  sudo ufw enable
  ```
  Docker manipulates iptables directly for container traffic, so this doesn't need a
  separate allow rule for Docker→Postgres.

### IPv6 escalation rung (v29) — production rollout

v29 adds a direct-IPv6 rung to the download retry ladder (attempt 2, between direct-IPv4 and proxy —
see `CLAUDE.md`'s "Retry engine numbers"). The app-level code works on any host; it needs no daemon
change to *ship*. But it can't do anything useful on this host until the container network actually
has a routable IPv6 path.

**Status as of 2026-09-27: fully applied on this host.** Both halves are done — the owner enabled
daemon-level IPv6 (`/etc/docker/daemon.json`) and confirmed every other service on the shared daemon
stayed healthy afterward, and `docker-compose.prod.yml` now carries its own `enable_ipv6` block.
`worker-dl` was confirmed to actually receive a real `AF_INET6` address after both halves landed.
Left in place below as the record of what was actually done and verified, and as the rollback/
reference for anyone rebuilding this host from scratch.

**Prerequisite check, run during v29's session (2026-09-27) — record here, don't re-derive:**

- This host's public IPv6 is real and working: `curl -6 -m 5 https://www.youtube.com` returned `200`
  directly from the host (outside any container).
- `/etc/docker/daemon.json` does not exist on this host — Docker's containers are IPv4-only by
  default, exactly as `docker-compose.override.yml`'s own v29 comment describes for local dev.
- This Docker daemon (29.7.2) is shared with several other real services on this host: the Matrix
  homeserver stack (Synapse + several `mautrix-*` bridges + LiveKit + coturn + a router), Vaultwarden,
  and a few smaller apps (Arcane, SearXNG, tubearchivist, zuti-clicker). Enabling daemon-level IPv6
  requires a full `dockerd` restart, which recreates every container's NAT rules — this is real blast
  radius, not a local-only concern the way the compose-level `docker-compose.override.yml` change is.

**Deliberately deferred during v29's own session**: per the owner's own call, that session did
**not** touch `/etc/docker/daemon.json` or restart the daemon, and left `docker-compose.prod.yml`'s
own network block unwritten — both were explicitly left to the owner to apply on their own schedule.
The owner applied the daemon-level half directly afterward (below); the compose-level half was added
in a small follow-up PR once the owner asked for it, verified via `docker compose config` to have no
effect on any other compose project's network on this shared daemon before being applied.

**Rollout** (do this on the production host, not local dev — local dev's own IPv6 is
`docker-compose.override.yml`'s job, already in place):

```bash
# 1. Back up the current daemon config (it may not exist -- that's fine, `cp` just no-ops)
sudo cp /etc/docker/daemon.json /etc/docker/daemon.json.bak 2>/dev/null || true

# 2. Add (don't replace, if the file already has other keys) ip6tables support
sudo tee /etc/docker/daemon.json <<'EOF'
{
  "ip6tables": true
}
EOF

# 3. Restart the daemon -- this recreates every container's network attachment.
#    Expect a brief (seconds) network blip for every running container, not downtime of
#    the containers themselves (they keep running, just re-attach).
sudo systemctl restart docker

# 4. Confirm every OTHER service on this host is still healthy before touching this app's
#    own stack -- Matrix (Element/any client), Vaultwarden (web vault), the others.
docker ps --format 'table {{.Names}}\t{{.Status}}'

# 5. Only then, bring this app's own stack up -- docker-compose.prod.yml already carries its
#    own enable_ipv6 + ipam.config block (same shape as docker-compose.override.yml's
#    dev-only version, never applies to each other), scoped to this project's own network
#    alone -- confirmed via `docker compose config` to have no effect on any other compose
#    project's network on this shared daemon (Matrix, Vaultwarden, etc. each get their own).
#    A full down/up (not just `up -d` again) is needed the first time this applies, since
#    changing a network's own config recreates it -- see this file's own IPv6 gotcha in
#    docs/GOTCHAS.md's v29 entry (a container `up -d` doesn't also recreate is left with
#    broken embedded-DNS service-name resolution).
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel down
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d
```

**Rollback** (if any other service on this daemon misbehaves after the restart):

```bash
sudo mv /etc/docker/daemon.json.bak /etc/docker/daemon.json  # or: sudo rm /etc/docker/daemon.json
sudo systemctl restart docker
```

Removing the `networks:` block from `docker-compose.prod.yml` (once added) and re-running
`docker compose up -d --force-recreate` (with the prod pair and `--profile tunnel`; without
`--force-recreate` the containers it doesn't otherwise recreate lose their service name, v60)
reverts this app's own containers to IPv4-only without needing the daemon
change reverted too, if the daemon-level change itself turns out safe but this app's own IPv6 usage
needs to be paused independently.

**Verify it worked**: `docker compose exec worker-dl python -c "import socket;
print(socket.getaddrinfo(socket.gethostname(), None))"` should list an `AF_INET6` address alongside
the existing `AF_INET` one (confirmed with this exact command against local dev after its own
compose-level change — see `docs/GOTCHAS.md`'s v29 entry).

---

## Backups

`scripts/pg_backup.sh` is a plain host script (Postgres isn't dockerized, so this isn't a
compose service). What it actually does, step by step:

1. Reads `DATABASE_URL` straight out of this repo's own `.env` via `grep`/`cut` (deliberately
   not `source`-ing the file — the real password contains shell-hostile characters like `!`),
   so backup credentials never drift out of sync with the real ones.
2. Strips SQLAlchemy's `+psycopg` driver suffix, since `pg_dump` doesn't understand it.
3. Runs `pg_dump -Fc --no-owner` — **custom format**, compressed and restorable with
   `pg_restore` (including `--clean` for a from-scratch overwrite), not a plain-SQL dump you'd
   have to pipe into `psql` by hand.
4. Writes to `$SPOTDL_WEB_BACKUP_DIR/spotdlweb_<UTC-timestamp>.dump` (named after the database
   since v60.1; until then the prefix was `spotdl_web_`, and retention still matches those) — default
   `<repo root>/backups` (derived from the script's own location, so it always lands next to
   whatever checkout is running it — on this host, `/mnt/raid1/spotdl-web/backups`). **v21
   correction:** this used to default to a hardcoded `/srv/spotdl-web/backups`, which never
   matched this host's real layout and, when that default was first exercised for real, silently
   created a fresh `/srv/spotdl-web` directory on the OS's root disk instead of the RAID array —
   found and fixed after the fact; see `docs/GOTCHAS.md`'s v21 section. Gitignored (`/backups/`)
   since it now lives inside the git-managed deploy checkout — critical, since the automated
   deploy's `git clean -fd` would otherwise delete it on every deploy.
5. Prunes its own dumps (`spotdlweb_*.dump`, and `spotdl_web_*.dump` from before v60.1) older
   than `SPOTDL_WEB_BACKUP_RETENTION_DAYS` (default 14) — a daily cron therefore keeps roughly
   the last 14 dumps.

v21's `publish-deploy.yml` also runs this script automatically before every real deploy, right
before `alembic upgrade head` can touch the schema — on top of the daily cron below, not instead
of it. Install the cron once via the line in [Ongoing maintenance](#ongoing-maintenance) above.

**Restore verification — do this at least once, don't just trust that the script "should"
work:**

```bash
# 1. Take a real dump (safe -- pg_dump is read-only against the real DB).
./scripts/pg_backup.sh

# 2. Spin up a throwaway scratch Postgres -- never restore over the real database to "test"
#    a restore.
docker run -d --name pg-restore-check -e POSTGRES_PASSWORD=test -e POSTGRES_DB=restorecheck postgres:18-alpine
until docker exec pg-restore-check pg_isready -U postgres | grep -q "accepting connections"; do sleep 2; done

# 3. Restore the most recent dump into it.
LATEST=$(ls -t /mnt/raid1/spotdl-web/backups/*.dump | head -1)
docker cp "$LATEST" pg-restore-check:/tmp/restore.dump
docker exec pg-restore-check pg_restore -U postgres -d restorecheck --no-owner --clean --if-exists /tmp/restore.dump

# 4. Confirm the schema and real row counts came back.
docker exec pg-restore-check psql -U postgres -d restorecheck -c "\dt"
docker exec pg-restore-check psql -U postgres -d restorecheck -c "
SELECT 'jobs' t, count(*) FROM jobs
UNION ALL SELECT 'tracks', count(*) FROM tracks
UNION ALL SELECT 'downloaded_tracks', count(*) FROM downloaded_tracks;"

# 5. Clean up the scratch container -- it was never meant to persist.
docker rm -f pg-restore-check
```
This exact sequence (against the real dev/shared database, not a fixture) was run once
during v12 development: all 7 tables reconstructed, row counts matched the real data
(73 jobs / 138 tracks / 87 downloaded_tracks at the time) exactly.

**Restoring for real** (not into a scratch container — this replaces the live database, so stop
the stack first):

```bash
cd /mnt/raid1/spotdl-web
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel down
LATEST=$(ls -t /mnt/raid1/spotdl-web/backups/*.dump | head -1)   # or a specific older dump
pg_restore --no-owner --clean --if-exists \
  --dbname="$(grep -E '^DATABASE_URL=' .env | tail -n1 | cut -d= -f2- \
    | sed -e 's/postgresql+psycopg:/postgresql:/' -e 's/host\.docker\.internal/localhost/')" \
  "$LATEST"
docker compose -f docker-compose.yml -f docker-compose.prod.yml --profile tunnel up -d --no-build
```

(2026-10-19, v48: the URL now also swaps `host.docker.internal` for `localhost`, as
`pg_backup.sh` does. `.env`'s URL is written for the containers, and the host can't resolve that
name.) `--clean` only drops what is *in* the dump, so it suits restoring data onto the same schema.
To undo a deploy's Alembic migration, restore into an **emptied** schema instead, exactly as
[Rollback / recovery](#rollback--recovery-v21-v33) above describes ("The database is ahead of the
rollback image"); migrations are never auto-downgraded.

---

## Restart-survival test

`docker compose down && up -d` must leave every in-flight track's `scheduled_at` and
`attempt_count` untouched for anything in `waiting` — but that property was never actually
at risk (a `waiting` track is a pure Postgres row; the v06 retry engine already tested
this at the unit level). The property that genuinely needed hardening in v12 is a track
**actively downloading** when the stack goes down, since that's a live process, not just a
DB row. Test that specifically. Any `up` on this host carries the production overlay (a bare
`docker compose up` would pick up the dev-only `docker-compose.override.yml` from the checkout):

```bash
# 1. Submit a real track and watch for it to enter `downloading` (via the UI, or:
docker compose exec api python -c "
from app.db import SessionLocal
from app.models import Track, TrackState
db = SessionLocal()
print([t.id for t in db.query(Track).filter(Track.state == TrackState.DOWNLOADING).all()])
"

# 2. While it's genuinely downloading, hard-kill worker-dl (SIGKILL, not the graceful
#    stop_grace_period path -- this is the actual failure mode being tested):
docker compose -f docker-compose.yml -f docker-compose.prod.yml kill worker-dl
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --no-build worker-dl

# 3. Confirm the track does NOT stay stranded in `downloading` forever. It resolves one of
#    two ways: Celery's task_acks_late redelivers the same task once the broker's
#    visibility_timeout (3600s) elapses, OR beat's stale-track reclaim sweep resets it to
#    `waiting` once STALE_TRACK_AFTER_SECONDS elapses (1800s in production; temporarily
#    export a lower value in .env + `up -d --no-build beat` (with the overlay) before this test if you
#    don't want to wait 30 minutes to observe it -- restore the real value afterward).
watch -n 5 'docker compose exec api python -c "
from app.db import SessionLocal
from app.models import Track
db = SessionLocal()
t = db.get(Track, \"<track-id-from-step-1>\")
print(t.state, t.attempt_count, t.scheduled_at)
"'
```

**Never run `docker compose down -v`** for this or any other check — `-v` destroys the
`redis-data` volume (the broker, including any unacked messages) and, pre-v12, the
`downloads` named volume. v12's production overlay already moved downloads to a host bind
mount specifically so this can't destroy real files, but the flag is still a one-keystroke
way to lose the Redis broker state.

To actually observe `docker compose ps` reporting a service `unhealthy` (rather than just
`restarting`, which is what killing a container's main process produces), you need a
*hung* process, not a killed one:
```bash
docker compose exec worker-dl kill -STOP 1   # freezes the main process without killing it
# wait ~2 healthcheck intervals (worker-dl's is 120s) -> `docker compose ps` shows unhealthy
docker compose exec worker-dl kill -CONT 1   # unfreeze
```

The literal full-host-reboot test from the original plan is **explicitly skipped** —
this is a shared production host running other live services (Matrix/Synapse,
Vaultwarden) that can't be rebooted just to verify this app's restart survival.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `/api/health` reports `postgres` failing | `pg_hba.conf`/`listen_addresses` not picked up | `sudo systemctl restart postgresql`; `docker compose logs api` now emits structured JSON (v12) — `\| jq .` it before guessing further |
| Postgres reachable via `psql` from the host, but not from the container | Tested against a hardcoded IP (e.g. `172.17.0.1`) instead of this container's actual gateway | Use `host.docker.internal`; confirm with `docker compose exec api getent hosts host.docker.internal` |
| `/api/health` reports `redis` failing | `REDIS_URL` password doesn't match `REDIS_PASSWORD` | update both together in `.env` |
| `api`/`worker-dl`/`worker-meta` crash-loop with `PermissionError: [Errno 13] Permission denied: '/home/spotdl'` | Rebuilt the backend image without `--create-home` (v12's non-root user needs a real home directory — `import spotdl` creates a `~/.spotdl` cache dir at *import time*) | Confirm `backend/Dockerfile`'s `useradd` line has `--create-home`, not `--no-create-home`; rebuild |
| `worker-dl`/`worker-meta` permission-denied writing to `/downloads` | `DOWNLOADS_DIR` on the host isn't owned by uid/gid 1000 (or whatever `APP_UID`/`APP_GID` the image was built with) | `sudo chown -R 1000:1000 <DOWNLOADS_DIR>` |
| A library sort & move sweep (v28) fails every row with a permission error | `LIBRARY_DIR` isn't owned by uid/gid 1000 the same way `DOWNLOADS_DIR` needs to be | `sudo chown -R 1000:1000 <LIBRARY_DIR>` |
| `worker-dl`/`worker-meta`/`worker-expand` show permanently `unhealthy` right after a deploy | Healthcheck's `start_period` (90s) hasn't elapsed yet — the worker itself is still booting (imports, `reconcile_disk` on `worker-meta`); the probe has been app-less since v72.1 | Wait it out; only worth investigating past ~2 minutes |
| A healthcheck referencing `$HOSTNAME` never passes | Compose interpolates `$VAR` in the compose file itself before the container sees it — needs `$$HOSTNAME` (escaped) so the container's shell expands it instead | Check `docker-compose.yml`'s worker healthchecks use `$$HOSTNAME`, not `$HOSTNAME` |
| `GET /login` (or any non-`/` route) returns 404 through the tunnel | Stock nginx has no route for an extensionless path to a prerendered `.html` file | Confirm `frontend/nginx.conf`'s explicit `location = /login { try_files /login.html =404; }` block is actually in the built image (`docker compose exec web cat /etc/nginx/conf.d/default.conf`) |
| `docker compose` command not found | compose plugin missing | re-run the one-time setup's step 4 |
| Containers restart-looping | check `docker compose logs <service>` first — don't guess | |
| A host-level script (e.g. `scripts/pg_backup.sh`) misbehaves in a way its current source on GitHub doesn't explain, or `git status`/`git log` on the deploy checkout shows an unexpected commit relative to the running `IMAGE_TAG` | The on-disk checkout at `/mnt/raid1/spotdl-web` only moves when a deploy (automated or manual) explicitly checks out a ref — a `workflow_dispatch` test deploy or interrupted release can leave it detached on an old commit, or (found in v22) a **stale local tag** left over from pre-release testing that no longer matches the real GitHub tag of the same name, silently shadowing it | `git fetch origin --tags`; if it's rejected with "would clobber existing tag", the local tag is stale — `git tag -d v<X.Y.Z> && git fetch origin --tags` to get the real one back, then `git checkout --detach v<X.Y.Z>` matching the `IMAGE_TAG` currently in `.env`. This only touches the working tree (compose files, scripts) — it does not affect the already-running containers |
