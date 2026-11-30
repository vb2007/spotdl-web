"""v73: `upstream_auth` against upstream v3.6.0's identity provider (tests/fixtures/upstream_auth.json),
through `httpx.MockTransport`, so the real request/response handling runs (v25's approach): the
pending sign-in store, the authorize URL and its PKCE pair, and the code exchange's answers."""

import base64
import hashlib
import json
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import redis

from app.config import get_settings
from app.services import upstream_auth
from extension_support import FakeRedis

UPSTREAM = json.loads((Path(__file__).parent / "fixtures" / "upstream_auth.json").read_text())
SECRET = "test-client-secret"


def _install_transport(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real_client_cls = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def _client_with_mock_transport(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(record)
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _client_with_mock_transport)
    return seen


def _answer(monkeypatch, response: httpx.Response | Exception) -> list[httpx.Request]:
    def handler(request):
        if isinstance(response, Exception):
            raise response
        return response

    return _install_transport(monkeypatch, handler)


def _pending(nonce="the-nonce") -> upstream_auth.PendingLogin:
    return upstream_auth.PendingLogin(
        verifier="v" * 43, nonce=nonce, next=None, redirect_uri="http://localhost:5173/login/callback", binding_hash="h"
    )


def _token_ok(**changes) -> dict:
    return {**UPSTREAM["token_ok"], "nonce": "the-nonce", **changes}


@pytest.fixture()
def store(monkeypatch) -> FakeRedis:
    fake = FakeRedis()
    monkeypatch.setattr(upstream_auth, "_redis", lambda: fake)
    return fake


class DeadRedis:
    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise redis.ConnectionError("down")

        return fail


# --- begin / take: the pending sign-in ------------------------------------------------------------


def test_begin_sends_the_browser_to_the_authorize_page_with_an_s256_challenge(store):
    url, cookie, binding = upstream_auth.begin("/share?url=x")

    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}" == get_settings().upstream_auth_base_url
    assert parts.path == "/oauth/authorize"
    query = {key: values for key, values in parse_qs(parts.query).items()}
    assert all(len(values) == 1 for values in query.values())
    query = {key: values[0] for key, values in query.items()}
    assert query["response_type"] == "code"
    assert query["client_id"] == get_settings().upstream_oauth_client_id
    assert query["redirect_uri"] == "http://localhost:5173/login/callback"
    assert query["code_challenge_method"] == "S256"
    assert len(query["state"]) >= 43 and len(query["nonce"]) >= 43 and len(binding) >= 43

    (key,) = store.values
    # Under a hash of the state, for the 10 minutes a sign-in may take.
    assert query["state"] not in key and key.startswith(upstream_auth.STATE_PREFIX)
    assert store.ttl(key) == upstream_auth.STATE_TTL_SECONDS == 600
    # Named after the state's hash, never the state itself: one cookie per sign-in.
    assert cookie == upstream_auth.binding_cookie_name(query["state"]) and cookie.startswith("SPOTDL_LOGIN_")
    assert query["state"] not in cookie
    pending = upstream_auth.take(query["state"], binding)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(pending.verifier.encode()).digest()).rstrip(b"=").decode()
    assert query["code_challenge"] == challenge and len(challenge) == 43
    assert 43 <= len(pending.verifier) <= 128
    assert pending.nonce == query["nonce"]
    assert pending.next == "/share?url=x"
    assert pending.redirect_uri == query["redirect_uri"]
    # The binding itself is never stored, only its hash; and the verifier never leaves the server.
    assert binding not in json.dumps(list(store.values.values()), default=str)
    assert pending.verifier not in url
    assert pending.bound_to(binding) and not pending.bound_to("another") and not pending.bound_to(None)


def test_a_state_works_once_and_only_for_its_own_browser(store):
    url, _, binding = upstream_auth.begin(None)
    state = parse_qs(urlsplit(url).query)["state"][0]

    # Another browser's (or no) binding spends nothing.
    assert upstream_auth.take(state, None) is None
    assert upstream_auth.take(state, "a-guessed-binding") is None
    assert len(store.values) == 1
    assert upstream_auth.take(state, binding) is not None
    assert upstream_auth.take(state, binding) is None
    assert upstream_auth.take("never-issued", binding) is None
    assert store.values == {}


