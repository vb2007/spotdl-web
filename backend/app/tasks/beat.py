import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone

import redis
from sqlalchemy import and_, case, func, or_, select, update

from app.config import get_settings
from app.db import SessionLocal
from app.models import (
    AllowedEmail,
    Job,
    JobState,
    Track,
    TrackAttemptOutcome,
    TrackState,
    User,
    UserSession,
    UserSettings,
)
from app.services import alerts, allowlist, archive, attempts, events, job_status, retry, upstream_auth, watch
from app.services.serializers import track_song_meta
from app.services.sessions import SESSION_IDLE_TIMEOUT
from app.tasks.celery_app import celery_app
from app.tasks.download import download_track
# A module, not the task: celery_app imports this module while tasks.expand is still loading.
from app.tasks import expand as expand_tasks

logger = logging.getLogger(__name__)


def stale_track_after() -> timedelta:
    """A track stuck in DOWNLOADING/QUEUED past this long means whatever was supposed to
    finish it (a crashed worker, a container restart during a hard-killed download) never
    did. celery_app.py's task_acks_late + visibility_timeout is the primary redelivery
    mechanism for this; the sweep below is the independent DB-level safety net for cases
    that mechanism doesn't cover (e.g. a message already acked by a pre-fix worker, or the
    broker losing state). Read from settings (not a module constant) so
    STALE_TRACK_AFTER_SECONDS can be shortened for verification the same way
    LADDER_SECONDS already is — the 1800s production default would otherwise make manually
    confirming this sweep fires a 30-minute wait. With worker-dl's --concurrency=1,
    reclaiming a track that's genuinely still running just means a duplicate message,
    which download_track's finished/waiting gates drop once the first invocation is done
    (v35 (c), v34.1); the running invocation's real outcome then
    supersedes the reclaim's `failed` row (v55, E3), so its attempt is counted once."""
    return timedelta(seconds=get_settings().stale_track_after_seconds)


