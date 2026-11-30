from datetime import datetime, timedelta, timezone

import pytest
from concurrency import Gate, Thread, blocked_or_done
from sqlalchemy import event

from app.models import (
    Job,
    JobSourceType,
    JobState,
    Track,
    TrackAttempt,
    TrackAttemptOutcome,
    TrackState,
    User,
    UserSettings,
)
from app.services import events, retry
from app.tasks import beat as beat_task


def _owner(db_session) -> User:
    user = db_session.query(User).filter(User.email == "owner@example.com").one_or_none()
    if user is None:
        user = User(email="owner@example.com", is_admin=False)
        db_session.add(user)
        db_session.flush()
    return user


class _NonClosingSession:
    """See test_download_task.py — download_track's db.close() would otherwise detach
    objects the test still needs to assert against."""

    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


def _make_track(db_session, *, state, scheduled_at=None, spotify_track_id="abc123", job_priority=0):
    job = Job(
        source_url="https://open.spotify.com/track/abc",
        source_type=JobSourceType.TRACK,
        priority=job_priority,
        user_id=_owner(db_session).id,
    )
    db_session.add(job)
    db_session.commit()

    track = Track(
        job_id=job.id,
        spotify_track_id=spotify_track_id,
        song_json={"name": "Song A"},
        state=state,
        scheduled_at=scheduled_at,
    )
    db_session.add(track)
    db_session.commit()
    return track


def _patch_session(monkeypatch, db_session):
    monkeypatch.setattr(beat_task, "SessionLocal", lambda: _NonClosingSession(db_session))


