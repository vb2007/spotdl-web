"""v73: "Sign in with vb2007.hu" through the router: `/api/auth/login/start` and `/callback`, the
shared login tail (allowlist, v72's admin flag, the session), and every refusal."""

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.models import AllowedEmail, Job, JobSourceType, JobState, Track, TrackState, UserSession
from app.routers import auth
from app.services import upstream_auth
from extension_support import FakeRedis
from login_support import binding, sign_in_as, start_login, stored
from test_upstream_auth import DeadRedis

UPSTREAM = json.loads((Path(__file__).parent / "fixtures" / "upstream_auth.json").read_text())
ALLOWED = "allowed@example.com"
OFF_LIST = "someone-else@example.com"


def _sessions(db_session) -> int:
    db_session.expire_all()
    return db_session.query(UserSession).count()


def _login_cookie_cleared(response) -> bool:
    return any(
        c.startswith("SPOTDL_LOGIN_") and "Max-Age=0" in c and "Path=/api/auth" in c
        for c in response.headers.get_list("set-cookie")
    )


def _exchange_answers(monkeypatch, result) -> list[str]:
    """`upstream_auth.exchange` answers `result`; returns the codes it was asked about."""
    asked: list[str] = []

    async def fake(code, pending):
        asked.append(code)
        return result

    monkeypatch.setattr(auth.upstream_auth, "exchange", fake)
    return asked


def test_a_sign_in_sets_the_session_and_me_returns_the_identity(client, monkeypatch, db_session):
    response = sign_in_as(client, monkeypatch, ALLOWED)

    assert response.status_code == 200
    assert response.json() == {"email": ALLOWED, "username": None, "is_admin": False, "next": None}
    session_cookie = next(c for c in response.headers.get_list("set-cookie") if c.startswith("SPOTDL_SESSION="))
    assert "HttpOnly" in session_cookie and "Secure" in session_cookie and "SameSite=lax" in session_cookie
    assert _login_cookie_cleared(response)
    assert _sessions(db_session) == 1

    me_response = client.get("/api/auth/me")
    assert me_response.status_code == 200
    assert me_response.json() == {
        "email": ALLOWED,
        "username": None,
        "is_admin": False,
        "keyboard_shortcuts": True,
        "language": None,
        "clock": None,
        "job_notifications": False,
        # v75: the scope a vb2007.hu key needs here (the test client's id, `spotdl-dev`).
        "api_key_scope": upstream_auth.key_scope(),
    }


def test_a_sign_in_stores_and_returns_the_upstream_username(client, monkeypatch):
    response = sign_in_as(client, monkeypatch, ALLOWED, username="cooluser")

    assert response.status_code == 200
    assert response.json()["username"] == "cooluser"
    assert client.get("/api/auth/me").json()["username"] == "cooluser"


def test_a_new_username_overwrites_the_stale_one_and_none_keeps_it(client, monkeypatch):
    sign_in_as(client, monkeypatch, ALLOWED, username="oldname")
    assert sign_in_as(client, monkeypatch, ALLOWED, username="newname").json()["username"] == "newname"
    # A later sign-in whose answer has no usable username keeps the last known-good value.
    assert sign_in_as(client, monkeypatch, ALLOWED, username=None).json()["username"] == "newname"


def test_the_upstream_address_is_matched_case_insensitively(client, monkeypatch):
    response = sign_in_as(client, monkeypatch, "Allowed@Example.COM")
    assert response.status_code == 200 and response.json()["email"] == ALLOWED


def test_protected_route_without_session_returns_401(client):
    assert client.get("/api/auth/me").status_code == 401


def test_logout_clears_session(client, monkeypatch):
    sign_in_as(client, monkeypatch, ALLOWED)

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/auth/me").status_code == 401


# --- the start ----------------------------------------------------------------------------------


def test_the_start_redirects_to_the_authorize_page_and_binds_this_browser(client):
    started = client.get("/api/auth/login/start", params={"next": "/share?url=https://x"}, follow_redirects=False)

    assert started.status_code == 302
    location = urlsplit(started.headers["location"])
    assert location.path == "/oauth/authorize"
    query = parse_qs(location.query)
    assert query["redirect_uri"] == ["http://localhost:5173/login/callback"]
    (cookie,) = [c for c in started.headers.get_list("set-cookie") if c.startswith("SPOTDL_LOGIN_")]
    for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/api/auth", "Max-Age=600"):
        assert attribute in cookie
    pending = stored(query["state"][0])
    assert pending.next == "/share?url=https://x"
    assert cookie.startswith(upstream_auth.binding_cookie_name(query["state"][0]) + "=")
    assert pending.bound_to(binding(client, query["state"][0]))


