"""v46: the per-user interface language and time format."""

from app.routers import auth
from app.services import upstream_auth
from login_support import start_login


def _login(client, monkeypatch, **extra):
    """v73: a sign-in whose callback body carries `extra` too."""

    async def fake_exchange(code, pending):
        return upstream_auth.SignedIn("allowed@example.com", upstream_auth.Identity())

    monkeypatch.setattr(auth.upstream_auth, "exchange", fake_exchange)
    return client.post("/api/auth/login/callback", json={"state": start_login(client), "code": "c", **extra})


def test_language_defaults_to_no_preference(authenticated_client, db_session):
    response = authenticated_client.get("/api/settings/language")

    assert response.status_code == 200
    assert response.json() == {"language": None}
    assert authenticated_client.get("/api/auth/me").json()["language"] is None


def test_update_language_persists_and_reaches_me(authenticated_client, db_session):
    updated = authenticated_client.patch("/api/settings/language", json={"language": "hu"})

    assert updated.status_code == 200
    assert updated.json() == {"language": "hu"}
    assert authenticated_client.get("/api/settings/language").json() == {"language": "hu"}
    assert authenticated_client.get("/api/auth/me").json()["language"] == "hu"

    authenticated_client.patch("/api/settings/language", json={"language": "en"})
    assert authenticated_client.get("/api/auth/me").json()["language"] == "en"


def test_language_goes_back_to_automatic(authenticated_client, db_session):
    """Owner's answer on PR #68: a saved language can be cleared, and the browser decides again."""
    authenticated_client.patch("/api/settings/language", json={"language": "hu"})
    assert authenticated_client.patch("/api/settings/language", json={"language": None}).json() == {
        "language": None
    }
    assert authenticated_client.get("/api/auth/me").json()["language"] is None


def test_me_reports_no_language_without_creating_a_settings_row(authenticated_client, db_session):
    from app.models import UserSettings

    assert authenticated_client.get("/api/auth/me").json()["language"] is None
    assert db_session.query(UserSettings).count() == 0


def test_update_language_rejects_an_unknown_language(authenticated_client, db_session):
    for bad in ("de", "HU", "", 1):
        response = authenticated_client.patch("/api/settings/language", json={"language": bad})
        assert response.status_code == 422, bad
    assert authenticated_client.patch("/api/settings/language", json={}).status_code == 422
    assert authenticated_client.get("/api/settings/language").json() == {"language": None}


def test_language_leaves_the_other_preferences_alone(authenticated_client, db_session):
    authenticated_client.patch("/api/settings/retention", json={"retention_days": 9})
    authenticated_client.patch("/api/settings/keyboard", json={"keyboard_shortcuts": False})
    authenticated_client.patch("/api/settings/language", json={"language": "hu"})

    assert authenticated_client.get("/api/settings/retention").json() == {"retention_days": 9}
    assert authenticated_client.get("/api/settings/keyboard").json() == {"keyboard_shortcuts": False}


def test_language_settings_endpoints_require_session(client):
    assert client.get("/api/settings/language").status_code == 401
    assert client.patch("/api/settings/language", json={"language": "hu"}).status_code == 401


def test_signing_in_saves_no_language(client, monkeypatch, db_session):
    """Owner's rule: the browser decides until the user picks a language on /account; signing
    in never stores one (a stray `language` in the body is ignored)."""
    from app.models import UserSettings

    assert _login(client, monkeypatch, language="hu").status_code == 200
    assert client.get("/api/auth/me").json()["language"] is None
    assert db_session.query(UserSettings).count() == 0


def test_clock_defaults_to_automatic(authenticated_client, db_session):
    assert authenticated_client.get("/api/settings/clock").json() == {"clock": None}
    assert authenticated_client.get("/api/auth/me").json()["clock"] is None


def test_update_clock_persists_reaches_me_and_resets_to_automatic(authenticated_client, db_session):
    assert authenticated_client.patch("/api/settings/clock", json={"clock": "24h"}).json() == {"clock": "24h"}
    assert authenticated_client.get("/api/auth/me").json()["clock"] == "24h"
    assert authenticated_client.patch("/api/settings/clock", json={"clock": "12h"}).json() == {"clock": "12h"}
    assert authenticated_client.get("/api/settings/clock").json() == {"clock": "12h"}
    # Back to automatic: the browser's region decides again.
    assert authenticated_client.patch("/api/settings/clock", json={"clock": None}).json() == {"clock": None}
    assert authenticated_client.get("/api/auth/me").json()["clock"] is None


def test_update_clock_rejects_unknown_values_and_an_empty_body(authenticated_client, db_session):
    for bad in ("24", "h23", "", 24, True):
        assert authenticated_client.patch("/api/settings/clock", json={"clock": bad}).status_code == 422, bad
    assert authenticated_client.patch("/api/settings/clock", json={}).status_code == 422
    assert authenticated_client.get("/api/settings/clock").json() == {"clock": None}


def test_clock_leaves_the_language_alone(authenticated_client, db_session):
    authenticated_client.patch("/api/settings/language", json={"language": "en"})
    authenticated_client.patch("/api/settings/clock", json={"clock": "24h"})
    assert authenticated_client.get("/api/settings/language").json() == {"language": "en"}


def test_clock_settings_endpoints_require_session(client):
    assert client.get("/api/settings/clock").status_code == 401
    assert client.patch("/api/settings/clock", json={"clock": "24h"}).status_code == 401
