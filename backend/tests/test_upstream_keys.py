"""v75: a Bearer key is a vb2007.hu `vbk_` key with spotdl's app scope, checked by the upstream's
client-authenticated introspection (API-2, vb2007.hu-api#577) and cached about a minute under the
token's hash. Which routes take a key is test_key_boundary.py's."""

import hashlib
import logging
import time

import pytest
from extension_support import bearer, fake_redis, upstream_keys  # noqa: F401 (fixtures)

from app.models import AllowedEmail, User
from app.services import upstream_auth

pytestmark = pytest.mark.usefixtures("fake_redis")


@pytest.fixture()
def cache(_login_state_in_memory):
    """The in-memory Redis upstream_auth uses (conftest), so the key cache can be read and aged."""
    return _login_state_in_memory


def _age_out(cache) -> None:
    for key in list(cache.values):
        if key.startswith(upstream_auth.KEY_CACHE_PREFIX):
            cache.expires[key] = time.monotonic() - 1


def _me(client, raw):
    return client.get("/api/auth/me", headers=bearer(raw))


def test_an_active_key_with_the_scope_is_its_user(authenticated_client, client, upstream_keys):
    client.cookies.clear()
    response = _me(client, upstream_keys.mint("allowed@example.com"))
    assert response.status_code == 200
    # A key reads who it is and nothing else (no settings, no link scope).
    assert response.json() == {"email": "allowed@example.com", "username": None, "is_admin": False}


@pytest.mark.parametrize("scopes", [[], ["other-app:submit"]], ids=["inactive", "another-apps-scope"])
def test_a_key_without_spotdls_scope_is_invalid(authenticated_client, client, upstream_keys, scopes):
    """The upstream answers a key without the calling client's scopes `active: false`; an active
    answer that somehow lacks `<client>:submit` is refused too."""
    raw = upstream_keys.mint("allowed@example.com", scopes=scopes)
    if scopes:
        upstream_keys.answers[raw] = {**upstream_keys.answers[raw], "active": True}
    client.cookies.clear()
    assert (_me(client, raw).status_code, _me(client, raw).json()["code"]) == (401, "api_key_invalid")


def test_a_revoked_key_stops_working_once_its_answer_ages_out(authenticated_client, client, upstream_keys, cache):
    """API-2: an app may cache an answer for about a minute. Revoked (or expired, or its account
    suspended: all the same `active: false`) on vb2007.hu, the key works until then, not after."""
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    assert _me(client, raw).status_code == 200
    upstream_keys.revoke(raw)
    assert _me(client, raw).status_code == 200
    assert len(upstream_keys.calls) == 1
    _age_out(cache)
    assert _me(client, raw).json()["code"] == "api_key_invalid"
    assert len(upstream_keys.calls) == 2


def test_the_cache_lasts_about_a_minute(authenticated_client, client, upstream_keys, cache):
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    _me(client, raw)
    (key,) = [k for k in cache.values if k.startswith(upstream_auth.KEY_CACHE_PREFIX)]
    assert 55 <= cache.ttl(key) <= 60


def test_an_inactive_answer_is_cached_too(client, upstream_keys):
    """So one bad key costs the upstream's per-client inactive budget one check a minute."""
    raw = upstream_keys.mint("nobody@example.com", scopes=[])
    for _ in range(3):
        assert _me(client, raw).json()["code"] == "api_key_invalid"
    assert upstream_keys.calls == [raw]


@pytest.mark.parametrize(
    "raw",
    ["sdw_0a1b2c3d_" + "A" * 43, "vbk_short", "vbk_" + "A" * 44, "vbk_" + "A" * 42 + "!", "vbk_" + "." * 43, "x" * 47],
)
def test_a_token_not_shaped_like_a_key_never_reaches_the_upstream(client, upstream_keys, raw):
    """An old v53 key included: refused here, never spending the upstream's inactive budget."""
    assert _me(client, raw).json()["code"] == "api_key_invalid"
    assert upstream_keys.calls == []