def _reclaim_stale_tracks(db) -> None:
    now = datetime.now(timezone.utc)
    threshold = stale_track_after()
    stale_cutoff = now - threshold

    # A `pending` track without a marker had its message sent by expand_job; if that message
    # was spent without a run (acked after raising on a Postgres restart: 1131 tracks, an apt
    # upgrade, 2026-11-29), nothing else dispatches it again. Re-arming the marker hands it to
    # this tick's dispatch; an original still in the broker is a duplicate the gates drop.
    # A held job's tracks wait in this shape on purpose (v69), and a cancelled one is owed nothing.
    db.execute(
        update(Track)
        .where(
            Track.state == TrackState.PENDING,
            Track.scheduled_at.is_(None),
            Track.updated_at < stale_cutoff,
            Track.job_id.in_(select(Job.id).where(Job.held_at.is_(None), Job.state != JobState.CANCELLED)),
        )
        .values(scheduled_at=now)
        .execution_options(synchronize_session=False)
    )

    # Snapshot state/updated_at *before* the update below, rather than reading
    # them back via that update's own RETURNING -- SQLAlchemy 2.0's ORM-enabled bulk
    # UPDATE (built from the mapped class, as below) still populates a column's
    # Python-side `onupdate` for every row it touches even when that column is never
    # named in `.values()`, so `Track.updated_at` in the RETURNING result would already
    # be "now", not the moment this track actually got stuck.
    stale_before = {
        row.id: (row.state, row.updated_at)
        for row in db.execute(
            select(Track.id, Track.state, Track.updated_at).where(
                Track.state.in_([TrackState.DOWNLOADING, TrackState.QUEUED]),
                Track.updated_at < stale_cutoff,
            )
        )
    }
    if not stale_before:
        db.commit()  # the re-arm above
        return

    # v55 (E2): the UPDATE re-checks each row's snapshotted state and staleness, so a track
    # that moved on after the snapshot (a download committing `completed`, a queued message
    # starting its `downloading` write) is left alone. Postgres re-evaluates this WHERE on
    # the newest row version once a concurrent writer's lock is released, so the check holds
    # even when the two commits race on the same row.
    stuck_ids_by_state = {
        state: [track_id for track_id, (snap, _) in stale_before.items() if snap == state]
        for state in (TrackState.DOWNLOADING, TrackState.QUEUED)
    }
    reclaimed = db.execute(
        update(Track)
        .where(
            or_(
                *(
                    and_(Track.id.in_(ids), Track.state == state)
                    for state, ids in stuck_ids_by_state.items()
                    if ids
                )
            ),
            Track.updated_at < stale_cutoff,
        )
        .values(state=TrackState.WAITING, scheduled_at=now)
        .returning(Track.id, Track.job_id, Track.song_json)
    ).all()
    if not reclaimed:
        db.commit()
        return

    # One bulk lookup for every reclaimed track's owner, never a per-row query
    # (CLAUDE.md invariant) -- the RETURNING clause above only has job_id to offer.
    job_ids = {job_id for _, job_id, _ in reclaimed}
    owner_by_job = dict(db.execute(select(Job.id, Job.user_id).where(Job.id.in_(job_ids))).all())
    recorded_by_track = {}
    for track_id, job_id, song_json in reclaimed:
        stuck_state, stuck_since = stale_before[track_id]
        logger.warning(
            "dispatch_due_tracks: reclaimed stale track %s (stuck past %s)",
            track_id,
            threshold,
        )
        # v31: this sweep used to be the one code path that could silently swallow an
        # attempt -- a track stuck past the staleness threshold got reset with no
        # `track_attempts` row at all, an invisible gap in the per-attempt history v24
        # exists specifically to close. Whatever invocation got this track stuck never
        # reached its own record_attempt call (that's what "stuck" means here), so this
        # sweep records it on that invocation's behalf: FAILED, no known error_type since
        # the real cause (crashed worker, hard-killed container) was never observed.
        if stuck_state == TrackState.DOWNLOADING:
            recorded = attempts.record_attempt(
                db,
                track_id,
                stuck_since,
                now,
                TrackAttemptOutcome.FAILED,
                error_message=f"{attempts.RECLAIM_PREFIX}stuck past staleness threshold ({threshold})",
            )
        else:
            # v35: stuck `queued` means its message hadn't reached the network yet (it
            # never ran, or is still in download_track's pacing wait) -- rescheduled
            # without an attempt, which is what `held` records. Neither an attempt nor a
            # failure, and not rendered as one. A message that hasn't started yet is then
            # dropped by download_track's waiting gate; one mid-pacing-wait sees this row
            # after its sleep and exits without downloading (v55, E4).
            recorded = attempts.record_attempt(
                db,
                track_id,
                stuck_since,
                now,
                TrackAttemptOutcome.HELD,
                warning_message=(
                    f"{attempts.RECLAIM_PREFIX}still queued past staleness threshold ({threshold})"
                ),
            )
        recorded_by_track[track_id] = recorded
    # v55 (E3): one commit for the reset and its rows. v35 committed the reset first and each
    # row after, which left a window where a still-running download's real outcome could land
    # between them, find no reclaim row to supersede, and be counted a second time. The UPDATE
    # above already holds every reclaimed row's lock, so record_attempt's locks wait on
    # nothing new (the deadlock v35 avoided needed a lock taken per track inside the loop).
    db.commit()
    for track_id, job_id, song_json in reclaimed:
        recorded = recorded_by_track[track_id]
        events.publish_track_event(
            owner_by_job[job_id],
            track_id,
            job_id,
            TrackState.WAITING.value,
            scheduled_at=now,
            attempts_made=recorded.attempts_made,
            failure_count=recorded.failure_count,
            **track_song_meta(song_json),
        )
    # v62 (F1): a reclaim can turn a job `waiting`; one bulk status check for its jobs.
    job_status.publish_changes(db, job_ids)


