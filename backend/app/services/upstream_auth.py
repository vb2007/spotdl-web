"""Sign in with vb2007.hu (v73): `vb2007.hu-api` is the identity provider, by OAuth 2.0
authorization code + PKCE (S256), as its `docs/oauth.md` ships it (API-1, vb2007.hu-api#575).

The user signs in on vb2007.hu itself, with any method it has. spotdl only ever holds:
- the pending sign-in, in Redis for 10 minutes under a hash of its `state` (`begin`/`take`):
  the PKCE verifier, the nonce, where to go after (`next`), the redirect URI it used and a hash
  of the browser binding (an httponly `SPOTDL_LOGIN_<state hash>` cookie of its own, against
  login CSRF: one per sign-in, so two tabs, or a start from another site, never unbind another);
- the one-time `code`, for the one server-to-server `POST /oauth/token` (`exchange`), which
  answers the identity. No upstream session is made, kept or ended.

Neither the client secret, the code nor the verifier is ever logged, returned or stored in
Postgres: an httpx error is logged by its type only (its text can carry the request).
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlencode

import httpx
import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from app.config import get_settings

logger = logging.getLogger(__name__)

# The SvelteKit route the upstream sends the browser back to (frontend/src/routes/login/callback).
CALLBACK_PATH = "/login/callback"
# How long a started sign-in may take, the upstream's own page included.
STATE_TTL_SECONDS = 10 * 60
STATE_PREFIX = "spotdl:login-state:"
BINDING_COOKIE_PREFIX = "SPOTDL_LOGIN_"
# `Responses.OAuth.accountUnavailable`, the one `invalid_grant` that isn't about the code itself
# (upstream v3.6.0 words it so; tests pin it).
ACCOUNT_UNAVAILABLE = "The code's account was deleted or suspended."
_TIMEOUT = 10.0
# The token endpoint's 400 `error`s (docs/oauth.md, "Token errors").
_TOKEN_ERRORS = ("invalid_request", "invalid_grant", "unsupported_grant_type")


@dataclass(frozen=True)
class PendingLogin:
    """A started sign-in, read back once by its `state`. The verifier and nonce stay out of reprs."""

    verifier: str = field(repr=False)
    nonce: str = field(repr=False)
    next: str | None
    redirect_uri: str
    binding_hash: str = field(repr=False)

    def bound_to(self, binding: str | None) -> bool:
        """Whether this browser started it: its binding cookie hashes to the stored one."""
        return binding is not None and hmac.compare_digest(_sha256(binding), self.binding_hash)


@dataclass(frozen=True)
class Identity:
    """What the token exchange told a login. `username` None: none, or not a usable string (the
    username stays as known); `is_superuser` None: not a JSON boolean, which never changes
    `is_admin` (v72's rules)."""

    username: str | None = None
    is_superuser: bool | None = None


@dataclass(frozen=True)
class SignedIn:
    email: str
    identity: Identity


@dataclass(frozen=True)
class Rejected:
    """The code didn't give an identity: unknown, expired, used, another client's, a verifier or
    redirect URI that doesn't match, or an answer that isn't one (a nonce that differs)."""


@dataclass(frozen=True)
class AccountUnavailable:
    """The code's account was suspended or deleted since it was issued."""


@dataclass(frozen=True)
class RateLimited:
    retry_after: int


@dataclass(frozen=True)
class Unavailable:
    """The upstream isn't answering, or refused spotdl's client credentials (logged)."""


ExchangeResult = SignedIn | Rejected | AccountUnavailable | RateLimited | Unavailable


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def redirect_uri(origin: str | None = None) -> str:
    """The callback, exactly as registered upstream, on `origin` when it's one of FRONTEND_ORIGINS
    (the one the browser started on: its `SPOTDL_LOGIN` cookie belongs to that host), else the
    first (production's `https://spotdl.vb2007.hu`). Not the request's Host: nginx and Vite's proxy
    rewrite it."""
    origins = [o.rstrip("/") for o in get_settings().frontend_origins]
    return (origin if origin in origins else origins[0]) + CALLBACK_PATH


# --- The pending sign-in store ------------------------------------------------------------------


class StateStoreError(Exception):
    """Redis refused. Unlike the rate limits this fails closed: no stored state, no sign-in."""


_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            get_settings().redis_url, socket_connect_timeout=1, socket_timeout=1, retry=Retry(NoBackoff(), 0)
        )
    return _client


