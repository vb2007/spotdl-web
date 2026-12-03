"""v74: the upstream status sync. `upstream_auth.account_status` against API-3's documented answer
(tests/fixtures/upstream_auth.json) through `httpx.MockTransport`, and beat's
`sync_upstream_status` acting on it: deleted (missing), suspended, renamed, superuser gained and
lost, and no verdict (outage, 5xx, refusal, malformed) changing nothing. The failing streak's alert
goes through the v59 outbox (tests/alert_support.py)."""

import base64
import json
import logging
import uuid
from pathlib import Path

import httpx
import pytest
from alert_support import configured, fake_redis, sessions  # noqa: F401
from sqlalchemy import select

from app.config import Settings, get_settings
from app.models import AlertOutbox, AllowedEmail, ApiKey, Job, JobSourceType, JobState, Track, TrackState, User, UserSession
from app.services import allowlist, api_keys, events, upstream_auth
from app.services.sessions import create_session
from app.tasks import beat as beat_task

UPSTREAM = json.loads((Path(__file__).parent / "fixtures" / "upstream_auth.json").read_text())


def _install(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    # A second install in one test replaces the first rather than wrapping it.
    real = getattr(httpx.AsyncClient, "real", httpx.AsyncClient)

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(record)
        return real(*args, **kwargs)

    client.real = real
    monkeypatch.setattr(httpx, "AsyncClient", client)
    return seen


# A second admin the upstream calls its superuser: the sync never demotes the last admin (owner,
# review round 4), so a test of a demotion keeps one beside it (`_keeper`).
KEEPER = "keeper@example.com"


def _upstream(monkeypatch, accounts: dict[str, dict | None]) -> list[httpx.Request]:
    """An upstream that knows `accounts` (address -> its fields; None or absent: no account), plus
    KEEPER as its superuser, and answers every address asked, in order, as API-3 documents."""
    accounts = {KEEPER: {"isSuperuser": True}, **accounts}

    def handler(request):
        asked = json.loads(request.content)["emails"]
        answer = []
        for email in asked:
            fields = accounts.get(email)
            if fields is None:
                answer.append({"email": email, "exists": False})
            else:
                answer.append(
                    {"email": email, "exists": True, "id": "6745a1f2c3d4e5f601234567", "username": "someone",
                     "isSuperuser": False, "suspendedAt": None, **fields}
                )
        return httpx.Response(200, json={"accounts": answer})

    return _install(monkeypatch, handler)


def _answer(monkeypatch, response) -> list[httpx.Request]:
    def handler(request):
        if isinstance(response, Exception):
            raise response
        return response

    return _install(monkeypatch, handler)


async def _status(emails):
    return await upstream_auth.account_status(emails)


# --- the client --------------------------------------------------------------------------------


def test_the_documented_answer_is_read_by_address(monkeypatch):
    seen = _answer(monkeypatch, httpx.Response(200, json=UPSTREAM["status_ok"]))
    import asyncio

    result = asyncio.run(_status(["user@example.com", "gone@example.com"]))
    assert result == {
        "user@example.com": upstream_auth.AccountStatus(username="someone", is_superuser=False, suspended=False),
        "gone@example.com": upstream_auth.Missing(),
    }
    (request,) = seen
    settings = get_settings()
    assert request.method == "POST"
    assert str(request.url) == f"{settings.upstream_auth_base_url}/oauth/accounts/status"
    assert json.loads(request.content) == {"emails": ["user@example.com", "gone@example.com"]}
    # The client's own credentials, Basic: never a session, never an API key (no `admin:read`).
    expected = base64.b64encode(
        f"{settings.upstream_oauth_client_id}:{settings.upstream_oauth_client_secret.get_secret_value()}".encode()
    ).decode()
    assert request.headers["authorization"] == f"Basic {expected}"


def test_a_suspended_account_and_odd_fields(monkeypatch):
    import asyncio

    _upstream(
        monkeypatch,
        {
            "s@example.com": {"suspendedAt": "2026-12-01T10:00:00.000Z", "isSuperuser": True},
            "odd@example.com": {"username": "", "isSuperuser": "yes"},
        },
    )
    result = asyncio.run(_status(["s@example.com", "odd@example.com"]))
    assert result["s@example.com"] == upstream_auth.AccountStatus(username="someone", is_superuser=True, suspended=True)
    # A blank name or a flag that isn't a boolean is no value, never a change.
    assert result["odd@example.com"] == upstream_auth.AccountStatus(username=None, is_superuser=None, suspended=False)


def test_over_200_addresses_go_in_batches(monkeypatch):
    import asyncio

    seen = _upstream(monkeypatch, {})
    emails = [f"u{i}@example.com" for i in range(450)]
    result = asyncio.run(_status(emails))
    assert [len(json.loads(r.content)["emails"]) for r in seen] == [200, 200, 50]
    assert len(result) == 450 and all(isinstance(v, upstream_auth.Missing) for v in result.values())


def test_no_addresses_no_request(monkeypatch):
    import asyncio

    seen = _upstream(monkeypatch, {})
    assert asyncio.run(_status([])) == {}
    assert seen == []


def _entry(**fields):
    return {"email": "a@example.com", "exists": True, "username": "a", "isSuperuser": False, "suspendedAt": None, **fields}


@pytest.mark.parametrize(
    "response",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.Response(500, json={"error": "boom"}),
        httpx.Response(502, text="<html>bad gateway</html>"),
        httpx.Response(401, json=UPSTREAM["invalid_client"]),
        httpx.Response(403, json=UPSTREAM["status_forbidden"]),
        httpx.Response(429, json={"error": "Too many requests from this client: try again later.", "retryAfter": 60}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={}),
        httpx.Response(200, json={"accounts": []}),
        httpx.Response(200, json={"accounts": [_entry(), _entry()]}),
        httpx.Response(200, json={"accounts": [_entry(email="b@example.com")]}),
        httpx.Response(200, json={"accounts": [{"email": "a@example.com"}]}),
        httpx.Response(200, json={"accounts": [_entry(exists="false")]}),
        httpx.Response(200, json={"accounts": [{"email": "a@example.com", "exists": True, "username": "a"}]}),
        httpx.Response(200, json={"accounts": [_entry(suspendedAt="")]}),
        httpx.Response(200, json={"accounts": [_entry(suspendedAt=12)]}),
        httpx.Response(200, json={"accounts": [_entry(suspendedAt="false")]}),
        httpx.Response(200, json={"accounts": [_entry(suspendedAt="0")]}),
        httpx.Response(200, json={"accounts": [_entry(suspendedAt="2026-13-45T99:00:00Z")]}),
        httpx.Response(200, json={"accounts": ["a@example.com"]}),
    ],
    ids=[
        "unreachable", "timeout", "500", "502-html", "401", "403", "429", "not-json", "a-list", "no-accounts",
        "too-few", "too-many", "another-address", "no-exists", "exists-not-bool", "no-suspendedAt",
        "blank-suspendedAt", "suspendedAt-not-a-string", "suspendedAt-false", "suspendedAt-zero",
        "suspendedAt-impossible-date", "entry-not-an-object",
    ],
)
def test_anything_but_the_documented_answer_is_no_verdict(monkeypatch, response):
    import asyncio

    _answer(monkeypatch, response)
    with pytest.raises(upstream_auth.StatusUnavailable) as raised:
        asyncio.run(_status(["a@example.com"]))
    # A fixed reason, never the answer's text.
    assert "boom" not in str(raised.value) and "html" not in str(raised.value)