def test_every_sign_in_gets_its_own_secrets(store):
    first, second = (upstream_auth.begin(None) for _ in range(2))
    assert len({first[0], second[0]}) == len({first[1], second[1]}) == len({first[2], second[2]}) == 2
    assert len(store.values) == 2


def test_the_state_store_fails_closed_on_a_redis_error(monkeypatch):
    monkeypatch.setattr(upstream_auth, "_redis", lambda: DeadRedis())

    with pytest.raises(upstream_auth.StateStoreError):
        upstream_auth.begin(None)
    with pytest.raises(upstream_auth.StateStoreError):
        upstream_auth.take("some-state", "some-binding")


def test_a_pending_sign_ins_repr_never_shows_its_secrets():
    shown = repr(upstream_auth.PendingLogin("verifier-secret", "nonce-secret", None, "http://x/login/callback", "hash-secret"))
    assert all(secret not in shown for secret in ("verifier-secret", "nonce-secret", "hash-secret"))


# --- exchange: the code for the identity --------------------------------------------------------


@pytest.mark.asyncio
async def test_the_exchange_sends_the_code_verifier_and_client_credentials(monkeypatch):
    seen = _answer(monkeypatch, httpx.Response(200, json=_token_ok()))

    result = await upstream_auth.exchange("the-code", _pending())

    assert result == upstream_auth.SignedIn("allowed@example.com", upstream_auth.Identity("someone", False))
    (request,) = seen
    assert (request.method, request.url.path) == ("POST", "/oauth/token")
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    assert parse_qs(request.content.decode()) == {
        "grant_type": ["authorization_code"],
        "code": ["the-code"],
        "redirect_uri": ["http://localhost:5173/login/callback"],
        "code_verifier": ["v" * 43],
    }
    expected = base64.b64encode(f"{get_settings().upstream_oauth_client_id}:{SECRET}".encode()).decode()
    assert request.headers["authorization"] == f"Basic {expected}"


@pytest.mark.parametrize("verified", [False, True])
@pytest.mark.asyncio
async def test_an_unverified_address_still_signs_in(monkeypatch, verified):
    """Accounts older than upstream v2.2 report `email_verified: false`: the allowlist is the gate."""
    _answer(monkeypatch, httpx.Response(200, json=_token_ok(email_verified=verified)))
    assert isinstance(await upstream_auth.exchange("c", _pending()), upstream_auth.SignedIn)


@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.asyncio
async def test_the_superuser_flag_is_read_as_given(monkeypatch, flag):
    _answer(monkeypatch, httpx.Response(200, json=_token_ok(isSuperuser=flag)))
    assert (await upstream_auth.exchange("c", _pending())).identity.is_superuser is flag


@pytest.mark.parametrize("flag", [None, "true", 1, 0, "false", [], {}])
@pytest.mark.asyncio
async def test_an_odd_superuser_flag_is_unknown(monkeypatch, flag):
    _answer(monkeypatch, httpx.Response(200, json=_token_ok(isSuperuser=flag)))
    assert (await upstream_auth.exchange("c", _pending())).identity.is_superuser is None


@pytest.mark.parametrize("username", [None, "", 7, ["x"]])
@pytest.mark.asyncio
async def test_an_odd_username_is_unknown(monkeypatch, username):
    _answer(monkeypatch, httpx.Response(200, json=_token_ok(username=username)))
    assert (await upstream_auth.exchange("c", _pending())).identity.username is None


@pytest.mark.parametrize(
    "body",
    [
        _token_ok(nonce="another-sign-ins-nonce"),
        {k: v for k, v in _token_ok().items() if k != "nonce"},
        _token_ok(email=None),
        _token_ok(email=""),
        _token_ok(email=["a@b.c"]),
        ["not", "an", "object"],
        "not json",
    ],
)
@pytest.mark.asyncio
async def test_a_200_that_isnt_this_sign_ins_identity_is_rejected(monkeypatch, body):
    response = httpx.Response(200, text=body) if isinstance(body, str) else httpx.Response(200, json=body)
    _answer(monkeypatch, response)
    assert await upstream_auth.exchange("c", _pending()) == upstream_auth.Rejected()