def _state_key(state: str) -> str:
    # Hashed: the Redis keyspace never holds the state the browser's URL carries.
    return STATE_PREFIX + _sha256(state)


def begin(next_path: str | None, origin: str | None = None) -> tuple[str, str, str]:
    """Starts a sign-in: (the upstream authorize URL to send the browser to, its binding cookie's
    name and value). `next_path` is already checked (routers/auth.safe_next); `origin` is
    where the browser started (see `redirect_uri`)."""
    settings = get_settings()
    state = secrets.token_urlsafe(32)
    # 32 random bytes as base64url: 43 characters, all from the verifier's alphabet.
    verifier = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    binding = secrets.token_urlsafe(32)
    callback = redirect_uri(origin)
    value = json.dumps(
        {
            "verifier": verifier,
            "nonce": nonce,
            "next": next_path,
            "redirect_uri": callback,
            "binding_hash": _sha256(binding),
        }
    )
    try:
        _redis().set(_state_key(state), value, ex=STATE_TTL_SECONDS)
    except redis.RedisError as exc:
        raise StateStoreError from exc
    query = urlencode(
        {
            "response_type": "code",
            "client_id": settings.upstream_oauth_client_id,
            "redirect_uri": callback,
            "state": state,
            "code_challenge": _b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
            "code_challenge_method": "S256",
            "nonce": nonce,
        }
    )
    return f"{settings.upstream_auth_base_url}/oauth/authorize?{query}", binding_cookie_name(state), binding


def binding_cookie_name(state: str) -> str:
    """The cookie that binds the sign-in `state` names to its browser: named after a hash of the
    state (never the state itself), so each sign-in has its own."""
    return BINDING_COOKIE_PREFIX + _sha256(state)[:16]


def _pending(raw: bytes | str) -> PendingLogin:
    data = json.loads(raw)
    return PendingLogin(
        verifier=data["verifier"],
        nonce=data["nonce"],
        next=data["next"],
        redirect_uri=data["redirect_uri"],
        binding_hash=data["binding_hash"],
    )


def take(state: str, binding: str | None) -> PendingLogin | None:
    """The sign-in `state` names, if this browser started it (`binding`, its cookie's value): removed
    in the same step (GETDEL), so it works once. None when it expired, was used, never existed or
    is another browser's, which leaves it alone: a stray or forged callback can't spend a sign-in
    under way."""
    key = _state_key(state)
    try:
        raw = _redis().get(key)
        if raw is None or not _pending(raw).bound_to(binding):
            return None
        raw = _redis().getdel(key)
    except redis.RedisError as exc:
        raise StateStoreError from exc
    # Gone between the two reads: another callback of this browser's spent it first.
    return None if raw is None else _pending(raw)


# --- The code exchange --------------------------------------------------------------------------