def test_a_failed_later_batch_is_no_verdict_for_any(monkeypatch):
    import asyncio

    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 2:
            return httpx.Response(503)
        asked = json.loads(request.content)["emails"]
        return httpx.Response(200, json={"accounts": [{"email": e, "exists": False} for e in asked]})

    _install(monkeypatch, handler)
    with pytest.raises(upstream_auth.StatusUnavailable):
        asyncio.run(_status([f"u{i}@example.com" for i in range(201)]))


# --- the beat task -----------------------------------------------------------------------------


class _NonClosing:
    def __init__(self, session):
        self._session = session

    def __getattr__(self, name):
        return getattr(self._session, name)

    def close(self):
        pass


@pytest.fixture()
def sync(db_session, monkeypatch, fake_redis):  # noqa: F811
    """The task on the test's session, switched on, its control publishes recorded."""
    monkeypatch.setattr(beat_task, "SessionLocal", lambda: _NonClosing(db_session))
    monkeypatch.setattr(get_settings(), "upstream_status_sync_seconds", 300)
    control: list[tuple[uuid.UUID, str]] = []
    monkeypatch.setattr(events, "publish_control", lambda user_id, kind: control.append((user_id, kind)))
    monkeypatch.setattr(allowlist, "_announce_jobs", lambda *a: None)
    monkeypatch.setattr(allowlist, "_remember_revoked", lambda *a: None)
    return control


def _user(db_session, email, *, is_admin=False, username=None, listed=True) -> User:
    user = User(email=email, is_admin=is_admin, username=username)
    db_session.add(user)
    if listed:
        db_session.add(AllowedEmail(email=email))
    db_session.flush()
    return user


def _keeper(db_session) -> User:
    return _user(db_session, KEEPER, is_admin=True)


def _pending_job(db_session, user) -> Job:
    job = Job(source_url="https://open.spotify.com/album/x", source_type=JobSourceType.ALBUM,
              state=JobState.EXPANDED, user_id=user.id)
    db_session.add(job)
    db_session.flush()
    db_session.add(Track(job_id=job.id, spotify_track_id=f"t-{job.id}", song_json={"name": "Song"}, state=TrackState.PENDING))
    db_session.commit()
    return job


def _sessions(db_session, user) -> int:
    return db_session.query(UserSession).filter(UserSession.user_id == user.id).count()


def _live_keys(db_session, user) -> int:
    return db_session.query(ApiKey).filter(ApiKey.user_id == user.id, ApiKey.revoked_at.is_(None)).count()


def test_a_run_where_nothing_changed_changes_nothing(db_session, monkeypatch, sync):
    a = _user(db_session, "a@example.com", username="alice")
    b = _user(db_session, "b@example.com", is_admin=True, username="bob")
    create_session(db_session, a.id)
    db_session.commit()
    seen = _upstream(monkeypatch, {"a@example.com": {"username": "alice"}, "b@example.com": {"username": "bob", "isSuperuser": True}})
    counts = beat_task.sync_upstream_status()
    assert counts == {"cut_off": 0, "renamed": 0, "admin_gained": 0, "admin_lost": 0}
    assert len(seen) == 1
    assert _sessions(db_session, a) == 1 and b.is_admin is True
    assert sync == []


