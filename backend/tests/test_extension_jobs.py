"""v53: job create for the extension -- the Spotify allowlist for key and extension-origin
requests, canonical links, server-side cascades, the duplicate hint, and the rate limits."""

import json
import uuid

import pytest

from app.config import get_settings
from app.models import DownloadedTrack, Job, JobState, Track, TrackState
from app.routers import auth as auth_router
from app.routers import jobs as jobs_router
from app.services import spotify_urls
from app.services.redaction import redact_text
from extension_support import bearer, fake_redis, upstream_keys  # noqa: F401 (fixtures)

pytestmark = pytest.mark.usefixtures("fake_redis")

TRACK_ID = "3n3Ppam7vgaVa1iaRUc9Lp"
ALBUM_ID = "4OHNH3sDzIxnmUADXzv2kT"
ARTIST_ID = "0C0XlULifJtAgn6ZNCW2eu"
EXTENSION = {"X-Spotdl-Client": "extension/0.1.0"}


@pytest.fixture(autouse=True)
def _no_expansion(monkeypatch):
    enqueued = []
    monkeypatch.setattr(jobs_router.expand_job, "delay", lambda job_id: enqueued.append(job_id))
    return enqueued


@pytest.fixture()
def user_key(authenticated_client, client, upstream_keys) -> str:
    """v75: a vb2007.hu key of the signed-in user's, with spotdl's scope; the cookie jar emptied."""
    client.cookies.clear()
    return upstream_keys.mint("allowed@example.com")


# --- allowlist ----------------------------------------------------------------------------

REFUSED = [
    "never gonna give you up",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
    f"spotify:track:{TRACK_ID}",
    f"spotify:album:{ALBUM_ID}",
    f"https://open.spotify.com/episode/{TRACK_ID}",
]


@pytest.mark.parametrize("url", REFUSED)
def test_a_key_may_submit_only_spotify_links(client, user_key, db_session, url):
    response = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert response.status_code == 422
    assert response.json()["code"] == "url_not_spotify"
    assert db_session.query(Job).count() == 0


@pytest.mark.parametrize("url", REFUSED)
def test_the_extension_header_with_a_cookie_is_held_to_the_same_allowlist(authenticated_client, db_session, url):
    response = authenticated_client.post("/api/jobs", json={"url": url}, headers=EXTENSION)
    assert response.status_code == 422
    assert response.json()["code"] == "url_not_spotify"
    assert db_session.query(Job).count() == 0


@pytest.mark.parametrize(
    "url,expected",
    [
        (f"https://open.spotify.com/intl-hu/track/{TRACK_ID}?si=0123abcd", f"https://open.spotify.com/track/{TRACK_ID}"),
        (f"https://open.spotify.com/album/{ALBUM_ID}?si=zz", f"https://open.spotify.com/album/{ALBUM_ID}"),
        (f"https://open.spotify.com/intl-de/artist/{ARTIST_ID}", f"https://open.spotify.com/artist/{ARTIST_ID}"),
        (f"https://open.spotify.com/playlist/{ALBUM_ID}/", f"https://open.spotify.com/playlist/{ALBUM_ID}"),
    ],
)
def test_a_key_submission_is_stored_canonical(client, user_key, db_session, url, expected):
    response = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert response.status_code == 201
    assert response.json()["source_url"] == expected
    assert db_session.get(Job, uuid.UUID(response.json()["id"])).source_url == expected


def test_the_web_ui_cookie_still_submits_search_text(authenticated_client):
    response = authenticated_client.post("/api/jobs", json={"url": "daft punk one more time"})
    assert response.status_code == 201
    assert response.json()["source_type"] == "search"
    assert response.json()["source_url"] == "daft punk one more time"
    assert response.json()["hint"] is None


def test_the_web_ui_cookie_gets_canonical_spotify_links_too(authenticated_client):
    url = f"https://open.spotify.com/intl-hu/album/{ALBUM_ID}?si=x"
    response = authenticated_client.post("/api/jobs", json={"url": url})
    assert response.json()["source_url"] == f"https://open.spotify.com/album/{ALBUM_ID}"


# --- cascades -----------------------------------------------------------------------------


def _metadata(monkeypatch, meta):
    calls = []

    def fake_fetch(ref):
        calls.append(ref)
        return meta

    monkeypatch.setattr(spotify_urls, "_fetch", fake_fetch)
    return calls