def test_dispatch_due_tracks_dispatches_and_flips_state(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    due = _make_track(
        db_session, state=TrackState.WAITING, scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    not_due = _make_track(
        db_session,
        state=TrackState.WAITING,
        scheduled_at=datetime.now(timezone.utc) + timedelta(hours=1),
        spotify_track_id="def456",
    )

    dispatched_ids = []
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: dispatched_ids.append(track_id))

    published = []
    monkeypatch.setattr(
        events, "publish_track_event", lambda *args, **kwargs: published.append((args, kwargs))
    )

    beat_task.dispatch_due_tracks()

    assert dispatched_ids == [str(due.id)]
    assert db_session.get(Track, due.id).state == TrackState.QUEUED
    assert db_session.get(Track, not_due.id).state == TrackState.WAITING
    assert [args for args, _ in published] == [(_owner(db_session).id, due.id, due.job_id, "queued")]
    assert published[0][1]["title"] == "Song A"


def test_dispatch_due_tracks_skips_entirely_while_breaker_tripped(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    due = _make_track(
        db_session, state=TrackState.WAITING, scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )

    worker_state = retry.get_worker_state(db_session)
    worker_state.breaker_tripped_until = datetime.now(timezone.utc) + timedelta(hours=1)
    db_session.commit()

    def _fail_if_called(track_id):
        raise AssertionError("download_track should not be dispatched while the breaker is tripped")

    monkeypatch.setattr(beat_task.download_track, "delay", _fail_if_called)

    beat_task.dispatch_due_tracks()

    assert db_session.get(Track, due.id).state == TrackState.WAITING


def test_dispatch_due_tracks_records_an_expired_breaker_pause_as_released_once(db_session, monkeypatch):
    """v44: the first tick after a trip's pause runs out records its release at the pause's
    own end time; later ticks record nothing more."""
    from app.models import BreakerEvent, BreakerEventKind, WorkerState

    _patch_session(monkeypatch, db_session)
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: None)
    ended = datetime.now(timezone.utc) - timedelta(seconds=20)
    worker_state = retry.get_worker_state(db_session)
    worker_state.breaker_trip_count = 1
    worker_state.breaker_tripped_until = ended
    db_session.commit()

    beat_task.dispatch_due_tracks()
    beat_task.dispatch_due_tracks()

    events = db_session.query(BreakerEvent).all()
    assert [(e.kind, e.manual) for e in events] == [(BreakerEventKind.RELEASED, False)]
    assert events[0].occurred_at.replace(tzinfo=timezone.utc) == ended
    # Escalation is kept until a success, exactly as before.
    assert db_session.get(WorkerState, 1).breaker_trip_count == 1


def test_dispatch_due_tracks_records_nothing_while_the_pause_runs(db_session, monkeypatch):
    from app.models import BreakerEvent

    _patch_session(monkeypatch, db_session)
    worker_state = retry.get_worker_state(db_session)
    worker_state.breaker_tripped_until = datetime.now(timezone.utc) + timedelta(minutes=5)
    db_session.commit()

    beat_task.dispatch_due_tracks()

    assert db_session.query(BreakerEvent).count() == 0


def _make_job(db_session, owner, *, job_state=JobState.EXPANDED, track_states=()) -> Job:
    job = Job(
        source_url="https://open.spotify.com/album/x",
        source_type=JobSourceType.ALBUM,
        state=job_state,
        user_id=owner.id,
    )
    db_session.add(job)
    db_session.commit()
    for index, state in enumerate(track_states):
        db_session.add(
            Track(
                job_id=job.id,
                spotify_track_id=f"{job.id}-{index}",
                song_json={"name": "Song"},
                state=state,
            )
        )
    db_session.commit()
    return job


def _set_retention(db_session, user, days) -> None:
    db_session.add(UserSettings(user_id=user.id, retention_days=days))
    db_session.commit()


def test_archive_due_jobs_archives_settled_jobs_past_the_users_retention_threshold(
    db_session, monkeypatch
):
    _patch_session(monkeypatch, db_session)
    owner = _owner(db_session)
    _set_retention(db_session, owner, 1)
    job = _make_job(db_session, owner, track_states=(TrackState.COMPLETED,))
    stale = datetime.now(timezone.utc) - timedelta(days=10)
    for track in db_session.query(Track).filter(Track.job_id == job.id):
        track.updated_at = stale
    db_session.commit()

    published = []
    monkeypatch.setattr(events, "publish_job_event", lambda *a, **kw: published.append((a, kw)))

    beat_task.archive_due_jobs()

    assert db_session.get(Job, job.id).archived_at is not None
    assert published == [((owner.id, job.id, "expanded"), {"archived": True})]


def test_archive_due_jobs_never_archives_a_waiting_job_even_when_old(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    owner = _owner(db_session)
    _set_retention(db_session, owner, 1)
    job = _make_job(db_session, owner, track_states=(TrackState.WAITING,))
    long_ago = datetime.now(timezone.utc) - timedelta(days=365)
    job.created_at = long_ago
    for track in db_session.query(Track).filter(Track.job_id == job.id):
        track.updated_at = long_ago
    db_session.commit()
    monkeypatch.setattr(events, "publish_job_event", lambda *a, **kw: None)

    beat_task.archive_due_jobs()

    assert db_session.get(Job, job.id).archived_at is None


def test_archive_due_jobs_skips_users_with_null_retention(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    owner = _owner(db_session)
    # No UserSettings row at all -- the default, unset state -- must be treated the same
    # as an explicit retention_days=None: never touched by the sweep.
    job = _make_job(db_session, owner, track_states=(TrackState.COMPLETED,))
    for track in db_session.query(Track).filter(Track.job_id == job.id):
        track.updated_at = datetime.now(timezone.utc) - timedelta(days=365)
    db_session.commit()
    monkeypatch.setattr(events, "publish_job_event", lambda *a, **kw: None)

    beat_task.archive_due_jobs()

    assert db_session.get(Job, job.id).archived_at is None


def test_dispatch_due_tracks_orders_by_job_priority_over_scheduled_at(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    now = datetime.now(timezone.utc)
    # low-priority job's track became due first (earlier scheduled_at) -- priority must
    # still win, dispatching the high-priority job's track first among everything due.
    low = _make_track(
        db_session,
        state=TrackState.WAITING,
        scheduled_at=now - timedelta(minutes=10),
        spotify_track_id="low",
        job_priority=0,
    )
    high = _make_track(
        db_session,
        state=TrackState.WAITING,
        scheduled_at=now - timedelta(minutes=1),
        spotify_track_id="high",
        job_priority=5,
    )

    dispatched_ids = []
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: dispatched_ids.append(track_id))
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)

    beat_task.dispatch_due_tracks()

    assert dispatched_ids == [str(high.id), str(low.id)]


def test_dispatch_due_tracks_priority_never_pulls_forward_a_not_yet_due_track(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    now = datetime.now(timezone.utc)
    # High-priority job's track is still waiting out its ladder delay -- priority only
    # reorders among tracks already due, it cannot make this one jump ahead.
    due_low = _make_track(
        db_session,
        state=TrackState.WAITING,
        scheduled_at=now - timedelta(minutes=1),
        spotify_track_id="low",
        job_priority=0,
    )
    not_due_high = _make_track(
        db_session,
        state=TrackState.WAITING,
        scheduled_at=now + timedelta(hours=1),
        spotify_track_id="high",
        job_priority=5,
    )

    dispatched_ids = []
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: dispatched_ids.append(track_id))
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)

    beat_task.dispatch_due_tracks()

    assert dispatched_ids == [str(due_low.id)]
    assert db_session.get(Track, not_due_high.id).state == TrackState.WAITING


def test_dispatch_due_tracks_reclaims_stale_downloading_track(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    stuck = _make_track(db_session, state=TrackState.DOWNLOADING)
    stuck.updated_at = datetime.now(timezone.utc) - beat_task.stale_track_after() - timedelta(minutes=1)
    db_session.commit()

    dispatched_ids = []
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: dispatched_ids.append(track_id))
    published = []
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: published.append((args, kwargs)))

    beat_task.dispatch_due_tracks()

    # Reclaimed to WAITING with scheduled_at=now, which this same tick's due-tracks query
    # then picks straight back up (its scheduled_at is already <= "now" computed just after)
    # -- no reason to force an extra 30s wait once the decision to retry has been made.
    refreshed = db_session.get(Track, stuck.id)
    assert refreshed.state == TrackState.QUEUED
    assert dispatched_ids == [str(stuck.id)]
    published_states = [args[3] for args, kwargs in published]
    assert published_states == ["waiting", "queued"]
    # v23: the reclaim path's RETURNING clause carries song_json alongside id/job_id
    # specifically so this event isn't metadata-less -- a bulk update has no ORM `Track`
    # to read title/artists/album off otherwise.
    assert all(kwargs.get("title") == "Song A" for _, kwargs in published)


