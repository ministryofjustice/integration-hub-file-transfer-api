import json
import logging
import os
import time
from functools import lru_cache
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit
from uuid import UUID

import jwt
import msal
from cryptography.fernet import Fernet, InvalidToken


SESSION = "__Host-docs-session"
FLOW = "__Host-docs-flow"
SESSION_SECONDS = 1800
FLOW_SECONDS = 300


def _read_cookie(event, name, cipher, ttl):
    cookies = SimpleCookie()
    try:
        for header in event.get("cookies", []):
            cookies.load(header)
        if name in cookies:
            data = json.loads(cipher.decrypt(cookies[name].value.encode(), ttl=ttl))
            if data["purpose"] == name:
                return data
    except (CookieError, InvalidToken):
        pass
    return None


def _cookie(name, value, seconds):
    return f"{name}={value}; Max-Age={seconds}; Path=/; Secure; HttpOnly; SameSite=Lax"


def _seal(cipher, name, seconds, **fields):
    token = cipher.encrypt(json.dumps({"purpose": name, **fields}).encode()).decode()
    return _cookie(name, token, seconds)


def _redirect(location, *cookies):
    return {
        "statusCode": 302,
        "headers": {"location": location, "cache-control": "no-store", "referrer-policy": "no-referrer"},
        "cookies": list(cookies),
        "body": "",
    }


def _denied():
    logging.warning("Docs Entra callback denied")
    return {
        "statusCode": 403,
        "headers": {"cache-control": "no-store", "referrer-policy": "no-referrer"},
        "cookies": [_cookie(FLOW, "", 0)],
        "body": "Sign-in failed. Open /docs to try again.",
    }


@lru_cache(maxsize=1)
def _keys(authority):
    return jwt.PyJWKClient(f"{authority}/discovery/v2.0/keys", timeout=5)


def authenticate(event, path, secrets_manager):
    """Return a gateway response, or None to serve the protected resource."""
    redirect_uri = os.environ["DOCS_ENTRA_REDIRECT_URI"]
    callback = urlsplit(redirect_uri)
    if (callback.scheme != "https" or not callback.hostname or callback.username is not None
            or callback.path != "/docs" or callback.query or callback.fragment):
        raise ValueError("Invalid DOCS_ENTRA_REDIRECT_URI")
    params = event.get("queryStringParameters") or {}
    is_callback = path == callback.path and any(key in params for key in ("code", "state", "error"))
    if event["requestContext"]["domainName"] != callback.hostname:
        if is_callback:
            return _denied()
        # A host-only flow cookie must be set on the registered callback host.
        return _redirect(f"https://{callback.netloc}{path}")

    secret = json.loads(secrets_manager.get_secret_value(
        SecretId=os.environ["DOCS_ENTRA_SECRET_ID"]
    )["SecretString"])
    cipher = Fernet(secret["cookie_key"])
    if not is_callback:
        session = _read_cookie(event, SESSION, cipher, SESSION_SECONDS)
        if session and session["expires"] > time.time():
            return None
    else:
        transaction = _read_cookie(event, FLOW, cipher, FLOW_SECONDS)
        if "error" in params or not transaction or not params.get("code") or params.get("state") != transaction["flow"]["state"]:
            return _denied()

    tenant = str(UUID(os.environ["DOCS_ENTRA_TENANT_ID"]))
    client_id = str(UUID(os.environ["DOCS_ENTRA_CLIENT_ID"]))
    authority = f"https://login.microsoftonline.com/{tenant}"
    app = msal.ConfidentialClientApplication(
        client_id, authority=authority, client_credential=secret["client_secret"],
        instance_discovery=False, exclude_scopes=["offline_access"], timeout=5,
    )
    if not is_callback:
        flow = app.initiate_auth_code_flow(scopes=[], redirect_uri=redirect_uri)
        location = flow.pop("auth_uri")
        return _redirect(location, _seal(cipher, FLOW, FLOW_SECONDS, flow=flow, destination=path))

    try:
        result = app.acquire_token_by_auth_code_flow(
            transaction["flow"], {"state": params["state"], "code": params["code"]}
        )
    except (ValueError, RuntimeError):
        # MSAL's validation exceptions may include claims or nonce values.
        return _denied()
    if not result.get("id_token"):
        return _denied()
    token = result["id_token"]
    try:
        key = _keys(authority).get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=client_id,
                            issuer=f"{authority}/v2.0", options={"require": ["exp", "sub", "nonce"]})
    except jwt.PyJWKClientConnectionError:
        raise
    except jwt.PyJWTError:
        return _denied()
    roles = claims.get("roles")
    if not isinstance(roles, list) or "Internal.User" not in roles:
        return _denied()
    seconds = min(SESSION_SECONDS, int(claims["exp"] - time.time()))
    if seconds <= 0:
        return _denied()
    return _redirect(transaction["destination"], _cookie(FLOW, "", 0),
                     _seal(cipher, SESSION, seconds, expires=int(time.time()) + seconds))