def test_track_cascade_album_creates_the_album_job(client, user_key, monkeypatch):
    _metadata(monkeypatch, {"album": {"id": ALBUM_ID}, "artists": [{"id": ARTIST_ID, "name": "A"}]})
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/track/{TRACK_ID}", "cascade": "album"},
        headers=bearer(user_key),
    )
    assert response.status_code == 201
    assert response.json()["source_type"] == "album"
    assert response.json()["source_url"] == f"https://open.spotify.com/album/{ALBUM_ID}"


@pytest.mark.parametrize("kind", ["track", "album"])
def test_cascade_artist_creates_the_artist_job(client, user_key, monkeypatch, kind):
    _metadata(monkeypatch, {"artists": [{"id": ARTIST_ID, "name": "The Killers"}]})
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/{kind}/{ALBUM_ID}", "cascade": "artist"},
        headers=bearer(user_key),
    )
    assert response.status_code == 201
    assert response.json()["source_type"] == "artist"
    assert response.json()["source_url"] == f"https://open.spotify.com/artist/{ARTIST_ID}"


def test_an_ambiguous_artist_is_409_with_candidates_and_creates_nothing(client, user_key, monkeypatch, db_session):
    other = "0TnOYISbd1XYRBk9myaseg"
    _metadata(monkeypatch, {"artists": [{"id": ARTIST_ID, "name": "One"}, {"id": other, "name": "Two"}]})
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/track/{TRACK_ID}", "cascade": "artist"},
        headers=bearer(user_key),
    )
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "cascade_ambiguous"
    assert body["params"]["candidates"] == [
        {"name": "One", "url": f"https://open.spotify.com/artist/{ARTIST_ID}"},
        {"name": "Two", "url": f"https://open.spotify.com/artist/{other}"},
    ]
    assert db_session.query(Job).count() == 0


@pytest.mark.parametrize(
    "url,cascade,status,code",
    [
        (f"https://open.spotify.com/album/{ALBUM_ID}", "album", 422, "cascade_invalid"),
        (f"https://open.spotify.com/playlist/{ALBUM_ID}", "artist", 422, "cascade_invalid"),
        (f"https://open.spotify.com/artist/{ARTIST_ID}", "artist", 422, "cascade_invalid"),
        ("search words", "album", 422, "url_not_spotify"),
    ],
)
def test_a_cascade_that_doesnt_apply_is_refused(authenticated_client, monkeypatch, url, cascade, status, code):
    calls = _metadata(monkeypatch, {})
    # The cookie web UI too: a cascade needs a Spotify link whatever the caller.
    response = authenticated_client.post("/api/jobs", json={"url": url, "cascade": cascade})
    assert response.status_code == status
    assert response.json()["code"] == code
    assert calls == []


def test_a_cascade_spotify_cant_answer_is_503(client, user_key, monkeypatch):
    def broken(ref):
        raise RuntimeError("down")

    monkeypatch.setattr(spotify_urls, "_fetch", broken)
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/track/{TRACK_ID}", "cascade": "album"},
        headers=bearer(user_key),
    )
    assert response.status_code == 503
    assert response.json()["code"] == "cascade_unavailable"