def test_the_cache_is_keyed_by_the_tokens_hash_and_holds_no_token(authenticated_client, client, upstream_keys, cache):
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    _me(client, raw)
    keys = [k for k in cache.values if k.startswith(upstream_auth.KEY_CACHE_PREFIX)]
    assert keys == [upstream_auth.KEY_CACHE_PREFIX + hashlib.sha256(raw.encode()).hexdigest()]
    stored = " ".join(f"{k} {v}" for k, v in cache.values.items())
    assert raw not in stored and raw[4:] not in stored


@pytest.mark.parametrize("failure", [True, 401, 429, 500, 503], ids=["unreachable", "401", "429", "500", "503"])
def test_an_upstream_outage_is_503_never_cached_and_the_cookie_still_works(
    authenticated_client, client, upstream_keys, cache, caplog, failure
):
    cookie = dict(authenticated_client.cookies)
    raw = upstream_keys.mint("allowed@example.com")
    upstream_keys.offline = failure
    client.cookies.clear()
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            response = _me(client, raw)
            assert (response.status_code, response.json()["code"]) == (503, "upstream_unavailable")
            response = client.post("/api/jobs", json={"url": "https://open.spotify.com/track/0DiWol3AO6WpXZgp0goxAV"}, headers=bearer(raw))
            assert (response.status_code, response.json()["code"]) == (503, "upstream_unavailable")
    # Asked every time: no verdict is never cached.
    assert len(upstream_keys.calls) == 4
    assert not [k for k in cache.values if k.startswith(upstream_auth.KEY_CACHE_PREFIX)]
    assert raw not in caplog.text and raw not in response.text
    assert "no verdict from the upstream" in caplog.text
    # The cookie path never asks the upstream.
    client.cookies.update(cookie)
    assert client.get("/api/auth/me").status_code == 200
    assert len(upstream_keys.calls) == 4
    # Back up: the key works again.
    upstream_keys.offline = False
    client.cookies.clear()
    assert _me(client, raw).status_code == 200


@pytest.mark.parametrize(
    "body",
    [{}, {"active": "yes"}, {"active": True, "scopes": ["spotdl-dev:submit"]}, {"active": True, "email": "a@b.c"}],
    ids=["empty", "not-a-bool", "no-email", "no-scopes"],
)
def test_an_answer_off_the_documented_shape_is_no_verdict(client, upstream_keys, body):
    raw = upstream_keys.mint("allowed@example.com")
    upstream_keys.answers[raw] = body
    assert _me(client, raw).json()["code"] == "upstream_unavailable"


def test_a_dead_cache_still_checks_the_key(authenticated_client, client, upstream_keys, monkeypatch):
    import redis

    class DeadRedis:
        def get(self, *_, **__):
            raise redis.ConnectionError("down")

        set = exists = delete = get

    monkeypatch.setattr(upstream_auth, "_redis", lambda: DeadRedis())
    client.cookies.clear()
    assert _me(client, upstream_keys.mint("allowed@example.com")).status_code == 200


def test_an_off_list_key_holder_is_refused_and_leaves_no_row(client, db_session, upstream_keys):
    """As a login: the allowlist is read before any `users` row is made."""
    raw = upstream_keys.mint("stranger@example.com")
    assert _me(client, raw).json()["code"] == "api_key_invalid"
    assert db_session.query(User).filter(User.email == "stranger@example.com").count() == 0


def test_a_listed_address_without_a_row_gets_one_on_first_use(client, db_session, upstream_keys):
    db_session.add(AllowedEmail(email="newcomer@example.com"))
    db_session.commit()
    raw = upstream_keys.mint("Newcomer@Example.com", username="newbie")
    assert _me(client, raw).json() == {"email": "newcomer@example.com", "username": "newbie", "is_admin": False}
    user = db_session.query(User).filter(User.email == "newcomer@example.com").one()
    assert (user.username, user.is_admin) == ("newbie", False)
    # A later use touches nothing on the row (a key use is no login).
    seen = user.last_login_at
    upstream_keys.answers[raw]["username"] = "renamed"
    for k in list(upstream_auth._redis().values):
        upstream_auth._redis().delete(k)
    assert _me(client, raw).status_code == 200
    db_session.refresh(user)
    assert (user.username, user.last_login_at) == ("newbie", seen)


