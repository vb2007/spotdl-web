"""Redis pub/sub event bus for live progress.

Publishers (Celery tasks) are plain sync code, so this module uses the sync `redis`
client. The SSE endpoint (app/routers/stream.py) subscribes with `redis.asyncio`
separately — the two sides never share a client. Event payloads are a flat,
provider-agnostic schema (`{type, ..., ts}`) precisely so a later WebSocket swap only
touches the transport, never this shape (per the v08 plan).

v17: channels are per-user, not global. Every publishing function takes the owning
user's id as its first, required, positional argument -- never optional, never
keyword-with-a-default -- so a future call site that forgets it fails loudly
(TypeError) instead of silently broadcasting to nobody's channel. Before v17 this
module published everything to one global channel that every connected client
subscribed to, which meant every logged-in user already received every other user's
track ids, job ids, titles and error strings live on the wire.
"""

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

import redis

from app.config import get_settings

logger = logging.getLogger(__name__)

CHANNEL_PREFIX = "spotdl:events:"
# Matches every per-user channel -- only ever passed to PSUBSCRIBE, and only by
# routers/stream.py when the session is admin *and* the all-users toggle is on.
ADMIN_CHANNEL_PATTERN = f"{CHANNEL_PREFIX}*"

_client: redis.Redis | None = None


def channel_for(user_id: Any) -> str:
    return f"{CHANNEL_PREFIX}{user_id}"


# v69: a user's control channel, for what ends their session rather than what happened to their
# jobs (`revoked`: their address was taken off the allowlist). Its own prefix, so it can never
# match ADMIN_CHANNEL_PATTERN: delivered through the admin's pattern subscription, removing
# someone would log the admin's own tab out. Only that user's own stream subscribes to it, by
# exact name (routers/stream.py).
CONTROL_PREFIX = "spotdl:control:"
CONTROL_REVOKED = "revoked"
# v72: the owner lost `is_admin`: their streams close, the page's reconnect is scoped `mine` and its
# `me` check reloads it without the admin chrome. Not `revoked`, which logs the page out.
CONTROL_ADMIN_LOST = "admin_lost"
# v74: the owner's vb2007.hu account was suspended (the status sync; a deletion sends `revoked`):
# ends the stream like `revoked`, but the page says the account is suspended, not that the admin
# removed it.
CONTROL_ACCOUNT_UNAVAILABLE = "account_unavailable"
# A dev-only test hook (SPOTDL_ENV=dev): while this Redis key exists, control publishes are
# dropped, so the stream's heartbeat re-check can be shown to end a removed user's stream alone.
SUPPRESS_CONTROL_KEY = "spotdl:test:suppress-control"


def control_channel_for(user_id: Any) -> str:
    return f"{CONTROL_PREFIX}{user_id}"


def publish_control(user_id: uuid.UUID | str, kind: str) -> None:
    """Best effort, like every publish: the stream's periodic session re-check is the safety
    net for a lost one."""
    try:
        client = _get_client()
        if get_settings().spotdl_env == "dev" and client.exists(SUPPRESS_CONTROL_KEY):
            logger.warning("events.publish_control: suppressed by the dev test hook (%s)", kind)
            return
        client.publish(control_channel_for(user_id), json.dumps({"type": kind}))
    except redis.RedisError:
        logger.warning("events.publish_control: failed to publish %s", kind, exc_info=True)


def _get_client() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(get_settings().redis_url)
    return _client


def publish(user_id: uuid.UUID | str, event: dict[str, Any]) -> None:
    """Best-effort — a Redis hiccup must never fail the download/expand task calling
    this, only lose that one live-progress update."""
    payload = {"ts": datetime.now(timezone.utc).isoformat(), **event}
    try:
        _get_client().publish(channel_for(user_id), json.dumps(payload))
    except redis.RedisError:
        logger.warning("events.publish: failed to publish %s event", event.get("type"), exc_info=True)


def publish_track_event(
    user_id: uuid.UUID | str,
    track_id: Any,
    job_id: Any,
    state: str,
    *,
    progress: int | None = None,
    scheduled_at: datetime | None = None,
    error: str | None = None,
    attempt_count: int | None = None,
    attempts_made: int | None = None,
    failure_count: int | None = None,
    title: str | None = None,
    artists: list[str] | None = None,
    album: str | None = None,
    download_started_at: datetime | None = None,
) -> None:
    # v35: attempts_made/failure_count ride along wherever the caller just wrote an
    # attempt row, so a live row's displayed counts move without a refetch.
    # v23: title/artists/album, straight from the same `song_json` the caller already
    # has loaded -- zero extra cost. Before this, the frontend could only seed a live
    # track's metadata from a prior REST fetch (queue.ts's findCachedTrackMeta), so a
    # track that started and failed before ever being fetched rendered as
    # unknown-artist/unknown-song (see docs/GOTCHAS.md's v23 entry). Optional (not
    # required like `user_id`) since plenty of call sites -- job-level events, tests --
    # have no song metadata to offer; findCachedTrackMeta stays as the frontend fallback
    # for those and for events published before this field existed.
    event: dict[str, Any] = {
        "type": "track.state",
        "track_id": str(track_id),
        "job_id": str(job_id),
        "state": state,
    }
    if progress is not None:
        event["progress"] = progress
    if scheduled_at is not None:
        event["scheduled_at"] = scheduled_at.isoformat()
    if error is not None:
        event["error"] = error
    if attempt_count is not None:
        event["attempt_count"] = attempt_count
    if attempts_made is not None:
        event["attempts_made"] = attempts_made
    if failure_count is not None:
        event["failure_count"] = failure_count
    if title is not None:
        event["title"] = title
    if artists is not None:
        event["artists"] = artists
    if album is not None:
        event["album"] = album
    # v62 (F10): which run of `downloading` this is (the claim's updated_at, the same value the
    # track's REST row carries as download_started_at), so the browser's progress cache can
    # tell one run from the next even when attempt_count doesn't move (a reclaim, a redelivery).
    if download_started_at is not None:
        event["download_started_at"] = download_started_at.isoformat()
    publish(user_id, event)