@pytest.mark.parametrize("state", ["missing", "suspended"])
def test_a_deleted_or_suspended_account_loses_its_sessions_streams_and_keys_only(db_session, monkeypatch, sync, state):
    user = _user(db_session, "gone@example.com", username="gone")
    other = _user(db_session, "stays@example.com")
    create_session(db_session, user.id)
    create_session(db_session, user.id)
    create_session(db_session, other.id)
    api_keys.create_key(db_session, user.id, "ext")
    job = _pending_job(db_session, user)
    accounts = {"stays@example.com": {}}
    if state == "suspended":
        accounts["gone@example.com"] = {"username": "gone", "suspendedAt": "2026-12-01T10:00:00.000Z"}
    _upstream(monkeypatch, accounts)

    counts = beat_task.sync_upstream_status()

    assert counts["cut_off"] == 1
    assert _sessions(db_session, user) == 0 and _live_keys(db_session, user) == 0
    # A suspension's page says the vb2007.hu account is suspended; a deletion's that access was removed.
    expected = events.CONTROL_ACCOUNT_UNAVAILABLE if state == "suspended" else events.CONTROL_REVOKED
    assert sync == [(user.id, expected)]
    # Their row, account and jobs stay; nothing is held (no `add` would ever resume it).
    db_session.refresh(job)
    assert job.held_at is None
    assert db_session.get(AllowedEmail, "gone@example.com") is not None
    assert db_session.get(User, user.id) is not None
    assert _sessions(db_session, other) == 1

    # The next run finds nothing left to end: no second cut-off, no second publish.
    sync.clear()
    assert beat_task.sync_upstream_status()["cut_off"] == 0
    assert sync == []


def test_unsuspending_needs_no_spotdl_action(db_session, monkeypatch, sync):
    user = _user(db_session, "s@example.com")
    create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"s@example.com": {"suspendedAt": "2026-12-01T10:00:00.000Z"}})
    beat_task.sync_upstream_status()
    assert _sessions(db_session, user) == 0
    # Still allowed: once the upstream unsuspends them, their next sign-in works.
    assert allowlist.is_allowed(db_session, "s@example.com")


def test_a_rename_is_written_and_a_blank_one_ignored(db_session, monkeypatch, sync):
    a = _user(db_session, "a@example.com", username="old")
    b = _user(db_session, "b@example.com", username="keep")
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"username": "new"}, "b@example.com": {"username": ""}})
    assert beat_task.sync_upstream_status()["renamed"] == 1
    db_session.refresh(a)
    db_session.refresh(b)
    assert a.username == "new" and b.username == "keep"


def test_superuser_gained(db_session, monkeypatch, sync):
    user = _user(db_session, "a@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": True}})
    assert beat_task.sync_upstream_status()["admin_gained"] == 1
    db_session.refresh(user)
    assert user.is_admin is True
    assert sync == []


def test_superuser_lost_with_a_row_closes_the_admin_streams_only(db_session, monkeypatch, sync):
    user = _user(db_session, "a@example.com", is_admin=True)
    _keeper(db_session)
    create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": False}})
    assert beat_task.sync_upstream_status()["admin_lost"] == 1
    db_session.refresh(user)
    assert user.is_admin is False
    assert sync == [(user.id, events.CONTROL_ADMIN_LOST)]
    assert _sessions(db_session, user) == 1


def test_superuser_lost_without_a_row_is_cut_off_like_the_login(db_session, monkeypatch, sync):
    user = _user(db_session, "a@example.com", is_admin=True, listed=False)
    _keeper(db_session)
    create_session(db_session, user.id)
    job = _pending_job(db_session, user)
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": False}})
    counts = beat_task.sync_upstream_status()
    assert counts["admin_lost"] == 1 and counts["cut_off"] == 1
    db_session.refresh(user)
    db_session.refresh(job)
    assert user.is_admin is False
    assert _sessions(db_session, user) == 0
    # v72's login path: held, and giving them a row (`add`) resumes it.
    assert job.held_at is not None
    assert sync == [(user.id, events.CONTROL_REVOKED)]


def test_an_unknown_flag_never_changes_is_admin(db_session, monkeypatch, sync):
    user = _user(db_session, "a@example.com", is_admin=True)
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": "no"}})
    beat_task.sync_upstream_status()
    db_session.refresh(user)
    assert user.is_admin is True


def test_the_dev_admin_override_is_never_demoted(db_session, monkeypatch, sync):
    monkeypatch.setattr(get_settings(), "admin_email", "dev@example.com")
    user = _user(db_session, "dev@example.com", is_admin=True)
    db_session.commit()
    _upstream(monkeypatch, {"dev@example.com": {"isSuperuser": False}})
    assert beat_task.sync_upstream_status()["admin_lost"] == 0
    db_session.refresh(user)
    assert user.is_admin is True


@pytest.mark.parametrize(
    "response",
    [httpx.ConnectError("refused"), httpx.Response(500), httpx.Response(503, text="down"), httpx.Response(200, json={"accounts": "x"}),
     httpx.Response(200, json={"accounts": [{"email": "a@example.com", "exists": False}]})],
    ids=["outage", "500", "503", "malformed", "an-entry-short"],
)
def test_no_verdict_changes_nothing(db_session, monkeypatch, sync, caplog, response):
    """`an-entry-short`: two addresses asked, one answered. A missing entry isn't "deleted"
    (API-3 answers one entry per address sent), so neither account is touched."""
    a = _user(db_session, "a@example.com", is_admin=True, username="alice")
    b = _user(db_session, "b@example.com", username="bob")
    create_session(db_session, a.id)
    create_session(db_session, b.id)
    api_keys.create_key(db_session, b.id, "ext")
    db_session.commit()
    _answer(monkeypatch, response)
    with caplog.at_level(logging.WARNING, logger="app.tasks.beat"):
        assert beat_task.sync_upstream_status() is None
    db_session.refresh(a)
    db_session.refresh(b)
    assert (a.is_admin, a.username, b.username) == (True, "alice", "bob")
    assert _sessions(db_session, a) == 1 and _sessions(db_session, b) == 1 and _live_keys(db_session, b) == 1
    assert sync == []
    assert [r.message for r in caplog.records if "no verdict" in r.message]