def _body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _retry_after(response: httpx.Response) -> int:
    for value in (_body(response).get("retryAfter"), response.headers.get("retry-after")):
        try:
            seconds = int(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if seconds > 0:
            return seconds
    return 60


async def exchange(code: str, pending: PendingLogin) -> ExchangeResult:
    """`POST /oauth/token` with the code, the verifier and spotdl's client credentials, then the
    nonce check. `email_verified` is deliberately not a gate (accounts older than upstream v2.2
    report `false`; the allowlist is spotdl's gate)."""
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.post(
                f"{settings.upstream_auth_base_url}/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": pending.redirect_uri,
                    "code_verifier": pending.verifier,
                },
                auth=(settings.upstream_oauth_client_id, settings.upstream_oauth_client_secret.get_secret_value()),
            )
    except httpx.HTTPError as exc:
        logger.warning("Upstream token exchange failed: %s", type(exc).__name__)
        return Unavailable()

    status = response.status_code
    if status == 429:
        # Two causes look alike here: the client's own failed-exchange budget, or (after 10 refused
        # client credentials from this address) a wrong UPSTREAM_OAUTH_CLIENT_SECRET, which the
        # upstream then answers 429 for instead of 401 (review round 3).
        logger.warning(
            "Upstream token exchange rate-limited: too many failed exchanges, or refused client credentials"
            " (check UPSTREAM_OAUTH_CLIENT_ID/_SECRET)"
        )
        return RateLimited(_retry_after(response))
    if status == 401:
        logger.error("Upstream refused spotdl's client credentials: check UPSTREAM_OAUTH_CLIENT_ID/_SECRET")
        return Unavailable()
    if status == 400:
        body = _body(response)
        if body.get("error") == "invalid_grant" and body.get("error_description") == ACCOUNT_UNAVAILABLE:
            return AccountUnavailable()
        # Only a known RFC 6749 error code is logged: an echoed field could carry the request.
        error = body.get("error")
        logger.info("Upstream token exchange refused: %s", error if error in _TOKEN_ERRORS else "?")
        return Rejected()
    if status != 200:
        logger.warning("Upstream token exchange answered %s", status)
        return Unavailable()

    # An answer that parses but isn't the identity degrades like a refusal: one odd answer must
    # never 500 a login, blank a known-good name or touch `is_admin` (v72).
    body = _body(response)
    email = body.get("email")
    nonce = body.get("nonce")
    if not isinstance(email, str) or not email.strip() or not isinstance(nonce, str):
        logger.warning("Upstream token exchange answered 200 without an identity")
        return Rejected()
    if not hmac.compare_digest(nonce.encode("utf-8", "surrogatepass"), pending.nonce.encode("ascii")):
        logger.warning("Upstream token exchange answered another sign-in's nonce")
        return Rejected()
    username = body.get("username")
    is_superuser = body.get("isSuperuser")
    return SignedIn(
        email=email,
        identity=Identity(
            username=username if isinstance(username, str) and username else None,
            is_superuser=is_superuser if isinstance(is_superuser, bool) else None,
        ),
    )


# --- Account status (v74) ----------------------------------------------------------------------

# API-3's cap: 1 to 200 entries per request (vb2007.hu-api#576, `POST /oauth/accounts/status`).
STATUS_BATCH = 200
_STATUS_REASONS = {
    401: "refused spotdl's client credentials (check UPSTREAM_OAUTH_CLIENT_ID/_SECRET)",
    403: "the client isn't registered upstream with accountStatus: true",
    # Over 120 a minute for the client, or (after 10 refused credentials from this address) a
    # wrong secret, which the upstream then answers 429 for instead of 401 (as on the token call).
    429: "rate-limited (or refused client credentials)",
}


@dataclass(frozen=True)
class AccountStatus:
    """An account that exists upstream. `username`/`is_superuser` None: not a usable value, which
    never changes the row (the login's rules, `Identity`)."""

    username: str | None
    is_superuser: bool | None
    suspended: bool


@dataclass(frozen=True)
class Missing:
    """`exists: false`: no account has this address any more (deleted, or its address changed)."""


class StatusUnavailable(Exception):
    """No verdict at all: unreachable, refused, rate-limited, or not the documented answer. Its text
    is a fixed reason, never the response's."""


def _is_date_time(value: object) -> bool:
    """A suspension is a date (OpenAPI `date-time`): "false" or "0" would cut someone off."""
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _statuses(sent: list[str], body: dict) -> dict[str, AccountStatus | Missing]:
    """One entry per address sent, in order (API-3 documents it so): anything else, an entry that
    isn't for its address included, is no answer. Only an explicit `exists: false` is Missing."""
    accounts = body.get("accounts")
    if not isinstance(accounts, list) or len(accounts) != len(sent):
        raise StatusUnavailable("malformed answer")
    result: dict[str, AccountStatus | Missing] = {}
    for email, entry in zip(sent, accounts):
        if not isinstance(entry, dict) or entry.get("email") != email or not isinstance(entry.get("exists"), bool):
            raise StatusUnavailable("malformed answer")
        if not entry["exists"]:
            result[email] = Missing()
            continue
        suspended_at = entry.get("suspendedAt", "")
        if suspended_at is not None and not _is_date_time(suspended_at):
            raise StatusUnavailable("malformed answer")
        username = entry.get("username")
        is_superuser = entry.get("isSuperuser")
        result[email] = AccountStatus(
            username=username if isinstance(username, str) and username else None,
            is_superuser=is_superuser if isinstance(is_superuser, bool) else None,
            suspended=suspended_at is not None,
        )
    return result