@pytest.mark.parametrize("cascade", ["playlist", "", "ALBUM", 5, ["album"], {"a": 1}, True, "\ud800", ["\ud800"]])
def test_an_unknown_cascade_value_is_cascade_invalid(client, user_key, cascade):
    """Live review: a stable code, not FastAPI's raw validation list, and never a 500 (a lone
    surrogate echoed back in `params` failed the response's encoding)."""
    response = client.post(
        "/api/jobs",
        content=json.dumps({"url": f"https://open.spotify.com/track/{TRACK_ID}", "cascade": cascade}),
        headers={**bearer(user_key), "Content-Type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json()["code"] == "cascade_invalid"
    assert response.json()["params"]["reason"] == "unknown"


@pytest.mark.parametrize("url", ["a\u0000b", "zz \ud800 search"])
def test_an_unstorable_link_is_refused_not_a_500(authenticated_client, db_session, url):
    response = authenticated_client.post(
        "/api/jobs", content=json.dumps({"url": url}), headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["code"] == "request_invalid"
    assert db_session.query(Job).count() == 0


def test_cascade_invalid_reads_right(client, user_key):
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/album/{ALBUM_ID}", "cascade": "album"},
        headers=bearer(user_key),
    )
    assert response.json()["detail"] == "An album link has no album to queue"


# --- hint ---------------------------------------------------------------------------------


def test_a_resubmit_of_an_unfinished_job_returns_it_with_200(client, user_key, db_session, _no_expansion):
    url = f"https://open.spotify.com/album/{ALBUM_ID}"
    first = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert first.status_code == 201
    assert first.json()["hint"] is None

    # Still expanding: already queued.
    again = client.post("/api/jobs", json={"url": f"{url}?si=other"}, headers=bearer(user_key))
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["hint"] == "already_queued"
    assert db_session.query(Job).count() == 1
    assert _no_expansion == [first.json()["id"]]

    # Expanded with a track still waiting: still queued.
    job = db_session.get(Job, uuid.UUID(first.json()["id"]))
    job.state = JobState.EXPANDED
    track = Track(job_id=job.id, spotify_track_id=TRACK_ID, song_json={"name": "S"}, state=TrackState.WAITING)
    db_session.add(track)
    db_session.commit()
    assert client.post("/api/jobs", json={"url": url}, headers=bearer(user_key)).status_code == 200

    # Settled: a new job.
    track.state = TrackState.COMPLETED
    db_session.commit()
    settled = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert settled.status_code == 201
    assert settled.json()["id"] != first.json()["id"]


@pytest.mark.parametrize("state", [JobState.FAILED, JobState.CANCELLED])
def test_a_failed_or_cancelled_job_is_not_already_queued(authenticated_client, db_session, owner, state):
    url = f"https://open.spotify.com/album/{ALBUM_ID}"
    db_session.add(Job(source_url=url, source_type="album", state=state, user_id=owner.id))
    db_session.commit()
    assert authenticated_client.post("/api/jobs", json={"url": url}).status_code == 201


def test_an_archived_unfinished_job_is_not_already_queued(authenticated_client, db_session, owner):
    from datetime import datetime, timezone

    url = f"https://open.spotify.com/album/{ALBUM_ID}"
    db_session.add(
        Job(source_url=url, source_type="album", state=JobState.EXPANDING, user_id=owner.id, archived_at=datetime.now(timezone.utc))
    )
    db_session.commit()
    assert authenticated_client.post("/api/jobs", json={"url": url}).status_code == 201


def test_another_users_unfinished_job_is_not_already_queued(client, session_cookie, db_session, make_user):
    url = f"https://open.spotify.com/album/{ALBUM_ID}"
    other = make_user("other@example.com")
    db_session.add(Job(source_url=url, source_type="album", state=JobState.EXPANDING, user_id=other.id))
    db_session.commit()
    client.cookies.update(session_cookie("allowed@example.com"))
    response = client.post("/api/jobs", json={"url": url})
    assert response.status_code == 201
    assert response.json()["hint"] is None


def test_a_track_already_in_the_ledger_is_in_library_and_still_created(client, user_key, db_session):
    db_session.add(DownloadedTrack(spotify_track_id=TRACK_ID, file_path="/downloads/a.mp3", format="mp3"))
    db_session.commit()
    response = client.post(
        "/api/jobs", json={"url": f"https://open.spotify.com/track/{TRACK_ID}"}, headers=bearer(user_key)
    )
    assert response.status_code == 201
    assert response.json()["hint"] == "in_library"
    # An album isn't checked track by track.
    album = client.post(
        "/api/jobs", json={"url": f"https://open.spotify.com/album/{ALBUM_ID}"}, headers=bearer(user_key)
    )
    assert album.json()["hint"] is None


# --- rate limits --------------------------------------------------------------------------


@pytest.fixture()
def low_limits(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "job_create_rate_limit", 3)
    monkeypatch.setattr(settings, "job_create_rate_limit_window_seconds", 60)
    monkeypatch.setattr(settings, "login_rate_limit_failures", 2)
    monkeypatch.setattr(settings, "login_rate_limit_window_seconds", 900)
    return settings


def test_the_m_plus_first_create_is_429_with_retry_after(authenticated_client, low_limits, fake_redis):
    for i in range(3):
        assert authenticated_client.post("/api/jobs", json={"url": f"search {i}"}).status_code == 201
    response = authenticated_client.post("/api/jobs", json={"url": "search 4"})
    assert response.status_code == 429
    assert response.json()["code"] == "rate_limited"
    assert 1 <= int(response.headers["Retry-After"]) <= 60
    assert response.json()["params"]["retry_after"] == int(response.headers["Retry-After"])

    # The window ends: allowed again.
    fake_redis.values.clear()
    fake_redis.expires.clear()
    assert authenticated_client.post("/api/jobs", json={"url": "search 5"}).status_code == 201


def test_create_limit_is_per_user(client, session_cookie, low_limits, db_session):
    from app.models import AllowedEmail

    # v69: a job create re-checks the allowlist (a minted session alone isn't enough).
    for email in ("a@example.com", "b@example.com"):
        db_session.merge(AllowedEmail(email=email))
    db_session.flush()
    a = session_cookie("a@example.com")
    b = session_cookie("b@example.com")
    for i in range(3):
        client.cookies.clear()
        client.cookies.update(a)
        assert client.post("/api/jobs", json={"url": f"a {i}"}).status_code == 201
    assert client.post("/api/jobs", json={"url": "a 4"}).status_code == 429
    client.cookies.clear()
    client.cookies.update(b)
    assert client.post("/api/jobs", json={"url": "b 1"}).status_code == 201


def test_a_keys_creates_count_against_its_user_too(client, authenticated_client, low_limits, upstream_keys):
    cookie = dict(authenticated_client.cookies)
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    for i in range(3):
        url = f"https://open.spotify.com/album/{ALBUM_ID[:-1]}{i}"
        assert client.post("/api/jobs", json={"url": url}, headers=bearer(raw)).status_code == 201
    client.cookies.update(cookie)
    assert client.post("/api/jobs", json={"url": "search"}).status_code == 429


def _signs_in_as_allowed(monkeypatch, store) -> list[int]:
    """v73: the token exchange answers the allowed identity; returns, per exchange, the address
    bucket's count when it was asked."""
    from app.services import upstream_auth

    counts: list[int] = []

    async def fake(code, pending):
        counts.append(sum(int(v) for k, v in store.values.items() if k.startswith("spotdl:ratelimit:login-address:")))
        return upstream_auth.SignedIn("allowed@example.com", upstream_auth.Identity())

    monkeypatch.setattr(auth_router.upstream_auth, "exchange", fake)
    return counts


def test_one_address_is_limited_across_starts_and_callbacks_and_another_isnt(client, monkeypatch, low_limits, fake_redis):
    """v73: the login limit counts every start per address (ADDRESS_LIMIT_FACTOR times
    LOGIN_RATE_LIMIT_FAILURES), a success too, and every junk callback; over it, a start goes back
    to /login saying so and a junk callback is 429. Another address isn't held back."""
    from app.services import rate_limit

    allowed = low_limits.login_rate_limit_failures * rate_limit.ADDRESS_LIMIT_FACTOR
    starts = [client.get("/api/auth/login/start", follow_redirects=False) for _ in range(allowed + 1)]
    assert [r.headers["location"].split("?")[0].endswith("/oauth/authorize") for r in starts] == [True] * allowed + [False]
    assert starts[allowed].headers["location"].startswith("/login?error=rate_limited&retry_after=")
    # A junk callback from it is over the limit too.
    over = client.post("/api/auth/login/callback", json={"state": "x", "code": "y"})
    assert over.status_code == 429 and over.json()["code"] == "rate_limited"
    assert 1 <= int(over.headers["Retry-After"]) <= 900

    other = client.get("/api/auth/login/start", headers={"X-Real-IP": "198.51.100.7"}, follow_redirects=False)
    assert other.headers["location"].split("?")[0].endswith("/oauth/authorize")

    fake_redis.values.clear()
    fake_redis.expires.clear()
    assert client.get("/api/auth/login/start", follow_redirects=False).headers["location"].split("?")[0].endswith("/oauth/authorize")


def test_a_redis_outage_lets_requests_through(authenticated_client, monkeypatch, low_limits):
    import redis

    from app.services import rate_limit

    class Down:
        def __getattr__(self, name):
            def fail(*args, **kwargs):
                raise redis.ConnectionError("down")

            return fail

    monkeypatch.setattr(rate_limit, "_redis", lambda: Down())
    for i in range(5):
        assert authenticated_client.post("/api/jobs", json={"url": f"s {i}"}).status_code == 201


def test_a_zero_limit_turns_the_limiter_off(authenticated_client, monkeypatch, fake_redis):
    monkeypatch.setattr(get_settings(), "job_create_rate_limit", 0)
    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 0)
    for i in range(40):
        assert authenticated_client.post("/api/jobs", json={"url": f"s {i}"}).status_code == 201
    assert fake_redis.values == {}


# --- redaction ----------------------------------------------------------------------------


def test_redact_text_strips_an_api_keys_secret_and_keeps_its_prefix():
    raw = "sdw_0a1b2c3d_Q2xhdWRlLWtleS1zZWNyZXQtMDEyMzQ1Njc4OWFiY2RlZg_-x"
    text = f"401 for Authorization: Bearer {raw} (retrying)"
    redacted = redact_text(text)
    assert raw not in redacted
    assert "Q2xhdWRl" not in redacted
    assert "Bearer sdw_0a1b2c3d_[redacted] (retrying)" in redacted
    assert redact_text("no key here, just sdw_ and sdw_short") == "no key here, just sdw_ and sdw_short"
    # Together with the credentialed-URL pattern it already had.
    both = redact_text(f"via http://u:p@198.51.100.9:8080 with {raw}")
    assert "u:p@" not in both and raw not in both


def test_redact_text_strips_a_vb2007_key_whole():
    """v75: nothing of a vb2007.hu key survives, a truncated or overlong one included."""
    raw = "vbk_" + "Q2xhdWRlLWtleS1zZWNyZXQtMDEyMzQ1Njc4OWFiY2-x"
    assert redact_text(f"Bearer {raw}, again {raw[:20]}") == "Bearer vbk_[redacted], again vbk_[redacted]"
    assert redact_text(f'{{"token": "{raw}xyz"}}') == '{"token": "vbk_[redacted]"}'


@pytest.mark.parametrize(("raw", "kept"), [("sdw_0a1b2c3d_" + "A" * 43, "sdw_0a1b2c3d_[redacted]"), ("vbk_" + "A" * 43, "vbk_[redacted]")])
def test_the_log_formatter_redacts_a_key_too(raw, kept):
    import logging

    from app.logging_config import JsonFormatter

    record = logging.LogRecord("t", logging.WARNING, __file__, 1, f"saw {raw}", None, None)
    line = JsonFormatter().format(record)
    assert raw not in line
    assert kept in line


def test_a_callback_counts_before_the_upstream_is_asked(client, monkeypatch, low_limits, fake_redis):
    """Review round 1 (M1), v73: counted at the start, before the upstream is ever asked."""
    from login_support import start_login

    counts = _signs_in_as_allowed(monkeypatch, fake_redis)
    for _ in range(2):
        assert client.post("/api/auth/login/callback", json={"state": start_login(client), "code": "c"}).status_code == 200
    # Each sign-in was counted once, at its start, before its exchange.
    assert counts == [1, 2]


def test_an_album_by_various_artists_has_no_artist_to_cascade_to(client, user_key, monkeypatch, db_session):
    """Review round 1 (M3): a compilation's only artist is the pseudo-artist."""
    _metadata(monkeypatch, {"artists": [{"id": spotify_urls.VARIOUS_ARTISTS_ID, "name": "Various Artists"}]})
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/album/{ALBUM_ID}", "cascade": "artist"},
        headers=bearer(user_key),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "cascade_invalid"
    assert response.json()["params"]["reason"] == "various_artists"
    assert db_session.query(Job).count() == 0


def test_various_artists_is_never_a_candidate_beside_real_artists(client, user_key, monkeypatch):
    _metadata(
        monkeypatch,
        {"artists": [{"id": spotify_urls.VARIOUS_ARTISTS_ID, "name": "Various Artists"}, {"id": ARTIST_ID, "name": "A"}]},
    )
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/track/{TRACK_ID}", "cascade": "artist"},
        headers=bearer(user_key),
    )
    assert response.status_code == 201
    assert response.json()["source_url"] == f"https://open.spotify.com/artist/{ARTIST_ID}"