@pytest.mark.parametrize(
    "next_path",
    ["https://evil.example/share", "//evil.example/share", "/\\evil.example", "/settings", "/share/../x", "/sharex", "/share\nx"],
)
def test_a_next_off_the_share_page_is_dropped(client, next_path):
    state = start_login(client, next_path)
    assert stored(state).next is None


def test_a_rate_limited_start_goes_back_to_login_saying_so(client, monkeypatch):
    from app.config import get_settings

    store = FakeRedis()
    monkeypatch.setattr(auth.rate_limit, "_redis", lambda: store)
    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 1)
    for _ in range(auth.rate_limit.ADDRESS_LIMIT_FACTOR):
        start_login(client)

    refused = client.get("/api/auth/login/start", params={"next": "/share?url=x"}, follow_redirects=False)

    assert refused.status_code == 302
    location = urlsplit(refused.headers["location"])
    assert location.path == "/login" and not location.netloc
    assert parse_qs(location.query) == {"error": ["rate_limited"], "retry_after": ["900"], "next": ["/share?url=x"]}
    assert "SPOTDL_LOGIN_" not in refused.headers.get("set-cookie", "")


def test_a_state_store_outage_fails_the_start_closed(client, monkeypatch):
    monkeypatch.setattr(upstream_auth, "_redis", lambda: DeadRedis())
    refused = client.get("/api/auth/login/start", follow_redirects=False)
    assert refused.status_code == 302 and refused.headers["location"] == "/login?error=login_unavailable"
    assert "set-cookie" not in refused.headers


# --- the callback's refusals ----------------------------------------------------------------------


def _assert_refused(response, db_session, status: int, code: str) -> None:
    assert (response.status_code, response.json()["code"]) == (status, code), response.text
    assert "SPOTDL_SESSION" not in response.headers.get("set-cookie", "")
    # A refusal that spent this browser's sign-in clears its binding; one naming none (expired)
    # leaves it, so a stray callback can't end a sign-in under way.
    assert _login_cookie_cleared(response) is (code != "login_expired")
    assert _sessions(db_session) == 0


def test_a_reused_state_is_login_expired(client, monkeypatch, db_session):
    _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    state = start_login(client)
    assert client.post("/api/auth/login/callback", json={"state": state, "code": "c"}).status_code == 200
    client.cookies.delete("SPOTDL_SESSION")
    db_session.query(UserSession).delete()
    db_session.commit()

    _assert_refused(client.post("/api/auth/login/callback", json={"state": state, "code": "c"}), db_session, 400, "login_expired")


@pytest.mark.parametrize("body", [{"code": "c"}, {"state": "", "code": "c"}, {"state": "never-issued", "code": "c"}, {"state": "a\x00b", "code": "c"}])
def test_a_missing_or_unknown_state_is_login_expired(client, monkeypatch, db_session, body):
    asked = _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    start_login(client)
    _assert_refused(client.post("/api/auth/login/callback", json=body), db_session, 400, "login_expired")
    assert asked == []


def test_a_state_from_another_browser_is_login_expired_and_left_alone(client, monkeypatch, db_session):
    """Login CSRF: a callback URL carrying someone else's state and code never signs this browser
    in, and doesn't spend that sign-in either (its own browser still finishes it)."""
    asked = _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    state = start_login(client)
    name, value = upstream_auth.binding_cookie_name(state), binding(client, state)
    client.cookies.delete(name, path="/api/auth")
    _assert_refused(client.post("/api/auth/login/callback", json={"state": state, "code": "c"}), db_session, 400, "login_expired")
    client.cookies.set(name, "a-guessed-binding", path="/api/auth")
    _assert_refused(client.post("/api/auth/login/callback", json={"state": state, "code": "c"}), db_session, 400, "login_expired")
    assert asked == [] and stored(state) is not None
    client.cookies.set(name, value, path="/api/auth")
    assert client.post("/api/auth/login/callback", json={"state": state, "code": "c"}).status_code == 200