@pytest.mark.parametrize("answer", ["invalid_code", "code_mismatch", "invalid_request"])
@pytest.mark.asyncio
async def test_a_refused_code_is_rejected(monkeypatch, answer):
    _answer(monkeypatch, httpx.Response(400, json=UPSTREAM[answer]))
    assert await upstream_auth.exchange("c", _pending()) == upstream_auth.Rejected()


@pytest.mark.asyncio
async def test_the_pinned_account_unavailable_answer_is_account_unavailable(monkeypatch):
    assert UPSTREAM["account_unavailable"]["error_description"] == upstream_auth.ACCOUNT_UNAVAILABLE
    _answer(monkeypatch, httpx.Response(400, json=UPSTREAM["account_unavailable"]))
    assert await upstream_auth.exchange("c", _pending()) == upstream_auth.AccountUnavailable()


@pytest.mark.parametrize(
    ("response", "retry_after"),
    [
        (httpx.Response(429, json=UPSTREAM["too_many_failures"]), 840),
        (httpx.Response(429, headers={"retry-after": "30"}), 30),
        (httpx.Response(429, json={"retryAfter": "soon"}), 60),
    ],
)
@pytest.mark.asyncio
async def test_a_429_is_rate_limited_with_its_wait(monkeypatch, response, retry_after):
    _answer(monkeypatch, response)
    assert await upstream_auth.exchange("c", _pending()) == upstream_auth.RateLimited(retry_after)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json=UPSTREAM["invalid_client"]),
        httpx.Response(500),
        httpx.Response(503),
        httpx.Response(302, headers={"location": "https://vb2007.hu"}),
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
    ],
)
@pytest.mark.asyncio
async def test_wrong_client_credentials_a_5xx_or_a_transport_error_is_unavailable(monkeypatch, response):
    _answer(monkeypatch, response)
    assert await upstream_auth.exchange("c", _pending()) == upstream_auth.Unavailable()


@pytest.mark.asyncio
async def test_no_secret_code_or_verifier_reaches_a_log_line(monkeypatch, caplog):
    """Every logging path of the exchange, with the secrets in play: none of them is logged, even
    when the upstream echoes them or an exception's text carries the request."""
    caplog.set_level(logging.DEBUG)
    verifier = "verifier-secret-" + "x" * 27
    pending = upstream_auth.PendingLogin(verifier, "nonce-secret", None, "http://localhost:5173/login/callback", "h")
    answers = iter(
        [
            lambda r: httpx.Response(401, json={"echo": r.headers["authorization"]}),
            lambda r: httpx.Response(400, json={"error": r.content.decode()}),
            lambda r: httpx.Response(500, json={"echo": r.content.decode()}),
            lambda r: httpx.Response(200, json={"email": "a@b.c", "nonce": r.content.decode()}),
            lambda r: (_ for _ in ()).throw(httpx.ConnectError(f"refused, sent {r.content.decode()}")),
        ]
    )
    _install_transport(monkeypatch, lambda request: next(answers)(request))

    for _ in range(5):
        await upstream_auth.exchange("code-secret", pending)

    assert caplog.records
    for secret in (SECRET, "code-secret", verifier, "nonce-secret"):
        assert secret not in caplog.text


def test_the_binding_cookie_is_redacted_in_text_and_in_the_log_formatter():
    """The net under the sign-in's own care: `redact_text` and the JSON log formatter both drop a
    `SPOTDL_LOGIN_<state hash>` value (quoted or not), keeping the name."""
    from app.logging_config import _redact
    from app.services.redaction import redact_text

    line = 'Cookie: SPOTDL_LOGIN_0123abcd4567ef89=bind.1; x=1, set-cookie: SPOTDL_LOGIN_ffff="bind.2", sdw_ABCDEFGH_key4'
    for redacted in (redact_text(line), _redact(line)):
        assert all(secret not in redacted for secret in ("bind.1", "bind.2", "key4"))
        assert "SPOTDL_LOGIN_0123abcd4567ef89=[redacted]" in redacted