def test_a_key_stops_working_when_its_user_leaves_the_allowlist(client, user_key, db_session):
    """Review round 1 (L2): they can't sign in to revoke it, and no one else can see it. v69:
    the allowlist is a table. v75: the key is vb2007.hu's, so this per-request check is the only
    line: a removal through /users revokes nothing."""
    from app.models import AllowedEmail

    assert client.get("/api/auth/me", headers=bearer(user_key)).status_code == 200
    db_session.query(AllowedEmail).filter(AllowedEmail.email == "allowed@example.com").delete()
    db_session.flush()
    for response in (
        client.get("/api/auth/me", headers=bearer(user_key)),
        client.post("/api/jobs", json={"url": f"https://open.spotify.com/album/{ALBUM_ID}"}, headers=bearer(user_key)),
    ):
        assert response.status_code == 401
        assert response.json()["code"] == "api_key_invalid"


def test_a_stale_expanding_job_is_not_already_queued(client, user_key, db_session, owner):
    """Review round 2 (M1): an expansion that was lost leaves a job `expanding` forever, and a
    key can't cancel it, so past ALREADY_QUEUED_EXPANDING_FOR a re-submit creates a new job."""
    from datetime import datetime, timedelta, timezone

    url = f"https://open.spotify.com/album/{ALBUM_ID}"
    stale = Job(
        source_url=url,
        source_type="album",
        state=JobState.EXPANDING,
        user_id=owner.id,
        created_at=datetime.now(timezone.utc) - jobs_router.ALREADY_QUEUED_EXPANDING_FOR - timedelta(minutes=1),
    )
    db_session.add(stale)
    db_session.commit()
    response = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert response.status_code == 201
    assert response.json()["id"] != str(stale.id)
    # The fresh one does count.
    again = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert again.status_code == 200
    assert again.json()["id"] == response.json()["id"]