def _dispatch_due_watched_jobs(db) -> None:
    """v63: starts the re-expansion of each watched job that is due, within the hourly cap
    (`REEXPAND_MAX_PER_HOUR`, counting every re-expansion started in the last hour, "check now"
    included). The rest stay due, and a later tick starts them once the hour has room: their
    `next_expand_at` is the only schedule (Postgres, never a Celery ETA). A due job with a
    re-expansion already queued or running ("check now") is left to it; that run has moved its
    `next_expand_at` on already.

    Runs whether or not the breaker holds: a re-expansion reads metadata only, and its new
    tracks wait like any other."""
    now = datetime.now(timezone.utc)
    watch.lock_cap(db)
    budget = get_settings().reexpand_max_per_hour - watch.started_this_hour(db, now)
    if budget <= 0:
        db.commit()
        return
    due = (
        db.execute(
            select(Job)
            # v69: only jobs whose owner may still sign in, started or not: a re-expansion's
            # new tracks are new work. One join; the admin is allowed without a row. A job
            # skipped here stays due, and its next tick after the address is added again runs it.
            .join(User, User.id == Job.user_id)
            .outerjoin(AllowedEmail, AllowedEmail.email == User.email)
            .where(
                Job.watch_interval_hours.is_not(None),
                Job.next_expand_at <= now,
                Job.archived_at.is_(None),
                Job.state == JobState.EXPANDED,
                Job.source_type.in_(watch.WATCHABLE_SOURCE_TYPES),
                allowlist.owner_allowed(User.email, User.is_admin, AllowedEmail.email),
                # v74: nor an owner whose vb2007.hu account the status sync found suspended or gone.
                User.upstream_unavailable_at.is_(None),
            )
            .order_by(Job.next_expand_at.asc())
            # Room for jobs whose marker is held (skipped below) without locking every due row.
            .limit(budget + 20)
            .with_for_update(skip_locked=True, of=Job)
        )
        .scalars()
        .all()
    )
    started = []
    for job in due:
        # A job whose run is already queued or running ("check now") takes no slot of the
        # hour's budget (review round 6): the next due one does.
        if len(started) >= budget:
            break
        try:
            token = watch.claim_run(job.id)
        except watch.MarkerUnavailable as exc:
            logger.warning("dispatch_due_tracks: no watched job started, Redis unavailable: %s", exc)
            break
        if token is None:
            continue
        previous_last, previous_next = job.last_expanded_at, job.next_expand_at
        watch.mark_started(job, now)
        started.append((job.id, token, previous_last, previous_next, job.next_expand_at))
    try:
        db.commit()
    except Exception:
        # Nothing was queued: the markers mustn't hold these jobs "running" until they expire.
        for job_id, token, *_times in started:
            watch.release_run(job_id, token)
        raise
    for job_id, token, last_expanded_at, next_expand_at, ours_next in started:
        try:
            expand_tasks.expand_job.delay(str(job_id), reexpand=True, marker=token)
        except Exception as exc:
            # The broker refused it: due again on the next tick, and not counted. Only what
            # this tick wrote is put back: an interval changed (or a watch stopped) meanwhile
            # keeps its own next check.
            logger.warning("dispatch_due_tracks: watched job %s not started: %s", job_id, exc)
            db.execute(
                update(Job)
                .where(Job.id == job_id, Job.last_expanded_at == now)
                .values(
                    last_expanded_at=last_expanded_at,
                    next_expand_at=case(
                        (Job.next_expand_at.is_not_distinct_from(ours_next), next_expand_at),
                        else_=Job.next_expand_at,
                    ),
                )
            )
            db.commit()
            watch.release_run(job_id, token)
            continue
        logger.info("dispatch_due_tracks: watched job %s re-expansion started", job_id)