def test_a_wrong_code_is_login_failed(client, monkeypatch, db_session):
    asked = _exchange_answers(monkeypatch, upstream_auth.Rejected())
    state = start_login(client)
    _assert_refused(client.post("/api/auth/login/callback", json={"state": state, "code": "wrong"}), db_session, 400, "login_failed")
    assert asked == ["wrong"]


def test_upstream_access_denied_is_login_denied_without_an_exchange(client, monkeypatch, db_session):
    asked = _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    state = start_login(client)
    response = client.post("/api/auth/login/callback", json={"state": state, "error": "access_denied"})
    _assert_refused(response, db_session, 400, "login_denied")
    assert asked == []


@pytest.mark.parametrize("body", [{"error": "invalid_request"}, {"error": "unsupported_response_type", "code": "c"}, {}, {"code": ""}])
def test_another_upstream_error_or_no_code_is_login_failed(client, monkeypatch, db_session, body):
    asked = _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    state = start_login(client)
    _assert_refused(client.post("/api/auth/login/callback", json={"state": state, **body}), db_session, 400, "login_failed")
    assert asked == []


@pytest.mark.parametrize(
    ("result", "status", "code"),
    [
        (upstream_auth.AccountUnavailable(), 403, "account_suspended"),
        (upstream_auth.Unavailable(), 503, "login_unavailable"),
        (upstream_auth.RateLimited(840), 429, "rate_limited"),
    ],
)
def test_the_exchanges_other_answers_each_have_their_code(client, monkeypatch, db_session, result, status, code):
    _exchange_answers(monkeypatch, result)
    state = start_login(client)
    response = client.post("/api/auth/login/callback", json={"state": state, "code": "c"})
    _assert_refused(response, db_session, status, code)
    if code == "rate_limited":
        assert response.json()["params"] == {"retry_after": 840} and response.headers["retry-after"] == "840"


def test_a_state_store_outage_fails_the_callback_closed(client, monkeypatch, db_session):
    asked = _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    state = start_login(client)
    monkeypatch.setattr(upstream_auth, "_redis", lambda: DeadRedis())
    response = client.post("/api/auth/login/callback", json={"state": state, "code": "c"})
    assert (response.status_code, response.json()["code"]) == (503, "login_unavailable")
    assert asked == [] and _sessions(db_session) == 0


def test_a_sign_in_costs_one_and_junk_callbacks_count_too(client, monkeypatch):
    """v73: the address limit counts each start (a sign-in costs one: its callback doesn't count),
    and each callback naming no sign-in of this browser's; over it, a junk callback is 429 before
    anything is read, while a real sign-in's callback still finishes."""
    from app.config import get_settings

    store = FakeRedis()
    monkeypatch.setattr(auth.rate_limit, "_redis", lambda: store)
    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 1)
    _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    limit = auth.rate_limit.ADDRESS_LIMIT_FACTOR
    for _ in range(limit - 2):
        assert client.post("/api/auth/login/callback", json={"state": start_login(client), "code": "c"}).status_code == 200
    assert sum(int(v) for v in store.values.values()) == limit - 2
    started = start_login(client)
    junk = client.post("/api/auth/login/callback", json={"state": "never-issued", "code": "c"})
    assert (junk.status_code, junk.json()["code"]) == (400, "login_expired")
    over = client.post("/api/auth/login/callback", json={"state": "never-issued", "code": "c"})
    assert (over.status_code, over.json()["code"]) == (429, "rate_limited")
    # The window is full, yet the sign-in started inside it finishes.
    assert client.post("/api/auth/login/callback", json={"state": started, "code": "c"}).status_code == 200


def test_two_sign_ins_in_one_browser_both_finish(client, monkeypatch, db_session):
    """Each sign-in has its own binding cookie: two tabs signing in at once (or a start from another
    site) never unbind one another, whichever answers first."""
    _exchange_answers(monkeypatch, upstream_auth.SignedIn(ALLOWED, upstream_auth.Identity()))
    first, second = start_login(client), start_login(client)
    assert client.post("/api/auth/login/callback", json={"state": second, "code": "c"}).status_code == 200
    assert client.post("/api/auth/login/callback", json={"state": first, "code": "c"}).status_code == 200
    assert _sessions(db_session) == 2