def test_already_queued_is_decided_per_job(authenticated_client, db_session, owner):
    """Review round 2 (L5a): one job's unfinished track never makes another job of the same
    user look queued: the track check is correlated to each job."""
    url = f"https://open.spotify.com/album/{ALBUM_ID}"
    other = Job(source_url="https://open.spotify.com/album/1SwW8cXJr9oFXF0AikjUzk", source_type="album",
                state=JobState.EXPANDED, user_id=owner.id)
    settled = Job(source_url=url, source_type="album", state=JobState.EXPANDED, user_id=owner.id)
    db_session.add_all([other, settled])
    db_session.flush()
    db_session.add_all([
        Track(job_id=other.id, spotify_track_id="a" * 22, song_json={"name": "x"}, state=TrackState.WAITING),
        Track(job_id=settled.id, spotify_track_id="b" * 22, song_json={"name": "y"}, state=TrackState.COMPLETED),
    ])
    db_session.commit()
    response = authenticated_client.post("/api/jobs", json={"url": url})
    assert response.status_code == 201
    assert response.json()["hint"] is None


def test_a_keys_own_bucket_answers_429_with_its_retry_after(client, authenticated_client, low_limits, fake_redis, upstream_keys):
    """Review round 2 (L5c): the key's bucket, not the user's, is the one over the limit. v75: the
    bucket is named by the token's hash, never the token."""
    import hashlib

    from app.services import rate_limit

    cookie = dict(authenticated_client.cookies)
    raw = upstream_keys.mint("allowed@example.com")
    key_id = hashlib.sha256(raw.encode()).hexdigest()
    bucket = f"{rate_limit.KEY_PREFIX}create:key:{key_id}"
    fake_redis.values[bucket] = 3
    fake_redis.expires[bucket] = __import__("time").monotonic() + 42
    client.cookies.clear()
    response = client.post("/api/jobs", json={"url": f"https://open.spotify.com/album/{ALBUM_ID}"}, headers=bearer(raw))
    assert response.status_code == 429
    assert 40 <= int(response.headers["Retry-After"]) <= 42
    # The user's cookie isn't held back by the key's bucket.
    client.cookies.update(cookie)
    assert client.post("/api/jobs", json={"url": "search words"}).status_code == 201


