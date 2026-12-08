"""Caller allow-list on token-protected routes (validate_token)."""

import json

import pytest

PORTAL = "portal-backend@example-project.iam.gserviceaccount.com"
PORTAL_SUB = "100000000000000000001"
OTHER = "someone-else@example-project.iam.gserviceaccount.com"


@pytest.fixture
def keep_swagger_file(mocker):
    mocker.patch("research_environment_api.web.app.persist_apispec")


@pytest.fixture
def app(keep_swagger_file, app):
    return app


@pytest.fixture
def decorators():
    from research_environment_api.web import decorators

    return decorators


@pytest.fixture
def claims(mocker, decorators):
    value = {
        "aud": decorators.AUDIENCE,
        "email": PORTAL,
        "email_verified": True,
        "sub": PORTAL_SUB,
    }
    mocker.patch.object(
        decorators.id_token, "verify_oauth2_token", side_effect=lambda *a, **k: value
    )
    return value


@pytest.fixture
def settings_route(app, decorators):
    """A throwaway token-protected route, added before the first request."""

    def protected():
        return {"ok": True}, 200

    app.add_url_rule(
        "/_test/protected",
        "test_protected",
        decorators.validate_token(protected),
    )
    return "/_test/protected"


def call(client, route):
    return client.get(route, headers={"Authorization": "Bearer token"})


class TestModes:
    def test_off_by_default_lets_any_valid_token_through(
        self, client, claims, settings_route, monkeypatch
    ):
        monkeypatch.delenv("API_CALLER_ALLOWLIST_MODE", raising=False)
        monkeypatch.delenv("API_ALLOWED_CALLERS", raising=False)
        claims["email"] = OTHER
        assert call(client, settings_route).status_code == 200

    def test_enforce_allows_listed_email(
        self, client, claims, settings_route, monkeypatch
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", f" {PORTAL.upper()} ,other@x")
        assert call(client, settings_route).status_code == 200

    def test_enforce_allows_listed_subject(
        self, client, claims, settings_route, monkeypatch
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", PORTAL_SUB)
        claims["email"] = OTHER
        assert call(client, settings_route).status_code == 200

    def test_enforce_refuses_unlisted_caller(
        self, client, claims, settings_route, monkeypatch, caplog
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", PORTAL)
        claims["email"] = OTHER
        claims["sub"] = "999"
        response = call(client, settings_route)
        assert response.status_code == 403
        assert response.get_json() == {"error": "caller_not_allowed"}
        logged = [
            json.loads(r.getMessage())
            for r in caplog.records
            if "api_caller_check" in r.getMessage()
        ]
        assert logged and logged[0]["caller"] == OTHER and not logged[0]["allowed"]

    def test_enforce_ignores_unverified_email(
        self, client, claims, settings_route, monkeypatch
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", PORTAL)
        claims["email_verified"] = False
        claims["sub"] = "999"
        assert call(client, settings_route).status_code == 403

    def test_enforce_with_empty_list_fails_closed(
        self, client, claims, settings_route, monkeypatch
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
        monkeypatch.setenv("API_ALLOWED_CALLERS", "")
        assert call(client, settings_route).status_code == 403

    def test_log_mode_never_refuses_and_logs_every_decision(
        self, client, claims, settings_route, monkeypatch, caplog
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "log")
        monkeypatch.setenv("API_ALLOWED_CALLERS", PORTAL)
        assert call(client, settings_route).status_code == 200
        claims["email"] = OTHER
        claims["sub"] = "999"
        assert call(client, settings_route).status_code == 200
        decisions = [
            json.loads(r.getMessage())["allowed"]
            for r in caplog.records
            if "api_caller_check" in r.getMessage()
        ]
        assert decisions == [True, False]

    def test_unknown_mode_is_treated_as_enforce(
        self, client, claims, settings_route, monkeypatch
    ):
        monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforcing")
        monkeypatch.setenv("API_ALLOWED_CALLERS", "")
        assert call(client, settings_route).status_code == 403


class TestTokenErrors:
    def test_missing_token_is_401(self, client, settings_route):
        assert client.get(settings_route).status_code == 401

    def test_invalid_token_is_401_not_500(
        self, client, mocker, decorators, settings_route
    ):
        mocker.patch.object(
            decorators.id_token,
            "verify_oauth2_token",
            side_effect=ValueError("Token expired"),
        )
        response = call(client, settings_route)
        assert response.status_code == 401
        assert response.get_json() == {"error": "Invalid token"}


def test_health_check_needs_no_token(client, monkeypatch):
    monkeypatch.setenv("API_CALLER_ALLOWLIST_MODE", "enforce")
    monkeypatch.setenv("API_ALLOWED_CALLERS", "")
    assert client.get("/").status_code == 200