def test_the_failure_is_logged_once_then_throttled(db_session, monkeypatch, sync, caplog, fake_redis):  # noqa: F811
    _user(db_session, "a@example.com")
    db_session.commit()
    _answer(monkeypatch, httpx.Response(500))
    clock = [1_000_000.0]
    monkeypatch.setattr(beat_task.time, "time", lambda: clock[0])
    with caplog.at_level(logging.WARNING, logger="app.tasks.beat"):
        beat_task.sync_upstream_status()
        clock[0] += 300
        beat_task.sync_upstream_status()
        # The log key's TTL (10 min) running out, which the fake doesn't model: drop it.
        clock[0] += 600
        fake_redis.delete(beat_task.SYNC_LOGGED_KEY)
        beat_task.sync_upstream_status()
    lines = [r.message for r in caplog.records if "sync_upstream_status" in r.message]
    assert len(lines) == 2
    assert "no verdict (answered 500)" in lines[0] and "still no verdict after 900s" in lines[1]


def test_a_failing_streak_over_an_hour_raises_one_alert(
    db_session, monkeypatch, sync, configured, sessions, fake_redis  # noqa: F811
):
    _user(db_session, "a@example.com")
    db_session.commit()
    clock = [1_000_000.0]
    monkeypatch.setattr(beat_task.time, "time", lambda: clock[0])
    _answer(monkeypatch, httpx.Response(503))
    for _ in range(12):  # an hour of 5-minute ticks: not yet over it
        beat_task.sync_upstream_status()
        clock[0] += 300
    assert db_session.scalars(select(AlertOutbox)).all() == []
    for _ in range(6):  # past the hour, and on
        beat_task.sync_upstream_status()
        clock[0] += 300
    (alert,) = db_session.scalars(select(AlertOutbox)).all()
    assert alert.category == "upstream_sync" and "answered 503" in alert.body

    # A success ends the streak; a new one that lasts an hour alerts again, once.
    _upstream(monkeypatch, {"a@example.com": {}})
    beat_task.sync_upstream_status()
    assert fake_redis.get(beat_task.SYNC_FAILING_SINCE_KEY) is None
    _answer(monkeypatch, httpx.ConnectError("refused"))
    for _ in range(14):
        beat_task.sync_upstream_status()
        clock[0] += 300
    assert len(db_session.scalars(select(AlertOutbox)).all()) == 2


def test_off_means_no_request(db_session, monkeypatch, sync):
    _user(db_session, "a@example.com")
    db_session.commit()
    monkeypatch.setattr(get_settings(), "upstream_status_sync_seconds", 0)
    seen = _upstream(monkeypatch, {})
    assert beat_task.sync_upstream_status() is None
    assert seen == []


@pytest.mark.parametrize(
    ("env", "value", "expected"),
    [(None, None, 300), ("dev", None, 0), ("dev", "60", 60), (None, "0", 0), (None, "900", 900)],
)
def test_the_interval_default(monkeypatch, env, value, expected):
    for name in ("SPOTDL_ENV", "UPSTREAM_STATUS_SYNC_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    if env:
        monkeypatch.setenv("SPOTDL_ENV", env)
    if value is not None:
        monkeypatch.setenv("UPSTREAM_STATUS_SYNC_SECONDS", value)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/spotdlwebtest")
    assert Settings(_env_file=None).upstream_status_sync_seconds == expected


def test_a_bad_base_url_is_no_verdict(monkeypatch):
    """Not an httpx.HTTPError (review round 1): still no verdict, never an escaped exception."""
    import asyncio

    _answer(monkeypatch, httpx.InvalidURL("bad"))
    with pytest.raises(upstream_auth.StatusUnavailable):
        asyncio.run(_status(["a@example.com"]))


def test_an_off_list_superuser_is_never_made_admin(db_session, monkeypatch, sync):
    """The login never reads an off-list identity's `isSuperuser`; the sync mustn't either, or an
    address the admin removed would sign in again as an unremovable admin (review round 1)."""
    removed = _user(db_session, "removed@example.com", listed=False)
    listed = _user(db_session, "listed@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"removed@example.com": {"isSuperuser": True}, "listed@example.com": {"isSuperuser": True}})
    assert beat_task.sync_upstream_status()["admin_gained"] == 1
    db_session.refresh(removed)
    db_session.refresh(listed)
    assert removed.is_admin is False and listed.is_admin is True
    assert not allowlist.is_allowed(db_session, "removed@example.com")


def test_a_deleted_admin_is_demoted(db_session, monkeypatch, sync):
    """A deleted account is no superuser (owner's decision): kept, it would stay always allowed
    and unremovable (review round 1). With a row: demoted and cut off as a deletion (no hold)."""
    user = _user(db_session, "a@example.com", is_admin=True)
    _keeper(db_session)
    other = _user(db_session, "b@example.com")
    create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"b@example.com": {}})
    counts = beat_task.sync_upstream_status()
    assert (counts["cut_off"], counts["admin_lost"]) == (1, 1)
    db_session.refresh(user)
    assert user.is_admin is False and _sessions(db_session, user) == 0
    # One cut-off, one publish: the deletion's, which `admin_lost` would only duplicate.
    assert sync == [(user.id, events.CONTROL_REVOKED)]
    assert other.is_admin is False