def publish_job_event(
    user_id: uuid.UUID | str,
    job_id: Any,
    state: str,
    *,
    error: str | None = None,
    archived: bool | None = None,
    watch: bool = False,
) -> None:
    """`watch` (v63): only the job's watch changed (an interval, a check started or ended with
    nothing new); the row re-reads, an open job's track list doesn't."""
    event: dict[str, Any] = {"type": "job.state", "job_id": str(job_id), "state": state}
    if error is not None:
        event["error"] = error
    if archived is not None:
        event["archived"] = archived
    if watch:
        event["watch"] = True
    publish(user_id, event)


#: `publish_job_status_event`'s "the previous status isn't known" (no `prev_status` key at all),
#: as opposed to `None` (the job is new: it wasn't counted under any status before).
PREV_STATUS_UNKNOWN = object()


def job_status_event(
    job_id: Any, status: str, *, archived: bool, prev_status: Any = PREV_STATUS_UNKNOWN
) -> dict[str, Any]:
    """v62 (F1): a job's rollup status moved (`rollup.status_key` form: `active`,
    `settled:partial`, ...). Published by `job_status.publish_change`, which keeps the chain:
    each event's `prev_status` is the previous event's `status`. The dashboard moves its state
    chips from it, a job off its loaded page included."""
    event: dict[str, Any] = {
        "type": "job.status",
        "job_id": str(job_id),
        "status": status,
        "archived": archived,
    }
    if prev_status is not PREV_STATUS_UNKNOWN:
        event["prev_status"] = prev_status
    return event


def publish_job_status_event(
    user_id: uuid.UUID | str,
    job_id: Any,
    status: str,
    *,
    archived: bool,
    prev_status: Any = PREV_STATUS_UNKNOWN,
) -> None:
    publish(user_id, job_status_event(job_id, status, archived=archived, prev_status=prev_status))


def publish_batch(items: list[tuple[uuid.UUID | str, dict[str, Any]]], client: redis.Redis) -> None:
    """v62: several events in one round trip on `client`, in order (job_status publishes a whole
    beat tick's moves under the jobs' row locks: a stalled Redis costs one timeout, not one per
    event). Best effort, like `publish`."""
    if not items:
        return
    ts = datetime.now(timezone.utc).isoformat()
    pipe = client.pipeline(transaction=False)
    for user_id, event in items:
        pipe.publish(channel_for(user_id), json.dumps({"ts": ts, **event}))
    try:
        pipe.execute()
    except redis.RedisError:
        logger.warning("events.publish_batch: failed to publish %d event(s)", len(items), exc_info=True)


def publish_library_progress(
    user_id: uuid.UUID | str,
    *,
    processed: int,
    total: int,
    moved: int,
    skipped_present: int,
    quarantined: int,
    current_file: str | None = None,
    done: bool = False,
) -> None:
    """v28: library sort & move progress, published only to the admin who triggered the
    sweep (their own per-user channel) -- there is exactly one sweep at a time and it's
    admin-only, so this needs no broader audience the way track/job events do."""
    event: dict[str, Any] = {
        "type": "library.progress",
        "processed": processed,
        "total": total,
        "moved": moved,
        "skipped_present": skipped_present,
        "quarantined": quarantined,
        "done": done,
    }
    if current_file is not None:
        event["current_file"] = current_file
    publish(user_id, event)


def make_progress_callback(
    user_id: uuid.UUID | str,
    track_id: Any,
    job_id: Any,
    *,
    title: str | None = None,
    artists: list[str] | None = None,
    album: str | None = None,
    attempt_count: int | None = None,
    download_started_at: datetime | None = None,
) -> Callable[[Any, str], None]:
    """Returns a callback for spotdl's `ProgressHandler.update_callback` hook — every
    `SongTracker.notify_*` call (searching/getting-meta/downloading/converting/complete)
    ends by invoking this with the tracker itself (`.progress` is 0-100) and a status
    message. Verified against the installed spotdl 4.5.2 source
    (spotdl/download/progress_handler.py): `update_callback` is a plain settable
    attribute on `ProgressHandler`, not a DownloaderOptions key — there is no other way
    to reach it than setting it directly on the constructed instance.

    title/artists/album (v23) are captured in this closure rather than read from
    `tracker` each call -- the caller already has `song_json` loaded once per track, and
    every one of these callback invocations describes the same track.

    attempt_count (v34.2) is the attempt this run is. download_started_at (v62, F10) is
    this run's own start, which the frontend's localStorage progress cache keys on instead:
    a re-run that doesn't bump attempt_count (beat's reclaim, a redelivery) still differs.
    """

    def _callback(tracker: Any, message: str) -> None:
        publish_track_event(
            user_id,
            track_id,
            job_id,
            "downloading",
            progress=int(tracker.progress),
            attempt_count=attempt_count,
            title=title,
            artists=artists,
            album=album,
            download_started_at=download_started_at,
        )

    return _callback