def test_dispatch_due_tracks_reclaim_records_a_track_attempt(db_session, monkeypatch):
    """v31: a track stuck past the staleness threshold used to be reclaimed with no
    `track_attempts` row at all -- the one gap in v24's per-attempt history."""
    _patch_session(monkeypatch, db_session)
    stuck_since = datetime.now(timezone.utc) - beat_task.stale_track_after() - timedelta(minutes=1)
    stuck = _make_track(db_session, state=TrackState.DOWNLOADING)
    stuck.attempt_count = 2
    stuck.updated_at = stuck_since
    db_session.commit()

    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: None)
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)

    beat_task.dispatch_due_tracks()

    attempt = db_session.query(TrackAttempt).filter(TrackAttempt.track_id == stuck.id).one()
    # v35: the track's first row is number 1, whatever tracks.attempt_count says.
    assert attempt.attempt_number == 1
    assert attempt.outcome == TrackAttemptOutcome.FAILED
    assert attempt.error_type is None
    assert "stuck" in attempt.error_message
    assert attempt.started_at.replace(tzinfo=timezone.utc) == stuck_since.replace(tzinfo=timezone.utc)


def test_dispatch_due_tracks_leaves_recent_downloading_track_alone(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    fresh = _make_track(db_session, state=TrackState.DOWNLOADING)
    # updated_at defaults to "now" via server_default -- well within the stale window.

    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: None)
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)

    beat_task.dispatch_due_tracks()

    assert db_session.get(Track, fresh.id).state == TrackState.DOWNLOADING


