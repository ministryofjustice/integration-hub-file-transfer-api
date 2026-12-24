import json
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3


DYNAMODB = boto3.resource("dynamodb")

TRANSFER_STATUS_TABLE = os.environ["TRANSFER_STATUS_TABLE"]
ALLOWED_ROLES = {"FileTransfer.Upload", "FileTransfer.Status"}

LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)


def _log(level, message, **fields):
    payload = {
        "level": level,
        "message": message,
        "service": "integration-hub-api-transfer-status",
    }
    payload.update({k: v for k, v in fields.items() if v not in (None, "")})
    LOGGER.log(getattr(logging, level, logging.INFO), json.dumps(payload, default=str))


def _json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "content-type": "application/json",
            "cache-control": "no-store",
        },
        "body": json.dumps(body, default=_json_default),
    }


def _authorizer_context(event):
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    if not isinstance(claims, dict):
        return {}
    tenant = os.environ.get("ENTRA_TENANT_ID", "")
    audience = os.environ.get("ENTRA_API_AUDIENCE", "")
    if not tenant or not audience:
        return {}
    if (
        claims.get("iss") != f"https://login.microsoftonline.com/{tenant}/v2.0"
        or claims.get("tid") != tenant
        or claims.get("aud") != audience
        or claims.get("ver") != "2.0"
        or claims.get("idtyp") != "app"
        or "scp" in claims
    ):
        return {}
    roles = claims.get("roles", [])
    if isinstance(roles, str):
        try:
            roles = json.loads(roles)
        except ValueError:
            roles = [role.strip() for role in roles.strip("[]").split(",")]
    if not isinstance(roles, list) or not (ALLOWED_ROLES & set(roles)):
        return {}
    application_id = claims.get("azp")
    if not isinstance(application_id, str) or not application_id:
        return {}
    try:
        applications = json.loads(os.environ.get("ENTRA_APPLICATION_CLIENTS", "{}"))
        clients = applications.get(application_id, [])
    except (ValueError, AttributeError):
        return {}
    if (
        not isinstance(clients, list)
        or not clients
        or any(not isinstance(c, str) or not c or c == "*" or "," in c for c in clients)
    ):
        return {}
    return {
        "principalId": application_id,
        "allowedClientIds": set(clients),
    }


def _effective_status(item):
    status = item.get("status", "UPLOAD_PENDING")
    milestones = item.get("milestones") or {}
    if status == "UPLOAD_PENDING" and not milestones.get("uploadCompletedAt") and item.get("upload_expires_at"):
        try:
            expires_at = datetime.fromisoformat(item["upload_expires_at"].replace("Z", "+00:00"))
            if datetime.now(timezone.utc) >= expires_at:
                return "UPLOAD_EXPIRED"
        except ValueError:
            pass
    return status


def _serialise_status(item):
    actions = item.get("actions") or {}
    deliveries = sorted(
        actions.values(),
        key=lambda entry: entry.get("requestedAt") or entry.get("completedAt") or "",
    )
    payload = {
        "transferTicket": item["transfer_ticket"],
        "clientId": item["client_id"],
        "fileName": item.get("file_name", ""),
        "status": _effective_status(item),
        "createdAt": item.get("created_at"),
        "updatedAt": item.get("updated_at"),
        "milestones": item.get("milestones") or {},
        "deliveries": deliveries,
    }
    if item.get("upload_mode"):
        payload["uploadMode"] = item["upload_mode"]
    if item.get("declared_size_bytes") is not None:
        payload["declaredSizeBytes"] = item["declared_size_bytes"]
    if item.get("actual_size_bytes") is not None:
        payload["actualSizeBytes"] = item["actual_size_bytes"]
    if item.get("scan"):
        payload["scan"] = item["scan"]
    if item.get("failure"):
        payload["failure"] = item["failure"]
    return payload


def lambda_handler(event, _context):
    auth = _authorizer_context(event)
    if not auth:
        return _response(403, {"message": "Application is not authorised for file transfer status"})

    transfer_ticket = (event.get("pathParameters") or {}).get("transferTicket")
    if not transfer_ticket:
        return _response(400, {"message": "transferTicket path parameter is required"})

    item = DYNAMODB.Table(TRANSFER_STATUS_TABLE).get_item(
        Key={"transfer_ticket": transfer_ticket},
        ConsistentRead=True,
    ).get("Item")

    if not item or item.get("non_api"):
        return _response(404, {"message": f"Unknown transfer ticket '{transfer_ticket}'"})

    client_id = item.get("client_id", "")
    if client_id not in auth["allowedClientIds"]:
        return _response(403, {"message": f"Not authorised to access clientId '{client_id}'"})

    _log(
        "INFO",
        "Transfer status retrieved",
        transferTicket=transfer_ticket,
        clientId=client_id,
        principalId=auth["principalId"],
    )
    return _response(200, _serialise_status(item))
