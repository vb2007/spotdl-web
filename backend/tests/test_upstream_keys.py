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


def test_an_active_key_with_the_scope_is_its_user_and_never_admin(authenticated_client, client, upstream_keys):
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

        set = get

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