@celery_app.task(name="app.tasks.beat.dispatch_due_tracks")
def dispatch_due_tracks() -> None:
    # v36: written first, on every tick -- the alert watchdog (worker-meta, not beat)
    # reads its age to notice a dead beat. A tick that then errors still proves beat alive.
    alerts.record_beat_heartbeat()
    db = SessionLocal()
    try:
        # Independent of the breaker/pause gate below — a stuck track needs reclaiming
        # regardless, it just won't be re-dispatched until the breaker clears.
        _reclaim_stale_tracks(db)

        now = datetime.now(timezone.utc)
        worker_state = retry.get_worker_state(db)
        # v44: a trip's pause that has run out is recorded as released (breaker_events),
        # by the first tick to see it. Checked unlocked first: the locked re-read inside
        # only happens once per trip, never on an ordinary tick.
        if worker_state.breaker_tripped_until is not None and not retry.breaker_tripped(
            worker_state, now
        ):
            retry.record_breaker_release(db, now, end_running=False)
        db.commit()
        # v63: before the breaker's gate (metadata only), and never in the way of the tracks'.
        try:
            _dispatch_due_watched_jobs(db)
        except Exception:
            logger.exception("dispatch_due_tracks: the watched-job pass failed")
            db.rollback()
        if retry.breaker_active(worker_state, now):
            # No query at all while tripped/paused — avoids a thundering herd of tracks
            # all becoming due at once right when the breaker releases.
            return

        due_rows = db.execute(
            select(Track, Job.user_id)
            .join(Job, Track.job_id == Job.id)
            # v56 (E1): `pending` too, with expand_job's outbox marker (tasks/expand.py): a
            # track its broker send never reached is due here, never stranded.
            .where(Track.state.in_((TrackState.WAITING, TrackState.PENDING)), Track.scheduled_at <= now)
            .order_by(Job.priority.desc(), Track.scheduled_at.asc())
            .with_for_update(skip_locked=True, of=Track)
        ).all()
        due_tracks = [track for track, _ in due_rows]
        for track in due_tracks:
            track.state = TrackState.QUEUED
        db.commit()

        for track, user_id in due_rows:
            events.publish_track_event(
                user_id,
                track.id,
                track.job_id,
                track.state.value,
                attempt_count=track.attempt_count,
                **track_song_meta(track.song_json),
            )

        # v62 (F1): a `waiting` track's dispatch can turn its job `active` again; one bulk
        # status check for the jobs dispatched. Before the sends (the commit above already made
        # the moves), so a broker error part-way can't leave them unpublished (review round 2);
        # it ends the transaction, so the ids are read first.
        track_ids = [str(track.id) for track in due_tracks]
        job_status.publish_changes(db, {track.job_id for track in due_tracks})

        for track_id in track_ids:
            download_track.delay(track_id)
    finally:
        db.close()


@celery_app.task(name="app.tasks.beat.archive_due_jobs")
def archive_due_jobs() -> None:
    """Hourly (not every 30s like dispatch_due_tracks -- this is housekeeping, and it
    competes with that task for the same worker-meta process). Iterates every user with
    a non-null `retention_days` and archives their eligible jobs older than that many
    days; a null retention_days (the default) means this user is never touched."""
    db = SessionLocal()
    try:
        user_rows = db.execute(
            select(UserSettings.user_id, UserSettings.retention_days).where(
                UserSettings.retention_days.is_not(None)
            )
        ).all()
        for user_id, retention_days in user_rows:
            jobs = archive.archive_jobs(db, user_id, older_than=timedelta(days=retention_days))
            for job in jobs:
                logger.info("archive_due_jobs: archived job %s for user %s", job.id, user_id)
                events.publish_job_event(user_id, job.id, job.state.value, archived=True)
    finally:
        db.close()


# --- v74: the upstream status sync --------------------------------------------------------------