def test_the_cookie_me_names_the_scope_a_key_needs(authenticated_client):
    """For /account's "Create a key on vb2007.hu" link: `<client id>:submit`."""
    assert authenticated_client.get("/api/auth/me").json()["api_key_scope"] == upstream_auth.key_scope()
    assert upstream_auth.key_scope().endswith(":submit")


def test_a_first_login_after_a_keys_first_use_updates_the_row(client, db_session, upstream_keys, monkeypatch):
    """Review round 1: before v75 only a login made a row; now a key may have made it first."""
    from login_support import sign_in_as

    db_session.add(AllowedEmail(email="newcomer@example.com"))
    db_session.commit()
    assert _me(client, upstream_keys.mint("newcomer@example.com")).status_code == 200
    assert sign_in_as(client, monkeypatch, "newcomer@example.com").status_code == 200
    user = db_session.query(User).filter(User.email == "newcomer@example.com").one()
    db_session.refresh(user)
    assert user.last_login_at is not None


def test_a_corrupt_cache_value_asks_the_upstream_again(authenticated_client, client, upstream_keys, cache):
    raw = upstream_keys.mint("allowed@example.com")
    cache.set(upstream_auth.KEY_CACHE_PREFIX + hashlib.sha256(raw.encode()).hexdigest(), "{not json", ex=60)
    client.cookies.clear()
    assert _me(client, raw).status_code == 200
    assert upstream_keys.calls == [raw]


def test_key_checks_that_ask_the_upstream_are_limited_per_address(
    authenticated_client, client, upstream_keys, monkeypatch, fake_redis, cache
):
    request_cache = lambda: cache  # noqa: E731
    """Review rounds 1-2: made-up well-formed keys would each spend one of the upstream's inactive
    checks, a budget shared by every user of this client. A check that asks the upstream is
    counted before it asks (a burst can't slip through) and refunded when the key is active; a
    cached verdict and a token not shaped like a key never count, so neither junk nor an address
    over the limit locks out a key already known good; another address isn't held back."""
    from app.config import get_settings
    from app.services import rate_limit

    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 2)
    allowed = 2 * rate_limit.ADDRESS_LIMIT_FACTOR
    client.cookies.clear()
    here = {"CF-Connecting-IP": "203.0.113.7"}

    def me(raw, where=here):
        return client.get("/api/auth/me", headers={**bearer(raw), **where})

    good, fresh_good = upstream_keys.mint("allowed@example.com"), upstream_keys.mint("allowed@example.com")
    # Valid keys never use the address up, nor does junk the upstream is never asked about.
    for _ in range(allowed + 5):
        assert me(upstream_keys.mint("allowed@example.com")).status_code == 200
        assert me("sdw_0a1b2c3d_" + "x" * 43).json()["code"] == "api_key_invalid"
    assert me(good).status_code == 200
    made_up = [upstream_keys.mint("nobody@example.com", scopes=[]) for _ in range(allowed + 1)]
    codes = [me(k).json()["code"] for k in made_up]
    assert codes == ["api_key_invalid"] * allowed + ["key_checks_limited"]
    # The one over the limit never reached the upstream.
    assert made_up[-1] not in upstream_keys.calls
    # A key whose active verdict is cached still gets in; a new one from here waits.
    assert me(good).status_code == 200
    over = me(fresh_good)
    assert over.status_code == 429 and int(over.headers["Retry-After"]) >= 1
    # Round 3: a key active within the last 15 minutes isn't locked out when its cache entry lapses.
    _age_out(request_cache())
    assert me(good).status_code == 200
    assert me(fresh_good, {"CF-Connecting-IP": "198.51.100.4"}).status_code == 200
    # The bucket names the address by its hash only.
    assert not [k for k in fake_redis.values if "203.0.113.7" in k]


