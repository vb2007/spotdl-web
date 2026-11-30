"""v73: signing a test client in through the real `/api/auth/login/start` and `/callback`, with the
upstream's token exchange faked (conftest's `_login`, and the tests of the sign-in itself)."""

from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient

from app.routers import auth as auth_router
from app.services import upstream_auth


def start_login(client: TestClient, next_path: str | None = None) -> str:
    """v73: `GET /api/auth/login/start` (its `SPOTDL_LOGIN_<state hash>` cookie lands in the
    client's jar); returns the state it sent the browser to the upstream with."""
    params = {"next": next_path} if next_path is not None else None
    started = client.get("/api/auth/login/start", params=params, follow_redirects=False)
    assert started.status_code == 302, started.text
    return parse_qs(urlsplit(started.headers["location"]).query)["state"][0]


def stored(state: str) -> upstream_auth.PendingLogin | None:
    """What the state store holds for `state`, read without spending it or checking a binding."""
    raw = upstream_auth._redis().get(upstream_auth._state_key(state))
    return None if raw is None else upstream_auth._pending(raw)


def binding(client: TestClient, state: str) -> str | None:
    """The client's binding cookie for the sign-in `state` names."""
    return client.cookies.get(upstream_auth.binding_cookie_name(state))


def sign_in_as(
    client: TestClient,
    monkeypatch,
    email: str,
    *,
    username: str | None = None,
    is_superuser: bool | None = None,
    next_path: str | None = None,
):
    """v73: a whole sign-in through the real start and callback, the upstream's token exchange
    faked to answer `email`'s identity. Returns the callback's response."""

    async def fake_exchange(code: str, pending):
        return upstream_auth.SignedIn(email, upstream_auth.Identity(username, is_superuser))

    monkeypatch.setattr(auth_router.upstream_auth, "exchange", fake_exchange)
    state = start_login(client, next_path)
    return client.post("/api/auth/login/callback", json={"state": state, "code": "test-code"})
