"""Shared v53 test helpers: an in-memory stand-in for the rate limiter's Redis, a bearer header,
and (v75) a fake of vb2007.hu's key introspection minting `vbk_` keys."""

import secrets
import time

import httpx
import pytest

from app.services import rate_limit, upstream_auth


class FakeRedis:
    """The few commands services/rate_limit.py and (v73) the sign-in state store use, with real expiry."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.expires: dict[str, float] = {}

    def _expire_due(self, key: str) -> None:
        if key in self.expires and self.expires[key] <= time.monotonic():
            self.values.pop(key, None)
            self.expires.pop(key, None)

    def get(self, key):
        self._expire_due(key)
        value = self.values.get(key)
        return None if value is None else str(value).encode()

    def ttl(self, key):
        self._expire_due(key)
        if key not in self.values:
            return -2
        if key not in self.expires:
            return -1
        return max(0, int(round(self.expires[key] - time.monotonic())))

    def incr(self, key):
        self._expire_due(key)
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    def eval(self, script, numkeys, key):
        """v75: only the key-check limit's refund script (rate_limit._REFUND): DECR a live key > 0."""
        self._expire_due(key)
        value = int(self.values.get(key, 0))
        if value > 0:
            self.values[key] = value - 1
            return value - 1
        return value

    def exists(self, key):
        self._expire_due(key)
        return int(key in self.values)

    def expire(self, key, seconds, nx=False):
        self._expire_due(key)
        if key not in self.values or (nx and key in self.expires):
            return False
        self.expires[key] = time.monotonic() + seconds
        return True

    def set(self, key, value, ex=None):
        """v73: the sign-in state store's `SET ... EX`."""
        self.values[key] = value
        self.expires.pop(key, None)
        if ex:
            self.expires[key] = time.monotonic() + ex
        return True

    def getdel(self, key):
        value = self.get(key)
        self.delete(key)
        return value

    def delete(self, key):
        self._expire_due(key)
        existed = key in self.values
        self.values.pop(key, None)
        self.expires.pop(key, None)
        return int(existed)

    def pipeline(self):
        return _Pipeline(self)


class _Pipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.calls: list = []

    def __getattr__(self, name):
        def queue(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return self

        return queue

    def execute(self):
        return [getattr(self.redis, name)(*args, **kwargs) for name, args, kwargs in self.calls]


@pytest.fixture()
def fake_redis(monkeypatch) -> FakeRedis:
    fake = FakeRedis()
    monkeypatch.setattr(rate_limit, "_redis", lambda: fake)
    return fake


def bearer(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


class UpstreamKeys:
    """v75: vb2007.hu's `POST /oauth/introspect` (API-2's documented answers), for keys minted
    here. `offline` (or an int status) makes every check fail like an outage; `calls` counts them."""

    def __init__(self) -> None:
        self.answers: dict[str, dict] = {}
        self.calls: list[str] = []
        self.offline: bool | int = False

    def mint(self, email: str, *, username: str | None = "someone", scopes: list[str] | None = None) -> str:
        """A key of `email`'s holding spotdl's scope (or `scopes`); `[]` is a key without it, which
        the upstream answers inactive (it reports only the calling client's scopes)."""
        token = "vbk_" + secrets.token_urlsafe(32)
        scopes = [upstream_auth.key_scope()] if scopes is None else scopes
        self.answers[token] = (
            {"active": True, "sub": "6745a1f2c3d4e5f601234567", "email": email, "username": username,
             "scopes": scopes, "expiresAt": None}
            if scopes else {"active": False}
        )
        return token

    def revoke(self, token: str) -> None:
        self.answers[token] = {"active": False}

    def post(self, url, *, json=None, auth=None, timeout=None, **_):
        assert url.endswith("/oauth/introspect"), url
        self.calls.append(json["token"])
        request = httpx.Request("POST", url)
        if self.offline is True:
            raise httpx.ConnectError("upstream offline in tests", request=request)
        if self.offline:
            return httpx.Response(self.offline, json={"error": "simulated"}, request=request)
        return httpx.Response(200, json=self.answers.get(json["token"], {"active": False}), request=request)


@pytest.fixture()
def upstream_keys(monkeypatch) -> UpstreamKeys:
    fake = UpstreamKeys()
    monkeypatch.setattr(httpx, "post", fake.post)
    return fake
