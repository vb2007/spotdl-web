import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import ApiError
from app.models import User, UserSession
from app.services import allowlist, events, rate_limit, upstream_auth, user_settings
from app.services.sessions import SESSION_IDLE_TIMEOUT, create_session, delete_session, get_valid_session
from app.services.spotify_urls import storable
from app.services.users import get_or_create_user, normalize_email

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])

COOKIE_NAME = "SPOTDL_SESSION"
# v73: each started sign-in's cookie binding it to the browser that started it (login CSRF),
# `SPOTDL_LOGIN_<state hash>` (upstream_auth.binding_cookie_name): set by the start, checked and
# cleared by the callback, only ever sent to this router's paths.
_LOGIN_COOKIE_PATH = "/api/auth"


# v71: a fresh error per raise, never one shared instance: raising the same exception object
# chains every raising request's traceback onto it, so its frames (codes, verifiers) would stay
# in memory for the process's life (review round 3).
def _not_allowed() -> ApiError:
    """v73: an identity off the allowlist. One answer whatever the upstream said of it (how it
    signed in, its superuser flag, a verified address or not): the no-oracle rule."""
    return ApiError(403, "login_not_allowed", "This vb2007.hu account can't use spotdl")


def _login_unavailable() -> ApiError:
    """The sign-in can't go on (the upstream or the state store isn't answering)."""
    return ApiError(503, "login_unavailable", "Sign-in is unavailable; try again later")


def _no_session(db: Session, request: Request, token: str | None) -> ApiError:
    """The 401 for a cookie that names no live session. v69: `access_removed` when a removal
    ended it and the address is still off the allowlist (services/allowlist.py), so the page can
    say why; otherwise `not_authenticated`. Never to the browser extension (`X-Spotdl-Client:
    extension/...`): its cookie-then-key fallback (v53) knows only `not_authenticated` and
    `api_key_invalid`, and must try its key on a dead cookie (review round 5)."""
    from_extension = request.headers.get("x-spotdl-client", "").startswith("extension")
    if not from_extension and allowlist.session_was_revoked(db, token):
        return ApiError(401, "access_removed", "Your access was removed")
    return ApiError(401, "not_authenticated", "Not authenticated")


def current_session(request: Request, db: Session = Depends(get_db)) -> UserSession:
    token = request.cookies.get(COOKIE_NAME)
    if token is None:
        raise ApiError(401, "not_authenticated", "Not authenticated")

    # v69: no `last_seen_at` touch here: `require_session` writes and commits it in one call, once
    # the allowlist check passed, so a refused request never keeps an off-list session alive
    # (review round 7) and the session row's lock never spans two threadpool calls (round 8).
    # `logout` needs no touch; it commits its own delete.
    session = get_valid_session(db, token, touch=False)
    if session is None:
        raise _no_session(db, request, token)
    return session


def _off_the_allowlist(request: Request) -> ApiError:
    """v69: a live session whose address is off the allowlist (its row deleted outside /users,
    which ends no session): refused like a removed one, so the session can't outlive its access
    and the page's stream doesn't reconnect into it forever (live review round 2)."""
    if request.headers.get("x-spotdl-client", "").startswith("extension"):
        return ApiError(401, "not_authenticated", "Not authenticated")
    return ApiError(401, "access_removed", "Your access was removed")