# --- no oracle: an off-list identity ---------------------------------------------------------------


@pytest.mark.parametrize(
    "identity",
    [
        upstream_auth.Identity(),
        upstream_auth.Identity("someone", False),
        upstream_auth.Identity("someone", True),
        upstream_auth.Identity(None, None),
    ],
)
def test_an_off_list_identity_gets_one_answer_whatever_the_upstream_said(client, monkeypatch, db_session, identity):
    """However it signed in on vb2007.hu (password, MFA, a passkey: spotdl never learns which), and
    whatever its flags, an off-list identity gets exactly the same bytes, and no session."""
    answers = set()
    for email in (OFF_LIST, "another-stranger@example.com"):
        _exchange_answers(monkeypatch, upstream_auth.SignedIn(email, identity))
        response = client.post("/api/auth/login/callback", json={"state": start_login(client), "code": "c"})
        answers.add(_answer_bytes(response))
        _assert_refused(response, db_session, 403, "login_not_allowed")
    reference = _off_list_reference(client, monkeypatch)
    assert answers == {reference}


def _answer_bytes(response):
    """Status, body and the Set-Cookie headers, byte for byte, but for the cleared binding cookie's
    name, which comes from the sign-in's own (random) state, never from what the upstream said."""
    cookies = tuple(re.sub(r"SPOTDL_LOGIN_[0-9a-f]+=", "SPOTDL_LOGIN_<state>=", c) for c in response.headers.get_list("set-cookie"))
    return response.status_code, response.content, cookies


def _off_list_reference(client, monkeypatch):
    _exchange_answers(monkeypatch, upstream_auth.SignedIn(OFF_LIST, upstream_auth.Identity()))
    return _answer_bytes(client.post("/api/auth/login/callback", json={"state": start_login(client), "code": "c"}))


def test_a_demoted_admin_without_a_row_gets_the_off_list_answer(client, monkeypatch, make_user, db_session):
    make_user(OFF_LIST, is_admin=True)
    db_session.commit()
    _exchange_answers(monkeypatch, upstream_auth.SignedIn(OFF_LIST, upstream_auth.Identity(None, False)))
    demoted = client.post("/api/auth/login/callback", json={"state": start_login(client), "code": "c"})
    assert _answer_bytes(demoted) == _off_list_reference(client, monkeypatch)


# --- the real exchange behind the router, upstream mocked at the transport -----------------------


def test_the_whole_flow_sends_the_stored_verifier_and_never_answers_a_secret(client, monkeypatch, db_session):
    """Start, the upstream's token call (mocked at the transport, answering the nonce the start
    sent) and the callback: the verifier is the start's S256 challenge's, the client secret goes
    only to the token call, and neither it, the code nor the verifier is in any answer."""
    seen: list[httpx.Request] = []
    real = httpx.AsyncClient
    nonce: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={**UPSTREAM["token_ok"], "nonce": nonce["value"], "isSuperuser": False})

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
    started = client.get("/api/auth/login/start", follow_redirects=False)
    query = {k: v[0] for k, v in parse_qs(urlsplit(started.headers["location"]).query).items()}
    nonce["value"] = query["nonce"]

    done = client.post("/api/auth/login/callback", json={"state": query["state"], "code": "the-one-time-code"})

    assert done.status_code == 200, done.text
    assert done.json() == {"email": ALLOWED, "username": "someone", "is_admin": False, "next": None}
    (token,) = seen
    form = {k: v[0] for k, v in parse_qs(token.content.decode()).items()}
    import base64
    import hashlib

    challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
    assert challenge == query["code_challenge"]
    assert form["redirect_uri"] == query["redirect_uri"] and form["code"] == "the-one-time-code"
    for response in (started, done):
        shown = response.text + json.dumps(dict(response.headers))
        for secret in ("test-client-secret", "the-one-time-code", form["code_verifier"]):
            assert secret not in shown


# --- v72: is_admin follows the upstream's isSuperuser ---------------------------------------------


def _admin_answers(client, cookies=None) -> tuple[int, int]:
    """A hidden admin route (404 for a non-admin, v56) and an id-free one (403)."""
    stats = client.get("/api/admin/stats", cookies=cookies)
    proxies = client.get("/api/proxies", cookies=cookies)
    if stats.status_code == 404:
        assert stats.json() == {"detail": "Not Found"}
    if proxies.status_code == 403:
        assert proxies.json()["code"] == "admin_required"
    return stats.status_code, proxies.status_code


