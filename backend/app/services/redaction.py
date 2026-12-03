"""Credentialed-URL redaction for free-form text (v31, moved here from proxies.py in v36).

Stdlib-only on purpose: app/services/alerts.py's watchdog runs in its own small process,
and importing proxies.py there would pull in spotdl/ytmusicapi (~150 MB measured) just for
one regex. `proxies.redact_text` re-exports this, so callers keep using that name.
"""

import re

# v31: broader than PROXY_URL_RE (which anchors a whole, already-known-good, IPv4-only
# proxy string) -- this scans free-form text for anything shaped like a *credentialed*
# URL, host included (a hostname, not just an IPv4 literal -- proxies.txt/manual-add
# entries are IPv4-only, but sync_from_file() doesn't enforce that, so a hostname-based
# proxy already exists as a legitimate shape elsewhere in this codebase's own tests).
# Requires an actual `user:pass@` to be present -- a bare URL with nothing to redact
# (the overwhelmingly common case: spotdl/yt-dlp errors rarely echo a proxy URL at all)
# must never be rewritten, or this would mangle harmless URLs (a YouTube watch link,
# say) that happen to appear in an error message. Used to replace download_track's old
# exact-substring guard (`if proxy_url in error_message`), which only caught a leak when
# the message embedded that literal `proxy_url` string byte-for-byte -- see
# docs/GOTCHAS.md's v30 entry for the case that guard could miss (a re-wrapped or
# differently-formatted exception).
_EMBEDDED_CREDENTIALED_URL_RE = re.compile(
    r"(https?://)[^\s:@/]+:[^\s:@/]+@([\w.-]+)(?::(\d{1,5}))?"
)
# v53: an API key (`sdw_<8-hex prefix>_<secret>`, v53 to v74, gone since v75). The prefix is kept,
# as old extension builds may still send one (it tells keys apart in a log line); the secret never
# survives.
_API_KEY_RE = re.compile(r"(sdw_[0-9A-Za-z]{8})_[A-Za-z0-9_-]+")
# v75: a vb2007.hu API key (`vbk_<43 characters>`, services/upstream_auth.py), whole: nothing of it
# is shown anywhere in spotdl. The old `sdw_` pattern stays for old extension builds still sending
# one. A partial or longer token goes too: no length is required.
_UPSTREAM_KEY_RE = re.compile(r"vbk_[A-Za-z0-9_-]+")
# v71, v73: spotdl's sign-in binding cookies (`SPOTDL_LOGIN_<state hash>`), as a `Cookie`/`Set-Cookie` header carries it (v71's
# upstream cookies went with the login proxy). No log line is known to hold one (the sign-in logs
# statuses and exception types only); this is the net in case one ever does.
_COOKIE_VALUE_RE = re.compile(r"""(SPOTDL_LOGIN(?:_[0-9a-f]+)?="?)[^;,\s"']+""")


def redact_text(text: str) -> str:
    """Redacts every credentialed-URL-shaped substring found anywhere in `text`, not
    just an exact match against one known proxy URL. Safe to call unconditionally
    (including on text with no embedded credentialed URL at all, which it returns
    unchanged) -- apply this to any exception message before it's logged or persisted
    (`tracks.last_error`, `track_attempts.error_message`), the same way `redact()`
    already applies to a proxy URL that's being logged directly and in full. v53: an API
    key's secret goes too (its display prefix stays); v75: a vb2007.hu key entirely."""

    def _sub(match: "re.Match[str]") -> str:
        scheme, host, port = match.group(1), match.group(2), match.group(3)
        return f"{scheme}{host}:{port}" if port else f"{scheme}{host}"

    return redact_secrets(_EMBEDDED_CREDENTIALED_URL_RE.sub(_sub, text))


def redact_secrets(text: str) -> str:
    """The secrets half of `redact_text`, which app/logging_config.py's formatter adds to its own
    credentialed-URL pattern: API keys (v53) and the sign-in's cookie value (v71, v73)."""
    return _COOKIE_VALUE_RE.sub(r"\1[redacted]", redact_api_keys(text))


def redact_api_keys(text: str) -> str:
    """Only the API-key half of `redact_text`: app/logging_config.py's formatter has its own
    credentialed-URL pattern and adds this one."""
    return _UPSTREAM_KEY_RE.sub("vbk_[redacted]", _API_KEY_RE.sub(r"\1_[redacted]", text))