async def account_status(emails: list[str]) -> dict[str, AccountStatus | Missing]:
    """Every address's upstream state, by API-3's client-authenticated bulk call (never an
    `admin:read` key, which can sign every private upload URL: vb2007.hu-api#536), STATUS_BATCH
    addresses a request. Raises StatusUnavailable when any request gives no verdict: a partial
    answer is no answer."""
    settings = get_settings()
    result: dict[str, AccountStatus | Missing] = {}
    if not emails:
        return result
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        for start in range(0, len(emails), STATUS_BATCH):
            batch = emails[start : start + STATUS_BATCH]
            try:
                response = await client.post(
                    f"{settings.upstream_auth_base_url}/oauth/accounts/status",
                    json={"emails": batch},
                    auth=(settings.upstream_oauth_client_id, settings.upstream_oauth_client_secret.get_secret_value()),
                )
            except Exception as exc:
                # Any failure to ask (a timeout, a bad UPSTREAM_AUTH_BASE_URL) is no verdict. By type
                # only: an httpx error's text can carry the request.
                raise StatusUnavailable(f"unreachable ({type(exc).__name__})") from None
            if response.status_code != 200:
                raise StatusUnavailable(_STATUS_REASONS.get(response.status_code, f"answered {response.status_code}"))
            result.update(_statuses(batch, _body(response)))
    return result


# --- API keys (v75) ----------------------------------------------------------------------------

# A vb2007.hu API key, as API-2's `NewApiKey` documents it. Anything else is refused here, never
# sent: an inactive check spends the client's budget (1000 per 15 minutes), so junk (an old
# `sdw_` key included) mustn't.
API_KEY_RE = re.compile(r"vbk_[\w-]{43}", re.ASCII)
KEY_CACHE_PREFIX = "spotdl:api-key:"
# API-2: "Apps may cache an answer for about a minute, so a revoked key stops working within that
# time". Inactive answers too, so one bad key costs one check a minute.
KEY_CACHE_SECONDS = 60
# Review round 1: short, since the check holds one of the threadpool's workers (shared with every
# sync route) while it waits; a stalled upstream answers no verdict quickly.
_INTROSPECT_TIMEOUT = 3.0
# Review round 3: at most this many checks wait on the upstream at once in a process, so a stalled
# upstream never fills the threadpool (40 workers, shared with every sync route, the cookie
# path included); one more answers no verdict at once.
_IN_FLIGHT = threading.BoundedSemaphore(16)
# A key active within this long counts against no address (review round 3): a known-good key
# isn't locked out once its 60 s cache entry lapses. It's still asked every time, so a revocation
# still lands within the cache's minute.
KNOWN_GOOD_PREFIX = "spotdl:api-key-good:"
KNOWN_GOOD_SECONDS = 15 * 60
_INTROSPECT_REASONS = {
    401: "refused spotdl's client credentials (check UPSTREAM_OAUTH_CLIENT_ID/_SECRET)",
    429: "rate-limited (too many inactive checks, or refused client credentials)",
}


@dataclass(frozen=True)
class KeyOwner:
    """The account an active key with spotdl's scope belongs to."""

    email: str
    username: str | None


class IntrospectUnavailable(Exception):
    """No verdict on a key: unreachable, refused, rate-limited, or not the documented answer. Its
    text is a fixed reason, never the response's (nor the key). `throttled`: the upstream answered
    `429`, so the check stays counted against its address (review round 4)."""

    def __init__(self, reason: str, *, throttled: bool = False) -> None:
        super().__init__(reason)
        self.throttled = throttled


def key_scope() -> str:
    """spotdl's app scope at the upstream: `<client id>:submit` (`spotdl:submit` in production,
    `spotdl-dev:submit` for the dev client)."""
    return f"{get_settings().upstream_oauth_client_id}:submit"


def key_id(token: str) -> str:
    """The key's name in spotdl: its SHA-256 (the cache key, the rate limit's per-key bucket)."""
    return _sha256(token)


def _key_entry(body: dict) -> dict:
    """What's cached for an answer: `{"email", "username"}` for an active key holding spotdl's
    scope, `{}` for any other verdict. Not the documented answer: IntrospectUnavailable."""
    active = body.get("active")
    if active is False:
        return {}
    email, scopes, username = body.get("email"), body.get("scopes"), body.get("username")
    if active is not True or not isinstance(email, str) or not email or not isinstance(scopes, list):
        raise IntrospectUnavailable("malformed answer")
    if key_scope() not in scopes:
        return {}
    return {"email": email, "username": username if isinstance(username, str) and username else None}