def test_is_superuser_true_grants_admin_and_false_revokes_it(client, monkeypatch, db_session, session_cookie):
    response = sign_in_as(client, monkeypatch, ALLOWED, is_superuser=True)
    assert response.json()["is_admin"] is True
    assert _admin_answers(client) == (200, 200)
    # Another device's session of the same user: the flag is the user's, not the session's.
    other_device = session_cookie(ALLOWED)
    assert _admin_answers(client, other_device) == (200, 200)

    response = sign_in_as(client, monkeypatch, ALLOWED, is_superuser=False)
    assert response.status_code == 200 and response.json()["is_admin"] is False
    assert _admin_answers(client) == (404, 403)
    assert _admin_answers(client, other_device) == (404, 403)
    assert client.get("/api/auth/me", cookies=other_device).json()["is_admin"] is False


@pytest.mark.parametrize("start", [True, False])
def test_an_unknown_superuser_flag_changes_nothing(client, monkeypatch, start):
    """An odd flag in the token answer (upstream_auth's Identity with None) keeps it, either way."""
    sign_in_as(client, monkeypatch, ALLOWED, is_superuser=start)
    response = sign_in_as(client, monkeypatch, ALLOWED, is_superuser=None)
    assert response.status_code == 200 and response.json()["is_admin"] is start


def test_a_demoted_admin_without_a_row_is_refused_and_cut_off(client, monkeypatch, db_session, make_user):
    """Allowed only as the admin (no allowlist row), and the upstream says that's over: the
    demotion is kept, they're cut off as a v69 removal would (their other sessions end, their
    unstarted jobs are held, their streams are told), and the login is refused like an off-list
    one (review round 1)."""
    from app.services import allowlist, events
    from app.services.sessions import create_session

    user = make_user(OFF_LIST, is_admin=True)
    create_session(db_session, user.id)
    job = Job(source_url="https://open.spotify.com/album/x", source_type=JobSourceType.ALBUM, state=JobState.EXPANDED, user_id=user.id)
    db_session.add(job)
    db_session.flush()
    db_session.add(Track(job_id=job.id, spotify_track_id="t1", song_json={"name": "Song"}, state=TrackState.PENDING))
    db_session.commit()
    control = []
    monkeypatch.setattr(events, "publish_control", lambda user_id, kind: control.append(kind))
    monkeypatch.setattr(allowlist, "_announce_jobs", lambda *a: None)
    response = sign_in_as(client, monkeypatch, OFF_LIST, is_superuser=False)
    assert response.status_code == 403 and response.json()["code"] == "login_not_allowed"
    assert "SPOTDL_SESSION" not in response.cookies
    db_session.refresh(user)
    db_session.refresh(job)
    assert user.is_admin is False
    assert db_session.query(UserSession).filter(UserSession.user_id == user.id).count() == 0
    assert job.held_at is not None
    assert control == [events.CONTROL_REVOKED]


def test_a_demoting_login_tells_the_open_streams(client, monkeypatch):
    """The admin-scoped streams close at once (`admin_lost`), not only on their 15 s re-check;
    a login that changes nothing, or grants, publishes nothing (review round 1)."""
    from app.services import events

    control = []
    monkeypatch.setattr(events, "publish_control", lambda user_id, kind: control.append(kind))
    for flag in (True, True, None, False, False):
        assert sign_in_as(client, monkeypatch, ALLOWED, is_superuser=flag).status_code == 200
    assert control == [events.CONTROL_ADMIN_LOST]


def test_an_admin_without_a_row_still_signs_in(client, monkeypatch, db_session, make_user):
    make_user(OFF_LIST, is_admin=True)
    db_session.commit()
    response = sign_in_as(client, monkeypatch, OFF_LIST, is_superuser=True)
    assert response.status_code == 200 and response.json()["is_admin"] is True