def test_dispatch_due_tracks_redispatches_a_stale_unmarked_pending_track(db_session, monkeypatch):
    """Production, 2026-11-29: a Postgres restart made download_track raise on 1131 freshly
    expanded tracks; their messages were acked, and the tracks sat `pending` with no marker,
    which neither dispatch nor the stale sweep ever looked at again."""
    _patch_session(monkeypatch, db_session)
    stale = datetime.now(timezone.utc) - beat_task.stale_track_after() - timedelta(minutes=1)
    owner = _owner(db_session)
    orphan = _make_track(db_session, state=TrackState.PENDING)
    young = _make_track(db_session, state=TrackState.PENDING, spotify_track_id="young")
    held_job = _make_job(db_session, owner, track_states=[TrackState.PENDING])
    held_job.held_at = stale
    cancelled_job = _make_job(db_session, owner, job_state=JobState.CANCELLED, track_states=[TrackState.PENDING])
    db_session.commit()
    held, cancelled = (db_session.query(Track).filter(Track.job_id == job.id).one() for job in (held_job, cancelled_job))
    for track in (orphan, held, cancelled):
        track.updated_at = stale
    db_session.commit()

    dispatched_ids = []
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: dispatched_ids.append(track_id))
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)

    beat_task.dispatch_due_tracks()

    assert dispatched_ids == [str(orphan.id)]
    assert db_session.get(Track, orphan.id).state == TrackState.QUEUED
    for untouched in (young, held, cancelled):
        db_session.refresh(untouched)
        assert (untouched.state, untouched.scheduled_at) == (TrackState.PENDING, None)
    # Re-armed, not reclaimed: it never ran, so no attempt row is owed.
    assert db_session.query(TrackAttempt).count() == 0


def test_dispatch_due_tracks_skips_entirely_while_paused(db_session, monkeypatch):
    _patch_session(monkeypatch, db_session)
    due = _make_track(
        db_session, state=TrackState.WAITING, scheduled_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )

    worker_state = retry.get_worker_state(db_session)
    worker_state.paused = True
    db_session.commit()

    def _fail_if_called(track_id):
        raise AssertionError("download_track should not be dispatched while paused")

    monkeypatch.setattr(beat_task.download_track, "delay", _fail_if_called)

    beat_task.dispatch_due_tracks()

    assert db_session.get(Track, due.id).state == TrackState.WAITING


@pytest.mark.parametrize(
    "stuck_state, expected",
    [(TrackState.DOWNLOADING, (1, 1)), (TrackState.QUEUED, (0, 0))],
)
def test_reclaim_counts_an_attempt_only_when_the_track_was_downloading(
    db_session, monkeypatch, stuck_state, expected
):
    """v35 (a): a track stuck `downloading` went out to the network and its invocation died;
    one stuck `queued` never ran, so its reclaim row is neither an attempt nor a failure."""
    _patch_session(monkeypatch, db_session)
    stuck = _make_track(db_session, state=stuck_state)
    stuck.updated_at = datetime.now(timezone.utc) - beat_task.stale_track_after() - timedelta(minutes=1)
    db_session.commit()
    monkeypatch.setattr(beat_task.download_track, "delay", lambda track_id: None)
    published = []
    monkeypatch.setattr(events, "publish_track_event", lambda *a, **k: published.append(k))

    beat_task.dispatch_due_tracks()

    refreshed = db_session.get(Track, stuck.id)
    assert (refreshed.attempts_made, refreshed.failure_count) == expected
    row = db_session.query(TrackAttempt).filter(TrackAttempt.track_id == stuck.id).one()
    if stuck_state == TrackState.QUEUED:
        assert row.outcome == TrackAttemptOutcome.HELD
        assert row.error_message is None and "still queued" in row.warning_message
    else:
        assert row.outcome == TrackAttemptOutcome.FAILED
    assert refreshed.attempt_count == 0  # the ladder input never moves on a reclaim
    assert (published[0]["attempts_made"], published[0]["failure_count"]) == expected