def require_session(
    request: Request, session: UserSession = Depends(current_session), db: Session = Depends(get_db)
) -> User:
    """Every owner-scoped route depends on this, not `current_session` directly --
    `session.user_id` is only ever a means to reach the `User` that actually carries
    ownership and the admin flag (v17)."""
    user = db.get(User, session.user_id)
    if user is None:
        # The session outlived its user (never expected in practice -- ON DELETE CASCADE
        # isn't set up, so this would mean a row was deleted out from under a live
        # session), but "not authenticated" is the correct response either way.
        raise ApiError(401, "not_authenticated", "Not authenticated")
    if not allowlist.is_allowed(db, user.email):
        db.rollback()
        raise _off_the_allowlist(request)
    # A conditional UPDATE, not an ORM write: a removal (or a logout) that deleted the session
    # meanwhile matches no row, and that's a 401, never a StaleDataError 500 (review round 9).
    touched = db.execute(
        update(UserSession)
        .where(UserSession.id == session.id)
        .values(last_seen_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    ).rowcount
    if not touched:
        db.rollback()
        raise _no_session(db, request, request.cookies.get(COOKIE_NAME))
    db.commit()
    return user


def require_admin(user: User = Depends(require_session)) -> User:
    """v56 (A6): for an admin action whose path names no id (settings, worker controls, the
    proxy list, the library sweep). A non-admin's 403 there confirms nothing."""
    if not user.is_admin:
        raise ApiError(403, "admin_required", "Admin access required")
    return user


def require_admin_hidden(user: User = Depends(require_session)) -> User:
    """v56 (A6): for an admin route whose path names an id (a job's priority or bump, one
    proxy), and the test-alert send v36 hid, answering a non-admin exactly like a route that
    doesn't exist, so neither the route nor the id is confirmed (CLAUDE.md's v2 invariant:
    ids are never confirmed). `/api/admin/stats` has its own copy (admin.py, v44).
    Unauthenticated is still 401, from require_session."""
    if not user.is_admin:
        # Deliberately no `code` (v46): it must read exactly like an unknown route's 404.
        raise HTTPException(status_code=404, detail="Not Found")
    return user


@dataclass(frozen=True)
class ApiKeyRef:
    """v75: the vb2007.hu API key a request authenticated with. `id` is its token's SHA-256
    (`upstream_auth.key_id`), the rate limit's per-key bucket: never the token itself."""

    id: str


@dataclass
class Principal:
    """Who a `require_session_or_api_key` route is acting for, and how they got in."""

    user: User
    # Set when the request authenticated with an API key rather than the session cookie.
    api_key: ApiKeyRef | None = None


def _bearer_token(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def require_session_or_api_key(request: Request, db: Session = Depends(get_db)) -> Principal:
    """v53: the session cookie first, then `Authorization: Bearer <key>` (the browser
    extension's fallback when the cookie doesn't reach the API). Only job create,
    `GET /api/jobs/{id}` (a key: its own jobs only) and `GET /api/auth/me` depend on this. Every other route keeps `require_session` (cookie
    only), so a key can't reach it at all, and `require_admin` sits on top of that: an
    admin's key is never admin.

    v75: the key is a vb2007.hu `vbk_` key holding spotdl's app scope, checked by the upstream's
    introspection (`upstream_auth.introspect`, cached about a minute). Its account's address is
    the user, read against the allowlist on every request (never cached) before any `users` row
    is made, as a login does: an off-list key holder leaves no row. No verdict from the upstream
    is `503 upstream_unavailable`, never `api_key_invalid`."""
    token = request.cookies.get(COOKIE_NAME)
    if token is not None:
        session = get_valid_session(db, token)
        if session is not None:
            user = db.get(User, session.user_id)
            if user is not None:
                if not allowlist.is_allowed(db, user.email):
                    # The touch isn't kept: a refused request never extends an off-list session.
                    db.rollback()
                    raise _off_the_allowlist(request)
                db.commit()
                return Principal(user)

    bearer = _bearer_token(request)
    if bearer is None:
        raise _no_session(db, request, token)
    # No transaction idles across the upstream call (v31). What the cookie lookup wrote (an
    # expired session's delete) is committed here, whatever the key's answer.
    db.commit()
    # Review rounds 1-2: the checks that ask the upstream are limited per address (spent before
    # the call, refunded unless it ended inactive), so made-up keys can't spend the upstream's
    # per-client budget of inactive checks; a cached verdict never counts.
    address = rate_limit.client_address(request)
    try:
        owner = upstream_auth.introspect(
            bearer,
            spend=lambda: rate_limit.spend_key_check(address),
            refund=lambda: rate_limit.refund_key_check(address),
        )
    except upstream_auth.IntrospectUnavailable as exc:
        logger.warning("api key check: no verdict from the upstream (%s)", exc)
        raise ApiError(503, "upstream_unavailable", "vb2007.hu can't check the API key right now; try again later")
    user = None
    if owner is not None:
        email = normalize_email(owner.email)
        # Locked (FOR SHARE) until this request commits, as a login's: a removal meanwhile waits,
        # so no row is made for an address it just took off (review round 1).
        if allowlist.is_allowed(db, email, lock=True):
            user = _key_user(db, email, owner.username)
    if user is None:
        db.rollback()
        # Never echoes the key back, not even its prefix.
        raise ApiError(401, "api_key_invalid", "Invalid or revoked API key")
    db.commit()
    return Principal(user, ApiKeyRef(upstream_auth.key_id(bearer)))


def _login_user(db: Session, email: str, identity: upstream_auth.Identity) -> User:
    try:
        with db.begin_nested():
            return get_or_create_user(db, email, identity.username, identity.is_superuser)
    except IntegrityError:
        # v75 (review round 1): a key's first use made the row meanwhile; this login updates it.
        return get_or_create_user(db, email, identity.username, identity.is_superuser)


def _key_user(db: Session, email: str, username: str | None) -> User:
    """The allowed key holder's row, made on their first use (`username` from the key's account;
    the superuser flag unknown, so no admin). Not `get_or_create_user`: a key use is no login, so it
    applies none of a login's writes (the dev ADMIN_EMAIL override's demotions, an existing row's
    `last_login_at`), and v74's sync owns the rest (review round 1). A new row's `last_login_at` is
    its column's default (the column can't be empty), so /users shows the first use's time."""
    user = db.query(User).filter(User.email == email).one_or_none()
    if user is not None:
        return user
    try:
        with db.begin_nested():
            user = User(email=email, username=username or None, is_admin=False)
            db.add(user)
            db.flush()
            return user
    except IntegrityError:
        # A concurrent first use (or login) made it meanwhile.
        return db.query(User).filter(User.email == email).one()


def require_session_for_streaming(request: Request) -> User:
    """v31: root-caused a Postgres connection sitting `idle in transaction` for hours
    (docs/GOTCHAS.md's v23 entry) to `/api/stream`. Starlette doesn't tear down a
    `yield`-based dependency like `get_db` until the *whole* response completes -- for a
    `StreamingResponse` that's when the SSE connection itself closes, not when the route
    function returns. `require_session`'s shared per-request `db` (via `Depends(get_db)`)
    would therefore sit open, holding `require_session`'s own post-commit `SELECT ...
    FROM users` transaction, for as long as the browser tab stays open. This variant
    drives `get_db` (or its test override, resolved the same way FastAPI itself would)
    by hand instead of through `Depends`, so the generator's `finally: db.close()` runs
    right after the auth check -- not deferred to the end of the streamed response. Only
    `/api/stream` should use this -- every other route's response completes immediately
    after the handler returns, so `require_session` there is correctly scoped already."""
    token = request.cookies.get(COOKIE_NAME)
    if token is None:
        raise ApiError(401, "not_authenticated", "Not authenticated")

    db_factory = request.app.dependency_overrides.get(get_db, get_db)
    db_gen = db_factory()
    db = next(db_gen)
    try:
        session = get_valid_session(db, token)
        if session is None:
            raise _no_session(db, request, token)

        user = db.get(User, session.user_id)
        if user is None:
            raise ApiError(401, "not_authenticated", "Not authenticated")
        if not allowlist.is_allowed(db, user.email):
            raise _off_the_allowlist(request)
        db.commit()
        # Re-touch *after* commit, while the session is still open -- `expire_on_commit`
        # (the sessionmaker default) marks attributes stale on commit, and reading them
        # here while still attached reloads them so they survive the session closing
        # below (a detached instance raises on any access that would otherwise re-query).
        _ = (user.id, user.is_admin)
        return user
    finally:
        next(db_gen, None)


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=int(SESSION_IDLE_TIMEOUT.total_seconds()),
    )


def _cleared_login_cookie(name: str) -> str:
    """The `Set-Cookie` that removes a sign-in's binding cookie, as a header an `ApiError` can
    carry (a raised error drops whatever the route set on its injected `Response`)."""
    cleared = Response()
    cleared.delete_cookie(name, path=_LOGIN_COOKIE_PATH, secure=True, httponly=True, samesite="lax")
    return cleared.headers["set-cookie"]


async def _complete_login(db: Session, response: Response, email: str, identity: upstream_auth.Identity) -> dict:
    """The shared login tail (v71), now after the code exchange (v73). v72: `is_admin` follows
    the identity's `isSuperuser` (`get_or_create_user`)."""
    # Locked (FOR SHARE) until this login commits its session: a removal meanwhile waits for it,
    # then ends that session with the others. Off the event loop, since it may wait on a
    # removal's row lock.
    if not await run_in_threadpool(allowlist.is_allowed, db, email, lock=True):
        db.rollback()
        raise _not_allowed()
    was_admin = db.execute(select(User.is_admin).where(User.email == normalize_email(email))).scalar()
    # Off the event loop (review round 3): the insert may wait on a key's first use of the address.
    user = await run_in_threadpool(_login_user, db, email, identity)
    if not user.is_admin and not allowlist.is_allowed(db, email):
        # v72: allowed above only as the admin, and the upstream just said it no longer is (an
        # admin with no row): the demotion is kept, they're cut off as a removal would (their
        # other sessions and unstarted jobs; v75: no key to revoke), and the login is refused like an off-list one.
        await run_in_threadpool(allowlist.cut_off, db, user.id)
        raise _not_allowed()
    session = create_session(db, user.id)
    db.commit()
    if was_admin and not user.is_admin:
        # v72: their open streams close now, and each page's reconnect reloads it without the admin
        # chrome; the re-check is the safety net. Off the event loop: a stalled Redis must not
        # freeze every other request (review round 2).
        await run_in_threadpool(events.publish_control, user.id, events.CONTROL_ADMIN_LOST)
    _set_session_cookie(response, session.token)
    return {"email": user.email, "username": user.username, "is_admin": user.is_admin}


# The longest `next` kept: a v65 share's URL and text ride in it (and back out in /login's URL).
_NEXT_MAX_LENGTH = 4096


def safe_next(raw: str | None) -> str | None:
    """`frontend/src/lib/nextPath.ts`'s `safeNext`, server-side: where a sign-in may go after,
    `/share` with its query and nothing else (v65), never a link off the site. Stricter than the
    browser's (no dot segments at all): a path it refuses simply goes home."""
    if not raw or len(raw) > _NEXT_MAX_LENGTH or not storable(raw):
        return None
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in raw):
        return None
    parts = urlsplit(raw)
    if parts.scheme or parts.netloc or parts.path != "/share":
        return None
    return raw