def _cache_seconds(body: dict) -> int:
    """KEY_CACHE_SECONDS, or less for an active key expiring sooner (review round 2): an expired key
    stops at its expiry, not up to a minute after."""
    try:
        expires = datetime.fromisoformat(str(body["expiresAt"]).replace("Z", "+00:00"))
        left = int((expires - datetime.now(timezone.utc)).total_seconds())
    except (KeyError, TypeError, ValueError):
        return KEY_CACHE_SECONDS
    return max(1, min(KEY_CACHE_SECONDS, left))


def _ask(token: str) -> dict:
    """One `POST /oauth/introspect`: its JSON body, or IntrospectUnavailable."""
    if not _IN_FLIGHT.acquire(blocking=False):
        raise IntrospectUnavailable("too many checks waiting on the upstream")
    try:
        settings = get_settings()
        try:
            response = httpx.post(
                f"{settings.upstream_auth_base_url}/oauth/introspect",
                json={"token": token},
                auth=(settings.upstream_oauth_client_id, settings.upstream_oauth_client_secret.get_secret_value()),
                timeout=_INTROSPECT_TIMEOUT,
            )
        except Exception as exc:
            # By type only: an httpx error's text can carry the request, the key in its body.
            raise IntrospectUnavailable(f"unreachable ({type(exc).__name__})") from None
    finally:
        _IN_FLIGHT.release()
    if response.status_code != 200:
        raise IntrospectUnavailable(
            _INTROSPECT_REASONS.get(response.status_code, f"answered {response.status_code}"),
            throttled=response.status_code == 429,
        )
    return _body(response)


def introspect(token: str, *, spend=None, refund=None) -> KeyOwner | None:
    """The account of an active key with spotdl's scope, None for any other key (malformed,
    unknown, revoked, expired, suspended, without the scope). By API-2's client-authenticated
    `POST /oauth/introspect`, cached KEY_CACHE_SECONDS under the token's hash (never the token).
    Synchronous: its caller is a sync dependency, run in the threadpool. Raises
    IntrospectUnavailable when the upstream gives no verdict; that is never cached. `spend` runs
    just before the upstream is asked (a cache miss of a well-formed key; it may raise to refuse),
    `refund` after any check that didn't end inactive: the caller's per-address limit (review
    rounds 2-3). A key active within KNOWN_GOOD_SECONDS spends nothing."""
    if not API_KEY_RE.fullmatch(token):
        return None
    cache_key = KEY_CACHE_PREFIX + key_id(token)
    try:
        cached = _redis().get(cache_key)
    except redis.RedisError:
        # Only the cache is lost: the check still asks the upstream.
        logger.warning("api key check: cache unavailable")
        cached = None
    entry = None
    if cached is not None:
        try:
            entry = json.loads(cached)
        except ValueError:
            entry = None  # not ours (or truncated): ask again
    if not isinstance(entry, dict):
        good_key = KNOWN_GOOD_PREFIX + key_id(token)
        try:
            known_good = bool(_redis().exists(good_key))
        except redis.RedisError:
            known_good = False
        spent = spend is not None and not known_good
        if spent:
            spend()
        inactive = False
        try:
            body = _ask(token)
            entry = _key_entry(body)
            inactive = not entry
        except IntrospectUnavailable as exc:
            # The upstream asking spotdl to slow down is kept like an inactive check (review round
            # 4): refunded, it would leave nothing to stop more checks once the budget is spent.
            inactive = exc.throttled
            raise
        finally:
            if spent and not inactive and refund is not None:
                refund()
        try:
            _redis().set(cache_key, json.dumps(entry), ex=_cache_seconds(body if entry else {}))
            if entry:
                _redis().set(good_key, "1", ex=KNOWN_GOOD_SECONDS)
            else:
                _redis().delete(good_key)
        except redis.RedisError:
            logger.warning("api key check: answer not cached, Redis unavailable")
    if not entry or not isinstance(entry.get("email"), str):
        return None
    return KeyOwner(email=entry["email"], username=entry.get("username"))