# The failing streak lives in Redis: worker-meta's children are recycled (worker_max_tasks_per_child),
# so a process-local one would neither throttle its log lines nor ever reach the hour.
SYNC_FAILING_SINCE_KEY = "spotdl:upstream-sync:failing-since"
SYNC_LAST_FAILURE_KEY = "spotdl:upstream-sync:last-failure"
SYNC_LOGGED_KEY = "spotdl:upstream-sync:logged"
SYNC_ALERTED_KEY = "spotdl:upstream-sync:alerted"
SYNC_GUARD_LOGGED_KEY = "spotdl:upstream-sync:guard-logged"
SYNC_LAST_ADMIN_LOGGED_KEY = "spotdl:upstream-sync:last-admin-logged"
SYNC_ALERT_AFTER = timedelta(hours=1)
# A failure this many intervals after the last one starts a new streak (the sync was off, or no
# user was there to ask): its age is never an earlier streak's.
SYNC_STREAK_GAP_INTERVALS = 3


def _sync_failed(reason: str) -> None:
    """No verdict: nothing changes. One log line when the streak starts, then one per
    RedisOutageLog.STILL_DOWN_EVERY (v59's throttle), and one alert once it passes the hour."""
    now = time.time()
    gap = SYNC_STREAK_GAP_INTERVALS * (get_settings().upstream_status_sync_seconds or 300)
    try:
        client = alerts._redis()
        since, last = client.get(SYNC_FAILING_SINCE_KEY), client.get(SYNC_LAST_FAILURE_KEY)
        if since is None or last is None or now - float(last) > gap:
            since = now
            client.set(SYNC_FAILING_SINCE_KEY, str(now))
            client.delete(SYNC_ALERTED_KEY)
            client.delete(SYNC_LOGGED_KEY)
        else:
            since = float(since)
        client.set(SYNC_LAST_FAILURE_KEY, str(now))
        log = client.set(SYNC_LOGGED_KEY, "1", nx=True, ex=int(alerts.RedisOutageLog.STILL_DOWN_EVERY))
        alert = now - since >= SYNC_ALERT_AFTER.total_seconds() and client.set(SYNC_ALERTED_KEY, "1", nx=True)
    except (redis.RedisError, ValueError):
        logger.warning("sync_upstream_status: the upstream gave no verdict (%s); nothing changed", reason)
        return
    if log:
        if since == now:
            logger.warning("sync_upstream_status: the upstream gave no verdict (%s); nothing changed", reason)
        else:
            logger.warning(
                "sync_upstream_status: still no verdict after %ss (%s); nothing changed", int(now - since), reason
            )
    if alert and not alerts.enqueue(
        alerts.CATEGORY_UPSTREAM_SYNC,
        f"failing-since:{int(since)}",
        f"spotdl: the vb2007.hu account-status sync has had no answer for over an hour ({reason}). "
        "Suspensions, deletions and admin changes upstream don't reach spotdl until it recovers.",
    ):
        # Not recorded (alerts off, or the outbox insert failed): the next failed run tries again
        # (review round 4), and the alert's own fingerprint keeps a recorded one from repeating.
        try:
            alerts._redis().delete(SYNC_ALERTED_KEY)
        except redis.RedisError:
            pass


def _sync_succeeded() -> None:
    try:
        client = alerts._redis()
        since = client.get(SYNC_FAILING_SINCE_KEY)
        if since is None:
            return
        for key in (SYNC_FAILING_SINCE_KEY, SYNC_LAST_FAILURE_KEY, SYNC_LOGGED_KEY, SYNC_ALERTED_KEY):
            client.delete(key)
        logger.info("sync_upstream_status: the upstream answers again after %ss", int(time.time() - float(since)))
    except (redis.RedisError, ValueError):
        pass