def test_no_router_keeps_a_shared_error_to_raise():
    """v71 (review round 3): a module-level exception raised again and again chains each raising
    request's traceback onto itself, keeping its frames (a password, an upstream token) alive for
    the process's life. Every error is built per raise."""
    import importlib
    import pkgutil

    import app.routers

    shared = [
        f"{info.name}.{name}"
        for info in pkgutil.iter_modules(app.routers.__path__)
        for name, value in vars(importlib.import_module(f"app.routers.{info.name}")).items()
        if isinstance(value, BaseException)
    ]
    assert shared == []


@pytest.mark.parametrize(
    ("referer", "callback"),
    [
        ("http://127.0.0.1:5173/login?next=%2Fshare", "http://127.0.0.1:5173/login/callback"),
        ("http://localhost:5173/login", "http://localhost:5173/login/callback"),
        ("https://evil.example/login", "http://localhost:5173/login/callback"),
        ("not a url", "http://localhost:5173/login/callback"),
        (None, "http://localhost:5173/login/callback"),
    ],
)
def test_the_callback_is_on_the_frontend_origin_the_browser_started_on(client, referer, callback):
    """v73: the `SPOTDL_LOGIN` cookie belongs to the host the start ran on, so the callback must
    come back there: the FRONTEND_ORIGINS entry the link's Referer names, else the first."""
    headers = {"Referer": referer} if referer else {}
    started = client.get("/api/auth/login/start", headers=headers, follow_redirects=False)
    query = parse_qs(urlsplit(started.headers["location"]).query)
    assert query["redirect_uri"] == [callback]
    assert stored(query["state"][0]).redirect_uri == callback


@pytest.mark.parametrize(
    ("body", "result", "code"),
    [
        ({"error": "access_denied"}, None, "login_denied"),
        ({"code": "c"}, upstream_auth.Rejected(), "login_failed"),
        ({"code": "c"}, upstream_auth.AccountUnavailable(), "account_suspended"),
        ({"code": "c"}, upstream_auth.Unavailable(), "login_unavailable"),
        ({"code": "c"}, upstream_auth.RateLimited(60), "rate_limited"),
        ({"code": "c"}, upstream_auth.SignedIn(OFF_LIST, upstream_auth.Identity()), "login_not_allowed"),
    ],
)
def test_a_refused_sign_in_says_where_it_was_for(client, monkeypatch, db_session, body, result, code):
    """v73 (review round 1): a refusal of this browser's own sign-in answers its `next` (a v65
    share), so /login keeps the share waiting for the next try."""
    _exchange_answers(monkeypatch, result)
    state = start_login(client, "/share?url=https://open.spotify.com/track/x")
    refused = client.post("/api/auth/login/callback", json={"state": state, **body})
    assert refused.json()["code"] == code
    assert refused.json()["params"]["next"] == "/share?url=https://open.spotify.com/track/x"
    assert _login_cookie_cleared(refused) and _sessions(db_session) == 0


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_another_sites_start_is_sent_to_login_uncounted(client, monkeypatch, site, _login_state_in_memory):
    """v73 (review round 2): another site's link or `<img>` to the start neither counts against the
    address's sign-in limit nor stores a state; it goes to /login (keeping a safe `next`)."""
    from app.config import get_settings

    store = FakeRedis()
    monkeypatch.setattr(auth.rate_limit, "_redis", lambda: store)
    monkeypatch.setattr(get_settings(), "login_rate_limit_failures", 1)
    answer = client.get(
        "/api/auth/login/start",
        params={"next": "/share?url=x"},
        headers={"Sec-Fetch-Site": site},
        follow_redirects=False,
    )
    assert answer.status_code == 302 and answer.headers["location"] == "/login?next=%2Fshare%3Furl%3Dx"
    assert "set-cookie" not in answer.headers
    assert store.values == {} and _login_state_in_memory.values == {}
    # This site's own link (or none: a bookmark, the installed app) still starts one.
    for own in ("same-origin", "none"):
        started = client.get("/api/auth/login/start", headers={"Sec-Fetch-Site": own}, follow_redirects=False)
        assert "/oauth/authorize?" in started.headers["location"]


@pytest.mark.parametrize("body", [{"state": "s" * 513, "code": "c"}, {"state": "s", "code": "c" * 513}, {"state": "s", "error": "e" * 65}])
def test_an_oversized_callback_is_refused_before_anything_is_read(client, body):
    refused = client.post("/api/auth/login/callback", json=body)
    assert (refused.status_code, refused.json()["code"]) == (422, "request_invalid")