def test_a_deleted_admin_without_a_row_is_cut_off_once_with_the_hold(db_session, monkeypatch, sync):
    user = _user(db_session, "a@example.com", is_admin=True, listed=False)
    _keeper(db_session)
    _user(db_session, "b@example.com")
    _user(db_session, "c@example.com")
    create_session(db_session, user.id)
    job = _pending_job(db_session, user)
    _upstream(monkeypatch, {"b@example.com": {}, "c@example.com": {}})
    assert beat_task.sync_upstream_status()["cut_off"] == 1
    db_session.refresh(job)
    assert job.held_at is not None
    assert sync == [(user.id, events.CONTROL_REVOKED)]


def test_the_mass_cut_off_guard(db_session, monkeypatch, sync, configured, sessions, caplog):  # noqa: F811
    """Owner's guard: more than half the users (and more than one) suspended or gone in one answer
    cuts off nobody, demotes nobody on a deletion, and alerts."""
    admin = _user(db_session, "boss@example.com", is_admin=True)
    a = _user(db_session, "a@example.com", username="old")
    b = _user(db_session, "b@example.com")
    for user in (admin, a, b):
        create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"username": "new", "suspendedAt": "2026-12-01T10:00:00.000Z"}})
    with caplog.at_level(logging.WARNING, logger="app.tasks.beat"):
        counts = beat_task.sync_upstream_status()
    assert counts == {"cut_off": 0, "renamed": 1, "admin_gained": 0, "admin_lost": 0}
    for user in (admin, a, b):
        db_session.refresh(user)
        assert _sessions(db_session, user) == 1
    assert admin.is_admin is True and a.username == "new"
    assert sync == []
    assert any("mass cut-off guard" in r.message for r in caplog.records)
    (alert,) = db_session.scalars(select(AlertOutbox)).all()
    assert alert.category == "upstream_sync" and "2 of 3" in alert.body  # the kept admin isn't counted


def test_one_of_two_is_not_a_mass_cut_off(db_session, monkeypatch, sync):
    a = _user(db_session, "a@example.com")
    b = _user(db_session, "b@example.com")
    create_session(db_session, a.id)
    create_session(db_session, b.id)
    db_session.commit()
    _upstream(monkeypatch, {"b@example.com": {}})
    assert beat_task.sync_upstream_status()["cut_off"] == 1


def test_a_failure_long_after_the_last_starts_a_new_streak(db_session, monkeypatch, sync, configured, sessions, fake_redis):  # noqa: F811
    """A streak's keys outlive a pause (the sync off, no users): a failure that long after the last
    one is a new streak, never an hour-old one (review round 1)."""
    _user(db_session, "a@example.com")
    db_session.commit()
    clock = [1_000_000.0]
    monkeypatch.setattr(beat_task.time, "time", lambda: clock[0])
    _answer(monkeypatch, httpx.Response(503))
    beat_task.sync_upstream_status()
    clock[0] += 5 * 86400
    beat_task.sync_upstream_status()
    assert db_session.scalars(select(AlertOutbox)).all() == []
    assert fake_redis.get(beat_task.SYNC_FAILING_SINCE_KEY) == str(clock[0])


def test_a_rename_never_reverts_a_newer_name(db_session, monkeypatch, sync):
    """The write is conditional on the name this run read, like the admin flag (review round 1)."""
    user = _user(db_session, "a@example.com", username="read")
    db_session.commit()

    def handler(request):
        # A login stores a newer name while the sync waits on the upstream.
        db_session.execute(User.__table__.update().where(User.id == user.id).values(username="newer"))
        db_session.commit()
        return httpx.Response(200, json={"accounts": [{"email": "a@example.com", "exists": True, "username": "upstream",
                                                       "isSuperuser": False, "suspendedAt": None}]})

    _install(monkeypatch, handler)
    assert beat_task.sync_upstream_status()["renamed"] == 0
    db_session.refresh(user)
    assert user.username == "newer"


def test_one_users_error_never_stops_the_others_and_feeds_the_streak(db_session, monkeypatch, sync, caplog, fake_redis):  # noqa: F811
    """Review round 2: an error on one user (logged by type, never the address) leaves the next
    users' verdicts applied, and the run counts as a failure, so it alerts if it lasts."""
    _user(db_session, "a@example.com")
    b = _user(db_session, "b@example.com")
    create_session(db_session, b.id)
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": True}, "b@example.com": {"suspendedAt": "2026-12-01T10:00:00.000Z"}})

    def boom(*a, **k):
        raise RuntimeError("SELECT ... a@example.com")

    monkeypatch.setattr(beat_task, "_is_listed", boom)
    with caplog.at_level(logging.WARNING, logger="app.tasks.beat"):
        assert beat_task.sync_upstream_status()["cut_off"] == 1
    assert _sessions(db_session, b) == 0
    assert any("(RuntimeError)" in r.message for r in caplog.records)
    assert not any("a@example.com" in r.getMessage() for r in caplog.records)
    assert fake_redis.get(beat_task.SYNC_FAILING_SINCE_KEY) is not None