def _mass_cut_off_held(count: int, users: int) -> None:
    """Owner's guard: an answer that would cut off or demote more than half the users with access or
    admin at once (an upstream restore from an old backup, say) cuts off nobody and changes no admin
    flag. Logged throttled; alerted again once the alert cooldown (`alert_cooldown_minutes`) has passed."""
    try:
        log = alerts._redis().set(SYNC_GUARD_LOGGED_KEY, "1", nx=True, ex=int(alerts.RedisOutageLog.STILL_DOWN_EVERY))
    except redis.RedisError:
        log = True
    if log:
        logger.warning(
            "sync_upstream_status: the upstream says %d of %d user(s) with access or admin are to be cut off or demoted; "
            "cutting off none of them (the mass cut-off guard)",
            count,
            users,
        )
    alerts.enqueue(
        alerts.CATEGORY_UPSTREAM_SYNC,
        "mass-cut-off",
        f"spotdl: vb2007.hu's answer would cut off or demote {count} of {users} spotdl users with access or admin at once. "
        "None of them was cut off: check the upstream, then end their access by hand on /users if it's real.",
    )


def _is_listed(db, email: str) -> bool:
    """An allowlist row, locked `FOR SHARE` until the caller's commit (is_allowed's lock): a
    removal committing meanwhile waits, then sees the result."""
    return (
        db.execute(select(AllowedEmail.email).where(AllowedEmail.email == email).with_for_update(read=True)).first()
        is not None
    )


def _apply_statuses(db, users, statuses) -> tuple[dict[str, int], int]:
    """Acts on one complete answer, user by user: (the counts, how many users failed). Suspended or
    deleted: sessions and streams end (v69's path, jobs not held). A username or superuser
    flag that differs is written by the login's rules: a truthy name only, a known flag only (a
    deleted account is no superuser), never the dev ADMIN_EMAIL override's row, and admin granted
    only to an address on the allowlist (the login never reads an off-list identity's `isSuperuser`)."""
    counts = {"cut_off": 0, "renamed": 0, "admin_gained": 0, "admin_lost": 0}
    dev_admin = allowlist.admin_address()
    # Who has anything to end, in one read: a suspended user's later runs find nothing to do. A
    # session past the idle timeout is no access (nothing purges those rows, so counting them would
    # dilute the guard below: live review round 2); `get_valid_session` deletes it when it's shown.
    idle_since = datetime.now(timezone.utc) - SESSION_IDLE_TIMEOUT
    reachable = set(
        db.execute(
            # v75 (owner): sessions only. Keys are vb2007.hu's now, and it refuses a suspended or
            # deleted account's keys itself.
            select(UserSession.user_id).where(UserSession.last_seen_at > idle_since)
        ).scalars()
    )
    db.commit()
    gone = {
        user_id
        for user_id, email, _, _ in users
        if isinstance(statuses.get(email), upstream_auth.Missing) or getattr(statuses.get(email), "suspended", False)
    }
    # The guard weighs the users this answer could hurt (anyone with access to end, and any admin it
    # would demote) against the users who have access or are admin: idle and removed rows never
    # dilute it (review round 2: an admin with no session and one keyed user, both "gone", slipped
    # under it). An admin it couldn't touch isn't counted (review round 3).
    # Who this answer would make admin (one read of the allowlist rows it needs): a superuser moved
    # upstream from one account to another is a grant beside a demotion (review round 5).
    candidates = [
        email
        for _, email, _, is_admin in users
        if not is_admin
        and email != dev_admin
        and getattr(statuses.get(email), "is_superuser", None) is True
        and not getattr(statuses.get(email), "suspended", True)
    ]
    granted = (
        set(db.execute(select(AllowedEmail.email).where(AllowedEmail.email.in_(candidates))).scalars())
        if candidates
        else set()
    )
    db.commit()
    # The admin kept as the last one is decided first, so the guard never counts them (round 5).
    protected = _last_admin_kept(users, statuses, dev_admin, gone, granted)
    admins = {user_id for user_id, email, _, is_admin in users if is_admin and email != dev_admin}
    would_demote = {
        user_id
        for user_id, email, _, _ in users
        if user_id in admins
        and user_id != protected
        and (isinstance(statuses.get(email), upstream_auth.Missing) or getattr(statuses.get(email), "is_superuser", None) is False)
    }
    active = reachable | admins
    affected = ((gone & reachable) - {protected}) | would_demote
    guarded = len(affected) > 1 and 2 * len(affected) > len(active)
    if guarded:
        _mass_cut_off_held(len(affected), len(active))
        protected = None
    elif protected is not None:
        _log_last_admin(protected)
    errors = 0
    for user_id, email, username, is_admin in users:
        status = statuses.get(email)
        if status is None:
            continue
        try:
            _apply_one(db, counts, user_id, email, username, is_admin, status, dev_admin, reachable, guarded, protected)
        except Exception as exc:
            # One user's failure never stops the others'. By type only: a database error's text
            # carries its statement's parameters (addresses).
            db.rollback()
            errors += 1
            logger.error("sync_upstream_status: acting on user %s failed (%s)", user_id, type(exc).__name__)
    return counts, errors


