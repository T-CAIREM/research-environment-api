import json
from os import environ
from functools import wraps

from flask import g, jsonify, request, make_response
from google.auth.transport import requests
from google.oauth2 import id_token

from research_environment_api.modules.admin_panel_management import services
from research_environment_api.modules.logger import logger

AUDIENCE = environ.get("CLOUD_RESEARCH_ENVIRONMENTS_API_URL")

CALLER_ALLOWLIST_MODE_ENV = "API_CALLER_ALLOWLIST_MODE"
ALLOWED_CALLERS_ENV = "API_ALLOWED_CALLERS"


class CallerAllowlistMode:
    OFF = "off"
    LOG = "log"
    ENFORCE = "enforce"

    ALL = (OFF, LOG, ENFORCE)


def caller_allowlist_mode() -> str:
    """Mode of the caller allow-list, read on every call so a config change needs
    no code change. Unknown values are treated as `enforce` (fail closed) and
    logged, since a typo must not silently switch the check off."""
    mode = environ.get(CALLER_ALLOWLIST_MODE_ENV, CallerAllowlistMode.OFF)
    mode = (mode or CallerAllowlistMode.OFF).strip().lower()
    if mode not in CallerAllowlistMode.ALL:
        logger.error(
            "Unknown %s value %r; treating it as 'enforce'",
            CALLER_ALLOWLIST_MODE_ENV,
            mode,
        )
        return CallerAllowlistMode.ENFORCE
    return mode


def allowed_callers() -> frozenset:
    raw = environ.get(ALLOWED_CALLERS_ENV, "")
    return frozenset(
        entry.strip().lower() for entry in raw.split(",") if entry.strip()
    )


def caller_identity(claims: dict) -> str:
    """The identity used for logging: the verified email when present, else the
    token subject."""
    if claims.get("email") and claims.get("email_verified") is True:
        return claims["email"].lower()
    return str(claims.get("sub", ""))


def caller_is_allowed(claims: dict, allowlist: frozenset) -> bool:
    """A caller matches an entry by its verified email or by its subject (the
    numeric unique id of a service account)."""
    email = claims.get("email")
    if email and claims.get("email_verified") is True and email.lower() in allowlist:
        return True
    sub = claims.get("sub")
    return bool(sub) and str(sub).lower() in allowlist


def _log_caller_decision(claims: dict, mode: str, allowed: bool):
    logger.warning(
        json.dumps(
            {
                "event": "api_caller_check",
                "mode": mode,
                "caller": caller_identity(claims),
                "sub": claims.get("sub"),
                "allowed": allowed,
                "method": request.method,
                "path": request.path,
            }
        )
    )


def validate_token(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        token = request.headers.get("Authorization")
        if not token:
            return jsonify({"error": "Missing token"}), 401

        token = token.split("Bearer ")[-1]
        try:
            result = id_token.verify_oauth2_token(
                token, requests.Request(), AUDIENCE
            )
        except ValueError:
            # Expired, malformed or wrongly signed tokens are a client error.
            return jsonify({"error": "Invalid token"}), 401

        if result["aud"] != AUDIENCE:
            return jsonify({"error": "Invalid audience"}), 401

        mode = caller_allowlist_mode()
        if mode != CallerAllowlistMode.OFF:
            allowed = caller_is_allowed(result, allowed_callers())
            # log mode records every decision (to confirm the claims before
            # enforcing); enforce mode records refusals only.
            if mode == CallerAllowlistMode.LOG or not allowed:
                _log_caller_decision(result, mode, allowed)
            if not allowed and mode == CallerAllowlistMode.ENFORCE:
                return jsonify({"error": "caller_not_allowed"}), 403

        g.caller = caller_identity(result)
        return func(*args, **kwargs)

    return wrapper


def validate_admin_page_auth(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        auth = request.authorization
        if not auth or not services.authenticate_admin(auth.username, auth.password):
            response = make_response("Could not verify your credentials for the admin area", 401)
            response.headers["WWW-Authenticate"] = 'Basic realm="Admin Panel"'
            return response
        return func(*args, **kwargs)

    return wrapper