def test_the_guard_counts_the_users_it_could_hurt(db_session, monkeypatch, sync):
    """Review round 2: an admin with no session (allowed only as the admin) and one keyed user, both
    answered "no account", beside idle rows that dilute nothing. Round 2 guarded it; since round 5
    the sole admin is the one kept (never counted, never demoted), so only the keyed user is
    affected, under the owner's "more than one": their key goes, the admin keeps admin."""
    admin = _user(db_session, "boss@example.com", is_admin=True, listed=False)
    keyed = _user(db_session, "a@example.com")
    api_keys.create_key(db_session, keyed.id, "ext")
    for n in range(5):
        _user(db_session, f"idle{n}@example.com")
    db_session.commit()
    _upstream(monkeypatch, {f"idle{n}@example.com": {} for n in range(5)})
    counts = beat_task.sync_upstream_status()
    assert (counts["cut_off"], counts["admin_lost"]) == (1, 0)
    db_session.refresh(admin)
    assert admin.is_admin is True and _live_keys(db_session, keyed) == 0


@pytest.mark.parametrize("value", ["1", "59"])
def test_the_interval_floor(monkeypatch, value):
    monkeypatch.setenv("UPSTREAM_STATUS_SYNC_SECONDS", value)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/spotdlwebtest")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_an_account_unavailable_message_ends_the_stream_with_its_reason(monkeypatch):
    from test_allowlist import _run_stream

    from app.routers import stream as stream_router
    from app.services.events import channel_for, control_channel_for

    user = User(id=uuid.uuid4(), email="a@example.com", is_admin=False)
    messages = [(control_channel_for(user.id), '{"type": "account_unavailable"}'), (channel_for(user.id), '{"n": 1}')]
    _, sent = _run_stream(monkeypatch, user, "mine", messages)
    assert sent == [stream_router.ACCOUNT_UNAVAILABLE]
    assert json.loads(sent[0].removeprefix("data: ")) == {"type": "session.revoked", "reason": "account_suspended"}


def test_an_expired_session_is_no_access_to_the_guard(db_session, monkeypatch, sync):
    """Live review round 2: nothing purges idle sessions, so a row past SESSION_IDLE_TIMEOUT
    counted as access and diluted the guard (3 of 6 cut off where 3 of 5 should have held)."""
    from datetime import datetime, timedelta, timezone

    from app.services.sessions import SESSION_IDLE_TIMEOUT

    gone = [_user(db_session, f"g{n}@example.com") for n in range(3)]
    for user in gone:
        create_session(db_session, user.id)
    real = [_user(db_session, f"r{n}@example.com") for n in range(3)]
    create_session(db_session, real[0].id)
    create_session(db_session, real[1].id)
    stale = create_session(db_session, real[2].id)
    stale.last_seen_at = datetime.now(timezone.utc) - SESSION_IDLE_TIMEOUT - timedelta(days=1)
    db_session.commit()
    _upstream(monkeypatch, {f"r{n}@example.com": {} for n in range(3)})
    assert beat_task.sync_upstream_status()["cut_off"] == 0
    assert all(_sessions(db_session, user) == 1 for user in gone)