def _last_admin_kept(users, statuses, dev_admin, gone, granted):
    """Owner's rule (review round 4): the sync never demotes the last admin; their own next sign-in
    applies the upstream's answer, as v72's login does, and they keep their access (sessions; a key while vb2007.hu
    still names their address) until then, or a sole admin whose vb2007.hu address changed couldn't list the new one. When this
    answer would leave no admin, the
    one kept is decided here, before any write, never by row order (live review round 3): an admin
    still there upstream before a deleted or suspended one, then by id. None: someone stays admin
    who can sign in (a suspended one can't: round 5), or this run grants one (`granted`)."""
    admins = [(user_id, email) for user_id, email, _, is_admin in users if is_admin]

    def keeps(email) -> bool:
        status = statuses.get(email)
        if email == dev_admin or status is None:
            return True
        if isinstance(status, upstream_auth.Missing) or status.suspended:
            return False
        return status.is_superuser is not False

    if granted or not admins or any(keeps(email) for _, email in admins):
        return None
    return min(admins, key=lambda admin: (admin[0] in gone, str(admin[0])))[0]


def _log_last_admin(user_id) -> None:
    try:
        log = alerts._redis().set(SYNC_LAST_ADMIN_LOGGED_KEY, "1", nx=True, ex=3600)
    except redis.RedisError:
        log = True
    if log:
        logger.warning(
            "sync_upstream_status: user %s is the last admin (the upstream calls no admin who can sign "
            "in its superuser); left to their next sign-in",
            user_id,
        )