@pytest.mark.parametrize(
    "body",
    [{"state": "x\ud800", "code": "c"}, {"state": "a\u0000b", "code": "c"}, {"code": "p\ud800"}, {"error": "x\ud800"}],
)
def test_an_impossible_callback_is_refused_not_a_500(client, monkeypatch, fake_redis, body):
    """A state or code no one can have (a lone surrogate, a NUL) is refused before it reaches a
    hash, the upstream or Postgres (each would be a 500)."""
    from login_support import start_login

    counts = _signs_in_as_allowed(monkeypatch, fake_redis)
    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 10)
    payload = {"state": start_login(client), **body}
    response = client.post(
        "/api/auth/login/callback", content=json.dumps(payload), headers={"Content-Type": "application/json"}
    )
    # v73 (review round 2): with the fields capped, pydantic refuses a lone surrogate itself (422).
    assert (response.status_code, response.json()["code"]) in {
        (400, "login_expired"),
        (400, "login_failed"),
        (422, "request_invalid"),
    }
    assert counts == []


def test_a_busy_cascade_says_so(client, user_key, monkeypatch):
    def busy(ref, cascade):
        raise spotify_urls.CascadeUnavailable("busy")

    monkeypatch.setattr(spotify_urls, "resolve_cascade", busy)
    response = client.post(
        "/api/jobs",
        json={"url": f"https://open.spotify.com/track/{TRACK_ID}", "cascade": "album"},
        headers=bearer(user_key),
    )
    assert response.status_code == 503
    assert response.json()["params"]["reason"] == "busy"