def test_a_guarded_run_changes_no_admin_flag(db_session, monkeypatch, sync):
    """Review round 3: an old backup's answer (most users gone, the current admin not yet superuser)
    trips the guard, and must not demote, or cut off, a no-row admin who then couldn't sign in."""
    admin = _user(db_session, "boss@example.com", is_admin=True, listed=False)
    create_session(db_session, admin.id)
    others = [_user(db_session, f"g{n}@example.com") for n in range(2)]
    for user in others:
        create_session(db_session, user.id)
    old_superuser = _user(db_session, "old@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"boss@example.com": {"isSuperuser": False}, "old@example.com": {"isSuperuser": True}})
    counts = beat_task.sync_upstream_status()
    assert (counts["cut_off"], counts["admin_lost"], counts["admin_gained"]) == (0, 0, 0)
    db_session.refresh(admin)
    db_session.refresh(old_superuser)
    assert admin.is_admin is True and old_superuser.is_admin is False
    assert _sessions(db_session, admin) == 1 and sync == []


def test_a_failed_cut_off_rolls_the_demotion_back_for_the_next_run(db_session, monkeypatch, sync):
    """Review round 3: demotion and cut-off are one transaction, so a failure between them leaves
    an admin the next run demotes and cuts off, never a demoted one whose sessions and keys stay."""
    admin = _user(db_session, "boss@example.com", is_admin=True, listed=False)
    _keeper(db_session)
    _user(db_session, "a@example.com")
    _user(db_session, "b@example.com")
    create_session(db_session, admin.id)
    db_session.commit()
    _upstream(monkeypatch, {"boss@example.com": {"isSuperuser": False}, "a@example.com": {}, "b@example.com": {}})
    real_cut_off = allowlist.cut_off

    def fails(*a, **k):
        raise RuntimeError("lock timeout")

    monkeypatch.setattr(allowlist, "cut_off", fails)
    beat_task.sync_upstream_status()
    db_session.refresh(admin)
    assert admin.is_admin is True and _sessions(db_session, admin) == 1

    monkeypatch.setattr(allowlist, "cut_off", real_cut_off)
    counts = beat_task.sync_upstream_status()
    assert (counts["admin_lost"], counts["cut_off"]) == (1, 1)
    db_session.refresh(admin)
    assert admin.is_admin is False and _sessions(db_session, admin) == 0


def test_the_guard_never_counts_an_admin_it_cannot_touch(db_session, monkeypatch, sync):
    """Review round 3: a suspended admin with nothing to end and no demotion coming is no one the
    answer could hurt, so one real deletion beside them isn't a mass cut-off."""
    admin = _user(db_session, "boss@example.com", is_admin=True)
    deleted = _user(db_session, "a@example.com")
    kept = _user(db_session, "b@example.com")
    create_session(db_session, deleted.id)
    create_session(db_session, kept.id)
    db_session.commit()
    _upstream(monkeypatch, {"boss@example.com": {"isSuperuser": True, "suspendedAt": "2026-12-01T10:00:00.000Z"},
                            "b@example.com": {}})
    assert beat_task.sync_upstream_status()["cut_off"] == 1
    assert _sessions(db_session, deleted) == 0 and _sessions(db_session, kept) == 1
    db_session.refresh(admin)
    assert admin.is_admin is True


def test_the_upstream_mark_is_set_while_gone_and_cleared_when_back(db_session, monkeypatch, sync):
    """v74 (owner, review round 4): the mark that pauses a user's watches follows the answer, an
    idle user's included (nothing to end, watches still to pause), and a sign-in clears it."""
    from app.services.users import get_or_create_user

    idle = _user(db_session, "idle@example.com")
    _user(db_session, "a@example.com")
    _user(db_session, "b@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {}, "b@example.com": {}})
    beat_task.sync_upstream_status()
    db_session.refresh(idle)
    assert idle.upstream_unavailable_at is not None

    _upstream(monkeypatch, {"idle@example.com": {}, "a@example.com": {}, "b@example.com": {}})
    beat_task.sync_upstream_status()
    db_session.refresh(idle)
    assert idle.upstream_unavailable_at is None

    _upstream(monkeypatch, {"a@example.com": {}, "b@example.com": {}})
    beat_task.sync_upstream_status()
    get_or_create_user(db_session, "idle@example.com")
    db_session.commit()
    db_session.refresh(idle)
    assert idle.upstream_unavailable_at is None


def test_a_guarded_answer_pauses_no_watch(db_session, monkeypatch, sync):
    users = [_user(db_session, f"g{n}@example.com") for n in range(3)]
    for user in users:
        create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {})
    assert beat_task.sync_upstream_status()["cut_off"] == 0
    for user in users:
        db_session.refresh(user)
        assert user.upstream_unavailable_at is None


def test_the_last_admin_is_never_demoted_by_the_sync(db_session, monkeypatch, sync, caplog):
    """Owner (review round 4): the sole admin, answered no superuser or deleted, keeps admin (their
    own next sign-in applies the answer); with two admins, one demotion still happens, not both."""
    boss = _user(db_session, "boss@example.com", is_admin=True, listed=False)
    _user(db_session, "a@example.com")
    _user(db_session, "b@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"boss@example.com": {"isSuperuser": False}, "a@example.com": {}, "b@example.com": {}})
    with caplog.at_level(logging.WARNING, logger="app.tasks.beat"):
        assert beat_task.sync_upstream_status()["admin_lost"] == 0
    db_session.refresh(boss)
    assert boss.is_admin is True
    assert any("last admin" in r.message for r in caplog.records)

    second = _user(db_session, "second@example.com", is_admin=True)
    # Two of four with access or admin facing a demotion: under the mass guard's half.
    for email in ("a@example.com", "b@example.com"):
        create_session(db_session, db_session.query(User).filter(User.email == email).one().id)
    db_session.commit()
    _upstream(monkeypatch, {"boss@example.com": {"isSuperuser": False}, "second@example.com": {"isSuperuser": False},
                            "a@example.com": {}, "b@example.com": {}})
    assert beat_task.sync_upstream_status()["admin_lost"] == 1
    db_session.refresh(boss)
    db_session.refresh(second)
    assert [boss.is_admin, second.is_admin].count(True) == 1


def test_a_suspended_account_is_never_made_admin(db_session, monkeypatch, sync):
    user = _user(db_session, "a@example.com")
    _user(db_session, "b@example.com")
    _user(db_session, "c@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": True, "suspendedAt": "2026-12-01T10:00:00.000Z"},
                            "b@example.com": {}, "c@example.com": {}})
    assert beat_task.sync_upstream_status()["admin_gained"] == 0
    db_session.refresh(user)
    assert user.is_admin is False


def test_an_unrecorded_streak_alert_is_tried_again(db_session, monkeypatch, sync, fake_redis):  # noqa: F811
    """Review round 4: the alerted flag never outlives an alert that wasn't recorded."""
    from app.services import alerts

    _user(db_session, "a@example.com")
    db_session.commit()
    clock = [1_000_000.0]
    monkeypatch.setattr(beat_task.time, "time", lambda: clock[0])
    tries = []
    monkeypatch.setattr(alerts, "enqueue", lambda *a: tries.append(a) or len(tries) > 1)
    _answer(monkeypatch, httpx.Response(503))
    for _ in range(15):
        beat_task.sync_upstream_status()
        clock[0] += 300
    assert len(tries) == 2


@pytest.mark.parametrize("live_first", [True, False])
def test_the_admin_kept_never_depends_on_row_order(db_session, monkeypatch, sync, live_first):
    """Live review round 3: with one admin deleted and the other answered no superuser, the one kept
    is the one still there upstream, whatever order the rows come in."""
    deleted = _user(db_session, "y1@example.com", is_admin=True)
    live = _user(db_session, "y2@example.com", is_admin=True, listed=False)
    plain = [_user(db_session, f"p{n}@example.com") for n in range(3)]
    for user in (deleted, live, *plain):
        create_session(db_session, user.id)
    db_session.commit()
    statuses = {
        "y1@example.com": upstream_auth.Missing(),
        "y2@example.com": upstream_auth.AccountStatus(username=None, is_superuser=False, suspended=False),
        **{u.email: upstream_auth.AccountStatus(username=None, is_superuser=False, suspended=False) for u in plain},
    }
    rows = [(u.id, u.email, u.username, u.is_admin) for u in (live, deleted, *plain)]
    if not live_first:
        rows = [rows[1], rows[0], *rows[2:]]
    counts, errors = beat_task._apply_statuses(db_session, rows, statuses)
    assert errors == 0 and counts["admin_lost"] == 1
    db_session.refresh(deleted)
    db_session.refresh(live)
    assert (live.is_admin, deleted.is_admin) == (True, False)
    assert _sessions(db_session, live) == 1 and _sessions(db_session, deleted) == 0