def _apply_one(db, counts, user_id, email, username, is_admin, status, dev_admin, reachable, guarded, protected) -> None:
    missing = isinstance(status, upstream_auth.Missing)
    unavailable = missing or status.suspended
    # The kept last admin keeps their access too (owner): an address changed upstream answers "no
    # account", and with no admin left signed in, nobody could list the new one.
    end = unavailable and user_id in reachable and not guarded and user_id != protected
    # Their watches pause while the account is gone, and resume when it's back (neither on a guarded
    # answer, which can't be trusted either way: review round 5).
    if unavailable and not guarded:
        db.execute(
            update(User)
            .where(User.id == user_id, User.upstream_unavailable_at.is_(None))
            .values(upstream_unavailable_at=func.now())
        )
        db.commit()
    elif not unavailable and not guarded:
        db.execute(
            update(User)
            .where(User.id == user_id, User.upstream_unavailable_at.is_not(None))
            .values(upstream_unavailable_at=None)
        )
        db.commit()
    if not missing and status.username and status.username != username:
        renamed = db.execute(
            update(User)
            .where(User.id == user_id, User.username.is_not_distinct_from(username))
            .values(username=status.username)
            .returning(User.id)
        ).scalar_one_or_none()
        db.commit()
        if renamed is not None:
            counts["renamed"] += 1
            logger.info("sync_upstream_status: user %s renamed upstream", user_id)
    # A deleted account is no superuser. A guarded answer can't be trusted, so it changes no admin
    # flag either way (review round 3: an old backup's `isSuperuser: false` demoted, and cut off, a
    # no-row admin in a guarded run).
    superuser = None if guarded else (False if missing else status.is_superuser)
    demoted_unlisted = False
    if user_id == protected:
        superuser = None
    if superuser is not None and superuser != is_admin and email != dev_admin:
        # Never granted to a suspended account (the login never could be: vb2007.hu refuses it),
        # nor to an address off the allowlist (review rounds 1, 4).
        if superuser and (status.suspended or not _is_listed(db, email)):
            db.rollback()
        else:
            # Only from the flag this run read: a login that changed it meanwhile wins.
            changed = db.execute(
                update(User)
                .where(User.id == user_id, User.is_admin.is_(is_admin))
                .values(is_admin=superuser)
                .returning(User.id)
            ).scalar_one_or_none()
            # Still uncommitted when demoting: the allowlist is read in the same transaction, and a
            # no-row admin's cut-off commits it, so a failed cut-off rolls the demotion back and the
            # next run tries both again (review round 3).
            demoted_unlisted = changed is not None and not superuser and not allowlist.is_allowed(db, email)
            if demoted_unlisted:
                # Allowed only as the admin (no row): cut off as v72's login does (jobs held, `add` resumes them).
                allowlist.cut_off(db, user_id)
                counts["cut_off"] += 1
            else:
                db.commit()
            if changed is not None and superuser:
                counts["admin_gained"] += 1
                logger.info("sync_upstream_status: user %s is the upstream's superuser: now admin", user_id)
            elif changed is not None:
                counts["admin_lost"] += 1
                logger.info("sync_upstream_status: user %s is no longer the upstream's superuser: admin lost", user_id)
                if not demoted_unlisted and not end:
                    # v72: their streams close, and each page's reconnect reloads it without the admin chrome.
                    events.publish_control(user_id, events.CONTROL_ADMIN_LOST)
    if end and not demoted_unlisted:
        # A suspension's page says the account is suspended; a deletion's (or a changed address's)
        # says access was removed, which is what it is (review round 2). No hold either way.
        control = events.CONTROL_REVOKED if missing else events.CONTROL_ACCOUNT_UNAVAILABLE
        allowlist.cut_off(db, user_id, hold_jobs=False, control=control)
        counts["cut_off"] += 1


@celery_app.task(name="app.tasks.beat.sync_upstream_status")
def sync_upstream_status() -> dict[str, int] | None:
    """v74: every `users` row's upstream state (API-3, one bulk call per 200), acted on. Off when
    UPSTREAM_STATUS_SYNC_SECONDS is 0. No verdict (an outage, a 5xx, a refusal, a malformed
    answer) changes nothing: an upstream outage never ends anything."""
    if not get_settings().upstream_status_sync_seconds:
        return None
    db = SessionLocal()
    try:
        users = db.execute(select(User.id, User.email, User.username, User.is_admin)).all()
        db.commit()
        if not users:
            return None
        try:
            statuses = asyncio.run(upstream_auth.account_status([email for _, email, _, _ in users]))
        except upstream_auth.StatusUnavailable as exc:
            _sync_failed(str(exc))
            return None
        try:
            counts, errors = _apply_statuses(db, users, statuses)
        except Exception as exc:
            # By type only: a database error's text carries its statement's parameters (addresses).
            db.rollback()
            _sync_failed(f"acting on the answer failed ({type(exc).__name__})")
            return None
        if errors:
            # Part of the answer never landed: a streak like no answer at all, so it alerts if it lasts.
            _sync_failed(f"acting on the answer failed for {errors} user(s)")
        else:
            _sync_succeeded()
        logger.info(
            "sync_upstream_status: %d account(s) answered; %d cut off, %d renamed, %d admin gained, %d admin lost",
            len(statuses),
            counts["cut_off"],
            counts["renamed"],
            counts["admin_gained"],
            counts["admin_lost"],
        )
        return counts
    finally:
        db.close()