def _to_login_page(code: str, next_path: str | None, retry_after: int | None = None) -> RedirectResponse:
    """A start that can't send the browser on: back to /login, which says why (a JSON error would
    be the whole page, the start being a top-level navigation)."""
    query = {"error": code}
    if retry_after is not None:
        query["retry_after"] = str(retry_after)
    if next_path:
        query["next"] = next_path
    return RedirectResponse(f"/login?{urlencode(query)}", status_code=302)


@router.get("/login/start")
async def login_start(request: Request, next: str | None = None) -> RedirectResponse:
    """v73: "Sign in with vb2007.hu". Keeps the sign-in's state, PKCE verifier, nonce and `next`
    (upstream_auth.begin), binds it to this browser, and sends it to the upstream's authorize page."""
    next_path = safe_next(next)
    # Only a navigation from this site, or one with no site (a bookmark, the installed app),
    # starts a sign-in: another site's link or `<img>` to here would otherwise fill this address's
    # sign-in limit and the state store (review round 2). It goes to /login, uncounted.
    if request.headers.get("sec-fetch-site") in ("cross-site", "same-site"):
        return RedirectResponse(f"/login?{urlencode({'next': next_path})}" if next_path else "/login", status_code=302)
    try:
        # Off the event loop: the Redis client is sync.
        await run_in_threadpool(rate_limit.hit_login, rate_limit.client_address(request))
    except ApiError as limited:
        return _to_login_page("rate_limited", next_path, limited.params.get("retry_after"))
    # Which of FRONTEND_ORIGINS the browser is on: its same-origin Referer (the link on /login).
    # Anything else falls back to the first (upstream_auth.redirect_uri).
    referer = urlsplit(request.headers.get("referer", ""))
    origin = f"{referer.scheme}://{referer.netloc}" if referer.scheme and referer.netloc else None
    try:
        authorize_url, cookie_name, binding = await run_in_threadpool(upstream_auth.begin, next_path, origin)
    except upstream_auth.StateStoreError:
        return _to_login_page("login_unavailable", next_path)
    response = RedirectResponse(authorize_url, status_code=302)
    response.set_cookie(
        cookie_name,
        binding,
        path=_LOGIN_COOKIE_PATH,
        httponly=True,
        secure=True,
        # Lax: the callback page posts it same-origin; it never needs to cross a site.
        samesite="lax",
        max_age=upstream_auth.STATE_TTL_SECONDS,
    )
    return response