def test_the_dev_override_is_an_admin_that_stays(db_session, monkeypatch, sync, caplog):
    """The dev ADMIN_EMAIL override is never demoted, so another admin the upstream calls no
    superuser is demoted, and no "last admin" line is logged for the override."""
    monkeypatch.setattr(get_settings(), "admin_email", "dev@example.com")
    _user(db_session, "dev@example.com", is_admin=True)
    other = _user(db_session, "a@example.com", is_admin=True)
    _user(db_session, "b@example.com")
    _user(db_session, "c@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"dev@example.com": {}, "a@example.com": {"isSuperuser": False},
                            "b@example.com": {}, "c@example.com": {}})
    with caplog.at_level(logging.WARNING, logger="app.tasks.beat"):
        assert beat_task.sync_upstream_status()["admin_lost"] == 1
    db_session.refresh(other)
    assert other.is_admin is False
    assert not any("last admin" in r.message for r in caplog.records)


def test_the_kept_admin_never_counts_toward_the_guard(db_session, monkeypatch, sync):
    """Review round 5: the sole admin, answered no superuser, is kept, so a real suspension beside
    them is one of three, not two, and goes ahead."""
    boss = _user(db_session, "boss@example.com", is_admin=True)
    u1 = _user(db_session, "u1@example.com")
    u2 = _user(db_session, "u2@example.com")
    for user in (boss, u1, u2):
        create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"boss@example.com": {"isSuperuser": False},
                            "u1@example.com": {"suspendedAt": "2026-12-01T10:00:00.000Z"}, "u2@example.com": {}})
    assert beat_task.sync_upstream_status()["cut_off"] == 1
    db_session.refresh(boss)
    assert boss.is_admin is True and _sessions(db_session, u1) == 0 and _sessions(db_session, u2) == 1


def test_a_superuser_moved_upstream_moves_admin(db_session, monkeypatch, sync):
    """Review round 5: the upstream's superuser moved from A to B: B is granted, so A is not the
    last admin and is demoted."""
    a = _user(db_session, "a@example.com", is_admin=True)
    b = _user(db_session, "b@example.com")
    _user(db_session, "c@example.com")
    _user(db_session, "d@example.com")
    db_session.commit()
    _upstream(monkeypatch, {"a@example.com": {"isSuperuser": False}, "b@example.com": {"isSuperuser": True},
                            "c@example.com": {}, "d@example.com": {}})
    counts = beat_task.sync_upstream_status()
    assert (counts["admin_gained"], counts["admin_lost"]) == (1, 1)
    db_session.refresh(a)
    db_session.refresh(b)
    assert (a.is_admin, b.is_admin) == (False, True)


def test_a_suspended_superuser_is_not_an_admin_who_stays(db_session, monkeypatch, sync):
    """Review round 5: a suspended admin can't sign in, so the other admin, answered no superuser,
    is the one kept rather than demoted and cut off."""
    suspended = _user(db_session, "s@example.com", is_admin=True)
    other = _user(db_session, "o@example.com", is_admin=True, listed=False)
    plain = [_user(db_session, f"p{n}@example.com") for n in range(3)]
    for user in (other, *plain):
        create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"s@example.com": {"isSuperuser": True, "suspendedAt": "2026-12-01T10:00:00.000Z"},
                            "o@example.com": {"isSuperuser": False}, **{u.email: {} for u in plain}})
    assert beat_task.sync_upstream_status()["admin_lost"] == 0
    db_session.refresh(other)
    assert other.is_admin is True and _sessions(db_session, other) == 1


def test_a_guarded_answer_resumes_no_watch(db_session, monkeypatch, sync):
    from datetime import datetime, timezone

    users = [_user(db_session, f"g{n}@example.com") for n in range(3)]
    for user in users:
        create_session(db_session, user.id)
    marked = _user(db_session, "m@example.com")
    marked.upstream_unavailable_at = datetime.now(timezone.utc)
    db_session.commit()
    _upstream(monkeypatch, {"m@example.com": {}})
    assert beat_task.sync_upstream_status()["cut_off"] == 0
    db_session.refresh(marked)
    assert marked.upstream_unavailable_at is not None


def test_the_kept_last_admin_keeps_their_access(db_session, monkeypatch, sync):
    """Owner: the sole admin answered "no account" (their vb2007.hu address changed, say) keeps
    admin and their session and key, so they can still list the new address; others are handled."""
    boss = _user(db_session, "boss@example.com", is_admin=True)
    create_session(db_session, boss.id)
    api_keys.create_key(db_session, boss.id, "ext")
    gone = _user(db_session, "gone@example.com")
    create_session(db_session, gone.id)
    stays = [_user(db_session, f"s{n}@example.com") for n in range(2)]
    for user in stays:
        create_session(db_session, user.id)
    db_session.commit()
    _upstream(monkeypatch, {"s0@example.com": {}, "s1@example.com": {}})
    counts = beat_task.sync_upstream_status()
    assert (counts["cut_off"], counts["admin_lost"]) == (1, 0)
    db_session.refresh(boss)
    assert boss.is_admin is True and _sessions(db_session, boss) == 1 and _live_keys(db_session, boss) == 1
    assert _sessions(db_session, gone) == 0
