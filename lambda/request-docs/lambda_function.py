import json
import logging
from pathlib import Path

import boto3

from entra_auth import authenticate


def _resolve_openapi_path():
    candidate_paths = [
        Path(__file__).with_name("openapi.yaml"),
        Path(__file__).resolve().parents[2] / "openapi.yaml",
    ]
    for candidate in candidate_paths:
        if candidate.exists():
            return candidate
    return candidate_paths[0]


OPENAPI_PATH = _resolve_openapi_path()
SWAGGER_PATH = Path(__file__).with_name("swagger.html")
SECRETS_MANAGER = boto3.client("secretsmanager")
LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)


def _log(level, message, **fields):
    payload = {
        "level": level,
        "message": message,
        "service": "integration-hub-api-docs",
    }
    payload.update({key: value for key, value in fields.items() if value not in (None, "")})
    LOGGER.log(getattr(logging, level, logging.INFO), json.dumps(payload, default=str))


def _response(status_code, body, content_type):
    headers = {
        "cache-control": "no-store",
        "content-type": content_type,
        "x-content-type-options": "nosniff",
    }
    return {
        "statusCode": status_code,
        "headers": headers,
        "body": body,
    }


def lambda_handler(event, _context):
    path = (event or {}).get("rawPath") or "/docs"
    request_id = (event or {}).get("requestContext", {}).get("requestId")

    if path not in ("/docs", "/docs/", "/openapi.yaml"):
        _log("WARNING", "Docs request returned not found", requestId=request_id, rawPath=path)
        return _response(404, "Not found", "text/plain; charset=utf-8")
    auth_response = authenticate(event, path, SECRETS_MANAGER)
    if auth_response is not None:
        return auth_response

    _log("INFO", "Docs request received", requestId=request_id, rawPath=path)
    if path == "/openapi.yaml":
        asset, content_type, missing = OPENAPI_PATH, "application/yaml", "OpenAPI document not available"
    else:
        asset, content_type, missing = SWAGGER_PATH, "text/html", "Swagger page not available"
    try:
        body = asset.read_text(encoding="utf-8")
    except FileNotFoundError:
        _log("ERROR", missing, requestId=request_id, rawPath=path)
        return _response(500, missing, "text/plain; charset=utf-8")
    _log("INFO", "Docs request handled", requestId=request_id, rawPath=path, statusCode=200)
    return _response(200, body, f"{content_type}; charset=utf-8")