class LoginCallbackRequest(BaseModel):
    """What the upstream sent the browser back to /login/callback with: `code` and `state`, or
    `error` (`access_denied` when the user said no) and `state`."""

    # Upstream's own caps (OAUTH_PARAM_MAX_LENGTH; a code is 43 characters), so a huge body is a
    # 422 before it's hashed (review round 2).
    state: str = Field(default="", max_length=512)
    code: str | None = Field(default=None, max_length=512)
    error: str | None = Field(default=None, max_length=64)


def _refused(pending: upstream_auth.PendingLogin, cookie: str, status: int, code: str, detail: str) -> ApiError:
    """A refusal of this browser's own sign-in: it clears that sign-in's cookie (spent either
    way) and says where it was for (`next`, a v65 share), so /login can keep it waiting."""
    params = {"next": pending.next} if pending.next else None
    return ApiError(status, code, detail, params, headers={"set-cookie": _cleared_login_cookie(cookie)})


def _login_expired() -> ApiError:
    """No sign-in of this browser's: nothing is spent or cleared (a stray or forged callback must
    not end a sign-in still under way here)."""
    return ApiError(400, "login_expired", "The sign-in expired or was already used; sign in again")


_LOGIN_FAILED = (400, "login_failed", "vb2007.hu didn't confirm the sign-in; sign in again")