def test_an_outage_never_turns_into_a_limit(authenticated_client, client, upstream_keys, monkeypatch, fake_redis):
    """Review round 3: a check without a verdict is counted while it runs, then given back, so a
    key retried through an outage isn't refused once the upstream is back."""
    from app.config import get_settings
    from app.services import rate_limit

    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 1)
    upstream_keys.offline = True
    here = {"CF-Connecting-IP": "203.0.113.9"}
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    for _ in range(rate_limit.ADDRESS_LIMIT_FACTOR * 3):
        assert client.get("/api/auth/me", headers={**bearer(raw), **here}).json()["code"] == "upstream_unavailable"
    upstream_keys.offline = False
    assert client.get("/api/auth/me", headers={**bearer(raw), **here}).status_code == 200


def test_a_refund_never_takes_a_bucket_below_zero(fake_redis, monkeypatch):
    """Review round 3: a refund landing after its window ended made the bucket -1 with no expiry."""
    from app.config import get_settings
    from app.services import rate_limit

    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 1)
    rate_limit.refund_key_check("203.0.113.10")
    assert fake_redis.values == {}
    rate_limit.spend_key_check("203.0.113.10")
    rate_limit.refund_key_check("203.0.113.10")
    rate_limit.refund_key_check("203.0.113.10")
    (bucket,) = fake_redis.values
    assert fake_redis.values[bucket] == 0 and fake_redis.ttl(bucket) > 0


def test_only_a_few_checks_wait_on_the_upstream_at_once(authenticated_client, client, upstream_keys, monkeypatch):
    """Review round 3: a stalled upstream can't fill the threadpool the cookie path shares; past
    the cap a check answers no verdict at once, and isn't counted against its address."""
    import threading

    monkeypatch.setattr(upstream_auth, "_IN_FLIGHT", threading.BoundedSemaphore(1))
    assert upstream_auth._IN_FLIGHT.acquire(blocking=False)
    client.cookies.clear()
    response = _me(client, upstream_keys.mint("allowed@example.com"))
    assert (response.status_code, response.json()["code"]) == (503, "upstream_unavailable")
    assert upstream_keys.calls == []
    upstream_auth._IN_FLIGHT.release()
    assert _me(client, upstream_keys.mint("allowed@example.com")).status_code == 200


def test_an_active_key_is_cached_no_longer_than_it_lives(authenticated_client, client, upstream_keys, cache):
    """Review round 2: an expired key stops at its expiry, not up to a minute after."""
    from datetime import datetime, timedelta, timezone

    raw = upstream_keys.mint("allowed@example.com")
    soon = datetime.now(timezone.utc) + timedelta(seconds=10)
    upstream_keys.answers[raw]["expiresAt"] = soon.isoformat().replace("+00:00", "Z")
    client.cookies.clear()
    assert _me(client, raw).status_code == 200
    (key,) = [k for k in cache.values if k.startswith(upstream_auth.KEY_CACHE_PREFIX)]
    assert 1 <= cache.ttl(key) <= 10


# --- ported from v53's test_api_keys.py (review round 1) -----------------------------------------


@pytest.fixture()
def _more_identities(db_session):
    for email in ("a@example.com", "b@example.com", "other@example.com"):
        db_session.merge(AllowedEmail(email=email))
    db_session.flush()


@pytest.mark.usefixtures("_more_identities")
def test_a_users_key_sees_only_their_own_jobs_through_create(client, upstream_keys, monkeypatch):
    """A key's only read is the job it just created (or its own unfinished duplicate): B's key
    re-submitting A's link gets a new job of B's own, never A's."""
    from app.routers import jobs as jobs_router

    monkeypatch.setattr(jobs_router.expand_job, "delay", lambda job_id: None)
    url = "https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy"
    key_a, key_b = upstream_keys.mint("a@example.com"), upstream_keys.mint("b@example.com")
    client.cookies.clear()
    job_a = client.post("/api/jobs", json={"url": url}, headers=bearer(key_a)).json()
    job_b = client.post("/api/jobs", json={"url": url}, headers=bearer(key_b))
    assert job_b.status_code == 201
    assert job_b.json()["id"] != job_a["id"]
    assert job_b.json()["owner_email"] == "b@example.com"
    assert job_b.json()["hint"] is None
    assert client.get("/api/jobs", headers=bearer(key_b)).status_code == 401
    assert client.get(f"/api/jobs/{job_b.json()['id']}", headers=bearer(key_b)).status_code == 200
    foreign = client.get(f"/api/jobs/{job_a['id']}", headers=bearer(key_b))
    assert (foreign.status_code, foreign.json()["code"]) == (404, "job_not_found")
    assert client.get(f"/api/jobs/{job_a['id']}", headers=bearer(key_a)).json()["id"] == job_a["id"]
    assert client.get(f"/api/jobs/{job_b.json()['id']}/tracks", headers=bearer(key_b)).status_code == 401