def test_a_broker_error_fails_the_job_instead_of_leaving_it_expanding(client, user_key, monkeypatch, db_session):
    """Live review: the job row was committed and then `expand_job.delay` raised (Redis down),
    leaving a job that never expands and that the hint handed back as already queued."""
    url = f"https://open.spotify.com/album/{ALBUM_ID}"

    def down(job_id):
        raise ConnectionError("broker down")

    monkeypatch.setattr(jobs_router.expand_job, "delay", down)
    response = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert response.status_code == 503
    assert response.json()["code"] == "queue_unavailable"
    job = db_session.query(Job).one()
    db_session.refresh(job)
    assert job.state == JobState.FAILED
    # Archived at once: never really queued, and no "unreadable link" in the incoming panel.
    assert job.archived_at is not None
    monkeypatch.setattr(jobs_router.expand_job, "delay", lambda job_id: None)
    again = client.post("/api/jobs", json={"url": url}, headers=bearer(user_key))
    assert again.status_code == 201
    assert again.json()["id"] != str(job.id)


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/auth/login/callback", {"state": {"x": "\ud800"}, "code": "SECRET-MARKER"}),
        ("/api/auth/login/callback", {"state": ["\ud800"], "code": "SECRET-MARKER"}),
        ("/api/jobs", {"url": ["\ud800"]}),
    ],
)
def test_a_refused_body_is_422_request_invalid_and_never_echoed(authenticated_client, path, body, caplog):
    """Live review: FastAPI's default 422 echoed `input`; a lone surrogate there made it a 500
    whose traceback logged the body, a password included."""
    response = authenticated_client.post(path, content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert response.status_code == 422
    assert response.json()["code"] == "request_invalid"
    assert "SECRET-MARKER" not in response.text
    assert all(set(e) == {"type", "loc", "msg"} for e in response.json()["detail"])
    assert "SECRET-MARKER" not in caplog.text


def test_a_link_or_search_past_the_length_cap_is_refused(authenticated_client, db_session):
    """Live review: a 20 MB search was stored, searched and echoed into every listing."""
    too_long = "x" * (jobs_router.MAX_SUBMIT_LENGTH + 1)
    response = authenticated_client.post("/api/jobs", json={"url": too_long})
    assert response.status_code == 422
    assert response.json()["code"] == "submit_too_long"
    assert response.json()["params"]["max"] == jobs_router.MAX_SUBMIT_LENGTH
    assert db_session.query(Job).count() == 0
    assert authenticated_client.post("/api/jobs", json={"url": "x" * jobs_router.MAX_SUBMIT_LENGTH}).status_code == 201


def test_an_ipv6_host_shares_one_login_bucket_across_its_64(client, monkeypatch, low_limits, fake_redis):
    """Review round 5: one host holds a whole /64 and could rotate through it."""
    from app.services import rate_limit

    allowed = low_limits.login_rate_limit_failures * rate_limit.ADDRESS_LIMIT_FACTOR

    def start(address):
        response = client.get("/api/auth/login/start", headers={"CF-Connecting-IP": address}, follow_redirects=False)
        return "rate_limited" not in response.headers["location"]

    assert [start(f"2001:db8:1:2::{i:x}") for i in range(1, allowed + 2)] == [True] * allowed + [False]
    # Another /64 isn't held back.
    assert start("2001:db8:1:3::1")


def test_expand_job_stores_no_result():
    """Round 5: a stored result made every enqueue wait on the result backend: with Redis
    down, ~19 s of its reconnect retries before the 503."""
    assert jobs_router.expand_job.ignore_result is True