@router.post("/login/callback")
async def login_callback(
    payload: LoginCallbackRequest, request: Request, response: Response, db: Session = Depends(get_db)
) -> dict:
    """v73: the upstream's answer, posted by the /login/callback page. The sign-in's state works
    once and only in the browser that started it; then the code is exchanged server-to-server
    (upstream_auth.exchange) and the shared login tail runs. Answers the session and `next`."""
    pending = None
    cookie = ""
    if payload.state and storable(payload.state):
        cookie = upstream_auth.binding_cookie_name(payload.state)
        try:
            # Spent only when this browser started it, before anything else is checked.
            pending = await run_in_threadpool(upstream_auth.take, payload.state, request.cookies.get(cookie))
        except upstream_auth.StateStoreError:
            raise _login_unavailable() from None
    if pending is None:
        # Counted against the address's login limit: a callback naming no sign-in of this
        # browser's. One that does was counted at its start (a sign-in costs one), and only it can
        # reach the upstream.
        await run_in_threadpool(rate_limit.hit_login, rate_limit.client_address(request))
        raise _login_expired()
    if payload.error is not None:
        if payload.error == "access_denied":
            raise _refused(pending, cookie, 400, "login_denied", "The sign-in was cancelled on vb2007.hu")
        raise _refused(pending, cookie, *_LOGIN_FAILED)
    if not payload.code or not storable(payload.code):
        raise _refused(pending, cookie, *_LOGIN_FAILED)

    result = await upstream_auth.exchange(payload.code, pending)
    if isinstance(result, upstream_auth.AccountUnavailable):
        raise _refused(pending, cookie, 403, "account_suspended", "This vb2007.hu account is suspended")
    if isinstance(result, upstream_auth.RateLimited):
        limited = rate_limit.rate_limited(result.retry_after)
        refused = _refused(pending, cookie, limited.status_code, limited.code, limited.detail)
        raise ApiError(
            refused.status_code,
            refused.code,
            refused.detail,
            {**limited.params, **(refused.params or {})},
            headers={**(limited.headers or {}), **(refused.headers or {})},
        )
    if isinstance(result, upstream_auth.Unavailable):
        raise _refused(pending, cookie, 503, "login_unavailable", "Sign-in is unavailable; try again later")
    if not isinstance(result, upstream_auth.SignedIn) or not storable(result.email):
        raise _refused(pending, cookie, *_LOGIN_FAILED)

    try:
        answer = await _complete_login(db, response, result.email, result.identity)
    except ApiError as refused:
        spent = _refused(pending, cookie, refused.status_code, refused.code, refused.detail)
        raise ApiError(
            refused.status_code,
            refused.code,
            refused.detail,
            {**(refused.params or {}), **(spent.params or {})},
            headers={**(refused.headers or {}), **(spent.headers or {})},
        ) from None
    response.delete_cookie(cookie, path=_LOGIN_COOKIE_PATH, secure=True, httponly=True, samesite="lax")
    return {**answer, "next": pending.next}


@router.post("/logout")
def logout(
    response: Response,
    db: Session = Depends(get_db),
    session: UserSession = Depends(current_session),
) -> dict:
    delete_session(db, session.token)
    db.commit()
    response.delete_cookie(COOKIE_NAME)
    return {"status": "ok"}


@router.get("/me")
def me(principal: Principal = Depends(require_session_or_api_key), db: Session = Depends(get_db)) -> dict:
    user = principal.user
    if principal.api_key is not None:
        # v53: a key reads who it belongs to and nothing else. `is_admin` is reported as
        # it is, but grants nothing through a key.
        return {"email": user.email, "username": user.username, "is_admin": user.is_admin}
    # v45: the keyboard-shortcut preference rides along, so the app shell knows it on every
    # route load without a second request. v46: so do the language and the clock (`null`:
    # none saved, the browser decides). v66: and the job-notifications switch.
    return {
        "email": user.email,
        "username": user.username,
        "is_admin": user.is_admin,
        "keyboard_shortcuts": user_settings.keyboard_shortcuts_enabled(db, user.id),
        "language": user_settings.language_preference(db, user.id),
        "clock": user_settings.clock_preference(db, user.id),
        "job_notifications": user_settings.job_notifications_enabled(db, user.id),
        # v75: the app scope a vb2007.hu key needs here, for /account's "create a key" link.
        "api_key_scope": upstream_auth.key_scope(),
    }