@pytest.mark.usefixtures("_more_identities")
def test_cookie_is_tried_before_the_key(client, authenticated_client, session_cookie, upstream_keys):
    other_raw = upstream_keys.mint("other@example.com")
    client.cookies.clear()
    response = client.get("/api/auth/me", headers=bearer(other_raw), cookies=session_cookie("allowed@example.com"))
    assert response.json()["email"] == "allowed@example.com"
    # The cookie path keeps its full answer, and never asked the upstream.
    assert "keyboard_shortcuts" in response.json()
    assert upstream_keys.calls == []


def test_an_invalid_cookie_falls_back_to_the_key(client, authenticated_client, upstream_keys):
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    response = client.get("/api/auth/me", headers=bearer(raw), cookies={"SPOTDL_SESSION": "stale"})
    assert (response.status_code, response.json()["email"]) == (200, "allowed@example.com")


def test_a_nul_in_the_session_cookie_is_no_session_and_falls_back_to_the_key(client, authenticated_client, upstream_keys):
    """Live review (v53): Starlette unquotes `"\\000"` in a quoted cookie into a NUL Postgres can't
    compare; it was a 500 on every route."""
    raw = upstream_keys.mint("allowed@example.com")
    client.cookies.clear()
    bad = {"Cookie": 'SPOTDL_SESSION="\\000abc"'}
    assert client.get("/api/auth/me", headers=bad).status_code == 401
    assert client.get("/api/jobs", headers=bad).status_code == 401
    assert client.get("/api/auth/me", headers={**bad, **bearer(raw)}).json()["email"] == "allowed@example.com"


def test_get_valid_session_never_queries_an_unstorable_token():
    """Review round 5 (v53): Postgres raises on a NUL in a query parameter, so the guard must run
    before any query."""
    from app.services.sessions import get_valid_session

    class NoQueries:
        def query(self, *args, **kwargs):
            raise AssertionError("queried")

    assert get_valid_session(NoQueries(), "\x00abc") is None
    assert get_valid_session(NoQueries(), "a\ud800") is None


@pytest.mark.parametrize(
    "header",
    ["Bearer sdw_00000000_notarealkey", "Bearer not-even-shaped-like-a-key", "Basic dXNlcjpwYXNz", "Bearer "],
)
def test_an_unknown_or_malformed_credential_is_401(client, upstream_keys, header):
    client.cookies.clear()
    response = client.get("/api/auth/me", headers={"Authorization": header})
    assert response.status_code == 401
    assert upstream_keys.calls == []


def test_an_upstream_429_stays_counted(authenticated_client, client, upstream_keys, monkeypatch, fake_redis):
    """Review round 4: the upstream saying "slow down" (its inactive budget spent) isn't refunded,
    or nothing would stop spotdl asking again and again."""
    from app.config import get_settings
    from app.services import rate_limit

    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 1)
    upstream_keys.offline = 429
    here = {"CF-Connecting-IP": "203.0.113.11"}
    client.cookies.clear()
    answers = [
        client.get("/api/auth/me", headers={**bearer(upstream_keys.mint("a@example.com")), **here})
        for _ in range(rate_limit.ADDRESS_LIMIT_FACTOR + 1)
    ]
    codes = [(r.status_code, r.json().get("code")) for r in answers]
    assert codes == [(503, "upstream_unavailable")] * rate_limit.ADDRESS_LIMIT_FACTOR + [(429, "key_checks_limited")], codes
