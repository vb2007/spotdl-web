"""Redis-backed fixed-window rate limits (v53): sign-ins per client address (v73: every start of
"Sign in with vb2007.hu", and every callback naming no started sign-in), job creates per user and
per API key, and (v65) short link resolves per user.

A window starts at a bucket's first counted event and lasts its `window` seconds (INCR, then
EXPIRE NX), so `Retry-After` is the bucket's remaining TTL. Limits are best effort: a Redis
outage lets the request through (logged), since locking every user out of login because
Redis is down would be worse than an unthrottled minute.

The limits are settings (`app/config.py`, all optional): LOGIN_RATE_LIMIT_FAILURES (times
ADDRESS_LIMIT_FACTOR) per LOGIN_RATE_LIMIT_WINDOW_SECONDS, and JOB_CREATE_RATE_LIMIT per
JOB_CREATE_RATE_LIMIT_WINDOW_SECONDS. A limit of 0 turns that limiter off.
"""

import hashlib
import ipaddress
import logging
import uuid

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry
from fastapi import Request

from app.config import get_settings
from app.errors import ApiError

logger = logging.getLogger(__name__)

KEY_PREFIX = "spotdl:ratelimit:"

_client: redis.Redis | None = None


def _redis() -> redis.Redis:
    global _client
    if _client is None:
        # Short timeouts: a limiter that waits on a dead Redis would stall the login it guards.
        # No retries either: redis-py's default retries a dead connection with backoff for
        # several seconds before the error that lets the request through.
        _client = redis.Redis.from_url(
            get_settings().redis_url,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
        )
    return _client


def rate_limited(retry_after: int, code: str = "rate_limited") -> ApiError:
    """The 429 every limit answers, and (v71) the upstream's own on a sign-in. v75: the key-check
    limit answers `key_checks_limited`, so the extension doesn't call it too many submissions."""
    retry_after = max(1, retry_after)
    return ApiError(
        429,
        code,
        "Too many requests; try again later",
        {"retry_after": retry_after},
        headers={"Retry-After": str(retry_after)},
    )


def _count(bucket: str, window: int) -> int:
    """Counts one event; returns the bucket's count including it."""
    pipe = _redis().pipeline()
    pipe.incr(bucket)
    pipe.expire(bucket, window, nx=True)
    count, _ = pipe.execute()
    return int(count)


def _bucket_address(address: str) -> str:
    """The address a login bucket keys on: an IPv6 address by its /64 (one host usually holds
    a whole /64 and could rotate through it), anything else as it is."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def client_address(request: Request) -> str:
    """The caller's address. Production reaches the API through Cloudflare's tunnel and the
    `web` container's nginx, so the peer is nginx: Cloudflare's `CF-Connecting-IP` names the
    real client (Cloudflare sets it on every request; the tunnel is the only way in), then
    nginx's `X-Real-IP`, then the peer itself (local dev without either)."""
    for header in ("cf-connecting-ip", "x-real-ip"):
        value = request.headers.get(header, "").strip()
        if value:
            return value
    return request.client.host if request.client else "unknown"


# The per-address limit, as a multiple of LOGIN_RATE_LIMIT_FAILURES: a household shares an
# address, and v53 set it this loose for any email.
ADDRESS_LIMIT_FACTOR = 5


def _address_bucket(address: str) -> str:
    digest = hashlib.sha256(_bucket_address(address).encode("utf-8", "surrogatepass")).hexdigest()
    return f"{KEY_PREFIX}login-address:{digest}"


def hit_login(address: str) -> None:
    """v73: counts one sign-in request for the client address (a start, or a callback naming no
    sign-in this browser started: routers/auth.py), and raises 429 `rate_limited` once the window
    holds more than LOGIN_RATE_LIMIT_FAILURES times ADDRESS_LIMIT_FACTOR of them. A success counts
    too: the password is the upstream's to limit now, and this only bounds what one address makes
    spotdl store and ask of the upstream. A Redis error lets the request through (fail open,
    logged)."""
    settings = get_settings()
    limit = settings.login_rate_limit_failures
    if limit <= 0:
        return
    bucket = _address_bucket(address)
    try:
        if _count(bucket, settings.login_rate_limit_window_seconds) <= limit * ADDRESS_LIMIT_FACTOR:
            return
        ttl = _redis().ttl(bucket)
    except redis.RedisError:
        logger.warning("rate_limit: sign-in not counted, Redis unavailable")
        return
    raise rate_limited(ttl if ttl > 0 else 1)