def test_reclaim_leaves_a_track_completed_after_its_snapshot_on_real_connections(committed_db, monkeypatch):
    """v51, on two real connections: the stale sweep reads its snapshot (the track is
    `downloading`, stuck past the threshold), the download then commits `completed`, and only
    then does the sweep's UPDATE run. A completed track must stay completed (v55, E2: the
    UPDATE re-checks the snapshotted state), and the sweep records no attempt for it."""
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)
    stuck_since = datetime.now(timezone.utc) - beat_task.stale_track_after() - timedelta(minutes=1)
    with committed_db() as db:
        user = User(email="owner@example.com", is_admin=False)
        db.add(user)
        db.flush()
        job = Job(
            source_url="https://open.spotify.com/track/abc",
            source_type=JobSourceType.TRACK,
            user_id=user.id,
            state=JobState.EXPANDED,
        )
        db.add(job)
        db.flush()
        track = Track(job_id=job.id, spotify_track_id="abc123", song_json={"name": "Song A"},
                      state=TrackState.DOWNLOADING, updated_at=stuck_since)
        db.add(track)
        db.commit()
        track_id = track.id
    gate = Gate("reclaim: stale snapshot read, before its UPDATE")

    def reclaim():
        with committed_db() as db:
            event.listen(db, "do_orm_execute", lambda state: state.is_update and gate())
            beat_task._reclaim_stale_tracks(db)

    reclaimer = Thread(reclaim, name="stale-track reclaim")
    gate.wait_reached()

    def complete():  # the download's own success commit
        with committed_db() as db:
            track = db.get(Track, track_id)
            track.state = TrackState.COMPLETED
            track.output_path = "/downloads/song-a.mp3"
            db.commit()

    # In a thread: a fix that row-locks the sweep's snapshot makes this commit wait for the
    # sweep, and either way the gate opens once it has finished or blocked.
    completer = Thread(complete, name="download's completed commit")
    blocked_or_done(completer)
    gate.open()
    reclaimer.join()
    completer.join()

    with committed_db() as db:
        assert db.get(Track, track_id).state == TrackState.COMPLETED
        assert db.query(TrackAttempt).filter(TrackAttempt.track_id == track_id).count() == 0


def test_reclaim_leaves_a_queued_track_that_started_downloading_after_its_snapshot(committed_db, monkeypatch):
    """v55 (E2), the other snapshotted state: the sweep snapshots a track stuck `queued`, its
    message then starts and commits `downloading` (fresh updated_at), and only then does the
    sweep's UPDATE run. The download owns the track now; the sweep must not reset it to
    `waiting` or write a `held` row for it."""
    monkeypatch.setattr(events, "publish_track_event", lambda *args, **kwargs: None)
    stuck_since = datetime.now(timezone.utc) - beat_task.stale_track_after() - timedelta(minutes=1)
    with committed_db() as db:
        user = User(email="owner@example.com", is_admin=False)
        db.add(user)
        db.flush()
        job = Job(
            source_url="https://open.spotify.com/track/abc",
            source_type=JobSourceType.TRACK,
            user_id=user.id,
            state=JobState.EXPANDED,
        )
        db.add(job)
        db.flush()
        track = Track(job_id=job.id, spotify_track_id="abc123", song_json={"name": "Song A"},
                      state=TrackState.QUEUED, updated_at=stuck_since)
        db.add(track)
        db.commit()
        track_id = track.id
    gate = Gate("reclaim: stale snapshot read, before its UPDATE")

    def reclaim():
        with committed_db() as db:
            event.listen(db, "do_orm_execute", lambda state: state.is_update and gate())
            beat_task._reclaim_stale_tracks(db)

    reclaimer = Thread(reclaim, name="stale-track reclaim")
    gate.wait_reached()

    def start_downloading():  # download_track's guarded `downloading` write
        with committed_db() as db:
            track = db.get(Track, track_id)
            track.state = TrackState.DOWNLOADING
            db.commit()

    starter = Thread(start_downloading, name="download's downloading commit")
    blocked_or_done(starter)
    gate.open()
    reclaimer.join()
    starter.join()

    with committed_db() as db:
        assert db.get(Track, track_id).state == TrackState.DOWNLOADING
        assert db.query(TrackAttempt).filter(TrackAttempt.track_id == track_id).count() == 0
