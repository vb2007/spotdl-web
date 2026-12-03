import os
from functools import lru_cache
from typing import Annotated

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

DEFAULT_LADDER_SECONDS = [900, 3600, 14400, 43200, 86400]

# v32: database names a dev-marked process (SPOTDL_ENV=dev, set only by
# docker-compose.override.yml) must never connect to. `spotdlweb` is the real production
# database on the shared Postgres server; `spotdl_web` is the name .env.example and
# docs/DEPLOYMENT.md documented for a fresh install before v60 (X3; both say `spotdlweb` now, and the
# old name stays refused for a copy made from them). Keyed on "is it production", never on the
# dev database's own name (spotdlwebtest), so renaming the dev database never breaks this.
PRODUCTION_DATABASE_NAMES = ("spotdlweb", "spotdl_web")

DEV_ENV_MARKER = "dev"

_DEV_DB_FIX = "point DATABASE_URL at spotdlwebtest, see docs/LOCAL_DEV.md"


def check_not_production_database(database_url: str, spotdl_env: str | None) -> None:
    """Refuses a dev-marked process pointed at the production database. Fails closed: in
    dev, a URL whose database name can't be determined is refused too, since "can't tell"
    must never read as "safe". Without the dev marker (production) this is a no-op. The
    error names the database only, never the URL -- it carries the password."""
    marker = (spotdl_env or "").strip().lower()
    if not marker:
        return
    if marker != DEV_ENV_MARKER:
        raise ValueError(
            f"SPOTDL_ENV={spotdl_env!r} is not a recognized environment marker "
            f"(expected {DEV_ENV_MARKER!r} or unset); refusing to start"
        )
    try:
        url = make_url(database_url)
    except (ArgumentError, ValueError) as exc:
        raise ValueError(
            f"SPOTDL_ENV=dev but DATABASE_URL can't be parsed ({type(exc).__name__}); "
            f"refusing to start -- {_DEV_DB_FIX}"
        ) from None
    # libpq also accepts the database as a `?dbname=` query parameter, which wins over the
    # path component -- check both, so the guard can't be sidestepped that way.
    query_dbname = url.query.get("dbname") or ()
    if isinstance(query_dbname, str):
        query_dbname = (query_dbname,)
    names = [n for n in (url.database, *query_dbname) if n]
    if not names:
        raise ValueError(
            f"SPOTDL_ENV=dev but DATABASE_URL names no database; refusing to start -- "
            f"{_DEV_DB_FIX}"
        )
    production = {n.lower() for n in PRODUCTION_DATABASE_NAMES}
    for name in names:
        if name.strip().lower() in production:
            raise ValueError(
                f"SPOTDL_ENV=dev but DATABASE_URL points at the production database "
                f"{name!r}; refusing to start -- {_DEV_DB_FIX}"
            )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Core infra
    database_url: str = Field(alias="DATABASE_URL")
    redis_url: str = Field(alias="REDIS_URL")

    # Environment marker (v32) -- "dev" is set only by docker-compose.override.yml on every
    # backend service; production never sets it. See check_not_production_database().
    spotdl_env: str | None = Field(default=None, alias="SPOTDL_ENV")

    # Auth (v03). v69: an import source only, and optional. The migration that created the
    # `allowed_emails` table copied this list (plus ADMIN_EMAIL) into it once; since then the
    # admin manages who may sign in at /users and this list is ignored (the api logs a warning
    # at startup when it holds an address the table doesn't: services/allowlist.py).
    allowed_emails: Annotated[list[str], NoDecode] = Field(
        default_factory=list, alias="ALLOWED_EMAILS"
    )
    upstream_auth_base_url: str = Field(
        default="https://api.vb2007.hu", alias="UPSTREAM_AUTH_BASE_URL"
    )
    # v73: spotdl's client at the upstream's identity provider ("Sign in with vb2007.hu",
    # services/upstream_auth.py). Required: production's is registered upstream as `spotdl`, dev and
    # the agent slots share `spotdl-dev` (localhost:5173-5178). The secret is a SecretStr, read only
    # into the token call's Basic credentials, so it can't reach a log line or a repr.
    upstream_oauth_client_id: str = Field(alias="UPSTREAM_OAUTH_CLIENT_ID")
    upstream_oauth_client_secret: SecretStr = Field(alias="UPSTREAM_OAUTH_CLIENT_SECRET")
    session_secret: str = Field(alias="SESSION_SECRET")

    # v72: a dev override only. In production `is_admin` follows the upstream's `isSuperuser`
    # (services/users.get_or_create_user) and this is blanked (`_admin_email_dev_only`), set or
    # not. Under SPOTDL_ENV=dev it makes that test identity admin, always allowed to sign in and
    # never removable from the allowlist, since no dev identity is api.vb2007.hu's superuser.
    admin_email: str = Field(default="", alias="ADMIN_EMAIL")

    # Frontend (v09) — origin(s) the SvelteKit static site is served from, for CORS. As of
    # v12, both production (nginx's /api/ proxy inside the `web` container) and local dev
    # (Vite's dev-server /api proxy) are same-origin by default, so this middleware's
    # allowlist normally never actually gets exercised by a real cross-origin browser
    # request — it's a fallback for whoever bypasses the proxy (e.g. hitting the api
    # container's published port directly). A list because local dev is reachable as both
    # localhost and 127.0.0.1 (different origins to a browser even though they're the same
    # machine); the default covers both. Production sets this to the real Cloudflare
    # Tunnel hostname (see .env.example). v50: the default follows WEB_PORT, the published web
    # port (an agent slot's 5174-5178, scripts/agent_stack.sh), and is 5173 without it.
    frontend_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            f"http://{host}:{os.environ.get('WEB_PORT') or '5173'}"
            for host in ("localhost", "127.0.0.1")
        ],
        alias="FRONTEND_ORIGINS",
    )

    # spotdl / download behavior. default_format/default_bitrate/download_output_dir are
    # only the *seed* for app_settings (v13) on its first read in a fresh DB — after that,
    # app.services.app_settings's DB-backed row is the source of truth, editable from the
    # settings UI without a redeploy. cookie_file has no UI override; still env-only.
    spotify_client_id: str | None = Field(default=None, alias="SPOTIFY_CLIENT_ID")
    spotify_client_secret: str | None = Field(default=None, alias="SPOTIFY_CLIENT_SECRET")
    download_output_dir: str = Field(default="/downloads", alias="DOWNLOAD_OUTPUT_DIR")
    # v54.2: Opus at "best" (YouTube's stream kept as is, no re-encode); see
    # app/services/output_options.py for what's offered and why nothing above the source is.
    default_format: str = Field(default="opus", alias="DEFAULT_FORMAT")
    default_bitrate: str = Field(default="best", alias="DEFAULT_BITRATE")
    cookie_file: str | None = Field(default=None, alias="COOKIE_FILE")

    # Retry engine (v06) — override hook for tests, comma-separated seconds
    ladder_seconds: Annotated[list[int], NoDecode] = Field(
        default_factory=lambda: list(DEFAULT_LADDER_SECONDS), alias="LADDER_SECONDS"
    )

    # Durability (v12) — how long a track can sit in DOWNLOADING/QUEUED before beat's
    # stale-track reclaim sweep (app/tasks/beat.py) resets it back to WAITING. Same
    # "shorten for local/verification testing" pattern as LADDER_SECONDS above — the
    # 1800s (30min) production default would make manually verifying the reclaim sweep a
    # 30-minute wait otherwise.
    stale_track_after_seconds: int = Field(default=1800, alias="STALE_TRACK_AFTER_SECONDS")

    # Pacing hook (declared since v07, actually consumed by download_track as of v15) — a
    # randomized inter-track delay. PACING_MAX_SEC=0 (the default) means off: the sleep
    # path in download_track doesn't run at all, not sleep(0). Raising this means also
    # raising STALE_TRACK_AFTER_SECONDS -- pacing lengthens how long a dispatched batch's
    # tail sits QUEUED before its own attempt, and beat's stale-track sweep doesn't know
    # the difference between "paced" and "stuck".
    pacing_min_sec: int = Field(default=0, alias="PACING_MIN_SEC")
    pacing_max_sec: int = Field(default=0, alias="PACING_MAX_SEC")

    # YouTube player client selection, forwarded to yt-dlp's own `--extractor-args
    # youtube:player_client=...` on every attempt, independent of network_path/proxy forcing.
    # v31.1 forced android,web,mweb because yt-dlp's default then landed on android_vr, which
    # 403'd. v54.2 (2026-10-26) went back to "default": YouTube's SABR-only experiment had
    # stripped every audio-only stream from android/web/mweb, so yt-dlp's bestaudio/best fell
    # back to format 18 (a 360p video, ~96k AAC) and every download since late September was
    # that, while yt-dlp's own default set (tv_samsung, visionos, web in 2026.10) still gets
    # Opus 251 / AAC 140 from the same IP (real downloads, docs/GOTCHAS.md v54.2). "default"
    # follows yt-dlp's own choice as it adapts; yt-dlp floats to latest (v23.1). Configurable
    # because this is the arms-race surface that needs retuning without a redeploy, same
    # reasoning as LADDER_SECONDS/PACING_*_SEC.
    youtube_player_clients: str = Field(default="default", alias="YOUTUBE_PLAYER_CLIENTS")

    # Proxy rotation (v07) — plain file; v13 adds UI-managed (source=manual) proxies
    # alongside these file-sourced ones, both drawn from equally by pick_proxy().
    proxy_file: str = Field(default="/app/proxies.txt", alias="PROXY_FILE")

    # Matrix alerts (v36) -- the same bot and room as v33's pipeline secrets. All three
    # optional: unset (or only partly set) means alerts are off, never a boot failure
    # (v33's preflight must keep passing without them). The token is a SecretStr so it
    # can't reach a log line or a repr by accident; app/services/alerts.py is its only reader.
    matrix_homeserver_url: str | None = Field(default=None, alias="MATRIX_HOMESERVER_URL")
    matrix_access_token: SecretStr | None = Field(default=None, alias="MATRIX_ACCESS_TOKEN")
    matrix_room_id: str | None = Field(default=None, alias="MATRIX_ROOM_ID")

    # Rate limits (v53), app/services/rate_limit.py. All optional; a limit of 0 turns that
    # limiter off. Sign-ins count per client address (v73: every start, and every callback naming
    # no started sign-in, at LOGIN_RATE_LIMIT_FAILURES times rate_limit.ADDRESS_LIMIT_FACTOR), job
    # creates per user and per API key.
    login_rate_limit_failures: int = Field(default=10, ge=0, alias="LOGIN_RATE_LIMIT_FAILURES")
    login_rate_limit_window_seconds: int = Field(
        default=900, ge=1, alias="LOGIN_RATE_LIMIT_WINDOW_SECONDS"
    )
    job_create_rate_limit: int = Field(default=30, ge=0, alias="JOB_CREATE_RATE_LIMIT")
    job_create_rate_limit_window_seconds: int = Field(
        default=60, ge=1, alias="JOB_CREATE_RATE_LIMIT_WINDOW_SECONDS"
    )

    # v63: at most this many re-expansions of jobs (watched ones and "check now") are started
    # in any hour; beat leaves a due watched job for a later tick once the hour's are used.
    # Metadata only (Spotify), but a whole discography each. 0 stops scheduled re-expansion.
    reexpand_max_per_hour: int = Field(default=4, ge=0, alias="REEXPAND_MAX_PER_HOUR")

    # Job export (v64), app/services/export.py: the most files and gigabytes one zip may hold;
    # over either, the export answers 413 `export_too_large`. Defaults only: an admin can
    # override each in the settings UI (app_settings.export_max_*, NULL = these).
    export_max_files: int = Field(default=2000, ge=1, le=65_000, alias="EXPORT_MAX_FILES")
    export_max_gb: int = Field(default=20, ge=1, alias="EXPORT_MAX_GB")

    # v74: how often beat's `sync_upstream_status` reads every user's upstream state (vb2007.hu-api's
    # client-authenticated account status, API-3). 0 is off: no beat entry. Unset: 300 s, but off
    # under SPOTDL_ENV=dev, where a fixture or seeded user with no upstream account would be cut off
    # as deleted (`_status_sync_default`).
    upstream_status_sync_seconds: int | None = Field(
        default=None, ge=0, alias="UPSTREAM_STATUS_SYNC_SECONDS"
    )

    @field_validator("allowed_emails", "frontend_origins", mode="before")
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @field_validator("ladder_seconds", mode="before")
    @classmethod
    def _split_ladder_seconds(cls, value: object) -> object:
        if isinstance(value, str):
            return [int(part.strip()) for part in value.split(",") if part.strip()]
        return value

    @model_validator(mode="after")
    def _check_pacing_window(self) -> "Settings":
        """Rejects a pacing window that can't mean what it says. random.uniform happily
        samples a reversed range, so MIN=5/MAX=0 would silently read as "pace by up to
        5s" while actually meaning "off" -- the exact silent-no-op shape v15 exists to
        eliminate. get_settings() runs at import (celery_app.py), so a bad pair
        crash-loops visibly at boot instead of misbehaving quietly at runtime."""
        if self.pacing_min_sec < 0 or self.pacing_max_sec < 0:
            raise ValueError("PACING_MIN_SEC/PACING_MAX_SEC must not be negative")
        if self.pacing_min_sec > self.pacing_max_sec:
            raise ValueError(
                f"PACING_MIN_SEC ({self.pacing_min_sec}) must not exceed "
                f"PACING_MAX_SEC ({self.pacing_max_sec})"
            )
        return self

    @model_validator(mode="after")
    def _admin_email_dev_only(self) -> "Settings":
        if (self.spotdl_env or "").strip().lower() != DEV_ENV_MARKER:
            self.admin_email = ""
        return self

    @model_validator(mode="after")
    def _status_sync_default(self) -> "Settings":
        if self.upstream_status_sync_seconds is None:
            dev = (self.spotdl_env or "").strip().lower() == DEV_ENV_MARKER
            self.upstream_status_sync_seconds = 0 if dev else 300
        if 0 < self.upstream_status_sync_seconds < 60:
            # The upstream allows a client 120 status requests a minute, all its runs' batches included.
            raise ValueError("UPSTREAM_STATUS_SYNC_SECONDS must be 0 (off) or at least 60")
        return self

    @model_validator(mode="after")
    def _check_dev_not_on_production_database(self) -> "Settings":
        """get_settings() runs at import in every backend process (db.py, main.py,
        celery_app.py, alembic/env.py), so every one of them -- api, both workers, beat and
        migrate -- refuses at boot, before a single query. Under a plain `docker compose up`
        only migrate visibly fails; the rest never start (depends_on migrate)."""
        check_not_production_database(self.database_url, self.spotdl_env)
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