def _key_check_bucket(address: str) -> str:
    digest = hashlib.sha256(_bucket_address(address).encode("utf-8", "surrogatepass")).hexdigest()
    return f"{KEY_PREFIX}key-check:{digest}"


def spend_key_check(address: str) -> None:
    """v75 (review rounds 1-2): counts one key check that is about to ask the upstream (a cache
    miss of a well-formed `vbk_` key) for the client address, before it's asked, and raises 429
    `key_checks_limited` once the window holds more than the sign-in limit allows an address
    (LOGIN_RATE_LIMIT_FAILURES times ADDRESS_LIMIT_FACTOR per LOGIN_RATE_LIMIT_WINDOW_SECONDS; 0
    turns this off too). Each made-up key is a miss the upstream answers inactive, and its budget
    of inactive checks is per client (1000 per 15 minutes), shared by every user. Counted first, so
    a burst can't pass before any of it is counted; `refund_key_check` takes back every check that
    didn't end inactive (an active key, or no verdict: an outage never turns into a 429 later), so
    what stays counted is inactive answers plus checks in flight. A cached verdict, a key that was
    active within KNOWN_GOOD_SECONDS (upstream_auth) and a token not shaped like a key don't count.
    Fail open on a Redis error, as the other limits."""
    settings = get_settings()
    limit = settings.login_rate_limit_failures
    if limit <= 0:
        return
    bucket = _key_check_bucket(address)
    try:
        if _count(bucket, settings.login_rate_limit_window_seconds) <= limit * ADDRESS_LIMIT_FACTOR:
            return
        ttl = _redis().ttl(bucket)
    except redis.RedisError:
        logger.warning("rate_limit: key check not counted, Redis unavailable")
        return
    raise rate_limited(ttl if ttl > 0 else 1, "key_checks_limited")


# Decrements only a live bucket above zero (review round 3): a refund landing after the window
# ended would otherwise create the key at -1 with no expiry, and the next window start below zero.
_REFUND = "local v = tonumber(redis.call('GET', KEYS[1]) or '0') if v > 0 then return redis.call('DECR', KEYS[1]) end return v"


def refund_key_check(address: str) -> None:
    """v75: a check spent by `spend_key_check` that didn't end inactive, given back."""
    if get_settings().login_rate_limit_failures <= 0:
        return
    try:
        _redis().eval(_REFUND, 1, _key_check_bucket(address))
    except redis.RedisError:
        logger.warning("rate_limit: key check not refunded, Redis unavailable")


def hit_job_create(user_id: uuid.UUID, api_key_id: str | None) -> None:
    """Counts one job create against the user and, for a key-authenticated request, the key
    too; raises 429 `rate_limited` when either is over JOB_CREATE_RATE_LIMIT in its window. A
    refused create counts as well (its window still ends when it would have). With one limit for
    both, the key's bucket only ever trips first when the user's window has just rolled over:
    it's there so a key keeps its own count if the limits ever differ."""
    settings = get_settings()
    limit = settings.job_create_rate_limit
    if limit <= 0:
        return
    window = settings.job_create_rate_limit_window_seconds
    buckets = [f"{KEY_PREFIX}create:user:{user_id}"]
    if api_key_id is not None:
        buckets.append(f"{KEY_PREFIX}create:key:{api_key_id}")
    try:
        retry_after = None
        for bucket in buckets:
            if _count(bucket, window) > limit:
                ttl = _redis().ttl(bucket)
                retry_after = max(retry_after or 0, ttl if ttl > 0 else 1)
    except redis.RedisError:
        logger.warning("rate_limit: job create not counted, Redis unavailable")
        return
    if retry_after is not None:
        raise rate_limited(retry_after)


def hit_link_resolve(user_id: uuid.UUID) -> None:
    """v65: counts one short link resolve (`/api/links/resolve`) against the user, by the job
    create limit and window but in a bucket of its own, so a share's resolve and its create
    don't share one count. Raises 429 `rate_limited` over it."""
    settings = get_settings()
    limit = settings.job_create_rate_limit
    if limit <= 0:
        return
    bucket = f"{KEY_PREFIX}resolve:user:{user_id}"
    try:
        if _count(bucket, settings.job_create_rate_limit_window_seconds) <= limit:
            return
        ttl = _redis().ttl(bucket)
    except redis.RedisError:
        logger.warning("rate_limit: link resolve not counted, Redis unavailable")
        return
    raise rate_limited(ttl if ttl > 0 else 1)
