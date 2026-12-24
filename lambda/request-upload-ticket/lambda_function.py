import base64
import json
import logging
import math
import os
import posixpath
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


AWS_REGION = os.environ.get("AWS_REGION", "eu-west-2")

S3_CLIENT = boto3.client(
    "s3",
    region_name=AWS_REGION,
    endpoint_url=f"https://s3.{AWS_REGION}.amazonaws.com",
    config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
)
DYNAMODB = boto3.resource("dynamodb")

TRANSFER_CLIENTS_TABLE = os.environ["TRANSFER_CLIENTS_TABLE"]
MULTIPART_SESSIONS_TABLE = os.environ["MULTIPART_SESSIONS_TABLE"]
TRANSFER_STATUS_TABLE = os.environ.get("TRANSFER_STATUS_TABLE", "")
STATUS_RETENTION_DAYS = int(os.environ.get("STATUS_RETENTION_DAYS", "30"))
UPLOAD_BUCKET_NAME = os.environ["UPLOAD_BUCKET_NAME"]
UPLOAD_BUCKET_KMS_KEY_ARN = os.environ["UPLOAD_BUCKET_KMS_KEY_ARN"]
DEFAULT_EXPIRY_SECONDS = int(os.environ["PRESIGNED_URL_EXPIRY_SECONDS"])
MAX_EXPIRY_SECONDS = int(os.environ["MAX_PRESIGNED_URL_EXPIRY_SECONDS"])
SINGLE_PUT_LIMIT_BYTES = int(os.environ["SINGLE_PUT_LIMIT_BYTES"])
MULTIPART_DEFAULT_PART_SIZE_BYTES = int(os.environ["MULTIPART_DEFAULT_PART_SIZE_BYTES"])
MULTIPART_INITIAL_PRESIGN_PARTS = int(os.environ["MULTIPART_INITIAL_PRESIGN_PARTS"])
MULTIPART_MAX_PARTS = int(os.environ["MULTIPART_MAX_PARTS"])

MIN_MULTIPART_PART_SIZE_BYTES = 5 * 1024 * 1024
MULTIPART_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)


def _log(level, message, **fields):
    payload = {
        "level": level,
        "message": message,
        "service": "integration-hub-api-upload-ticket",
    }
    payload.update({key: value for key, value in fields.items() if value not in (None, "")})
    LOGGER.log(getattr(logging, level, logging.INFO), json.dumps(payload, default=str))


def _response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {
            "content-type": "application/json",
            "cache-control": "no-store",
        },
        "body": json.dumps(body),
    }


def _load_body(event):
    body = event.get("body")
    if body is None:
        return {}

    if event.get("isBase64Encoded"):
        body = json.loads(base64.b64decode(body).decode("utf-8"))
    elif isinstance(body, str):
        body = json.loads(body)

    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")

    return body


def _normalise_extension(file_name):
    suffix = Path(file_name).suffix.lower()
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ""


def _build_object_key(prefix, file_name):
    today_prefix = datetime.now(timezone.utc).strftime("%Y/%m/%d")
    generated_name = f"{uuid.uuid4()}{_normalise_extension(file_name)}"
    return posixpath.join(prefix.strip("/"), today_prefix, generated_name)


def _authorizer_context(event):
    # Trust only API Gateway's validated JWT context, never caller headers or legacy context.
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    if not isinstance(claims, dict):
        return {}
    tenant = os.environ.get("ENTRA_TENANT_ID", "")
    audience = os.environ.get("ENTRA_API_AUDIENCE", "")
    if not tenant or not audience:
        return {}
    if (claims.get("iss") != f"https://login.microsoftonline.com/{tenant}/v2.0"
            or claims.get("tid") != tenant or claims.get("aud") != audience
            or claims.get("ver") != "2.0" or claims.get("idtyp") != "app"
            or "scp" in claims):
        return {}
    roles = claims.get("roles", [])
    if isinstance(roles, str):
        # HTTP API claim values can be strings, including flattened array claims.
        try:
            roles = json.loads(roles)
        except ValueError:
            roles = roles.strip("[]").split(",")
            roles = [role.strip() for role in roles]
    if not isinstance(roles, list) or "FileTransfer.Upload" not in roles:
        return {}
    application_id = claims.get("azp")
    if not isinstance(application_id, str) or not application_id:
        return {}
    try:
        applications = json.loads(os.environ.get("ENTRA_APPLICATION_CLIENTS", "{}"))
        clients = applications.get(application_id, [])
    except (ValueError, AttributeError):
        return {}
    if (not isinstance(clients, list) or not clients
            or any(not isinstance(c, str) or not c or c == "*" or "," in c for c in clients)):
        return {}
    return {"principalId": application_id, "roleName": "FileTransfer.Upload",
            "authType": "oauth2", "allowedClientIds": ",".join(clients)}


def _principal_context(event):
    context = _authorizer_context(event)
    return {"principal_id": context.get("principalId", ""),
            "role_name": context.get("roleName", ""),
            "auth_type": context.get("authType", "")}


def _allowed_client_ids(event):
    return set(_authorizer_context(event).get("allowedClientIds", "").split(",")) - {""}


def _get_transfer_client(client_id):
    table = DYNAMODB.Table(TRANSFER_CLIENTS_TABLE)
    return table.get_item(Key={"client_id": client_id}).get("Item")


def _get_multipart_session(transfer_ticket):
    table = DYNAMODB.Table(MULTIPART_SESSIONS_TABLE)
    return table.get_item(Key={"transfer_ticket": transfer_ticket}).get("Item")


def _update_multipart_session(transfer_ticket, status, extra_attributes=None):
    table = DYNAMODB.Table(MULTIPART_SESSIONS_TABLE)
    now_iso = datetime.now(timezone.utc).isoformat()
    extra_attributes = extra_attributes or {}
    expression_names = {"#status": "status", "#updated_at": "updated_at"}
    expression_values = {
        ":status": status,
        ":updated_at": now_iso,
    }
    update_terms = ["#status = :status", "#updated_at = :updated_at"]

    for key, value in extra_attributes.items():
        name_key = f"#attr_{key}"
        value_key = f":attr_{key}"
        expression_names[name_key] = key
        expression_values[value_key] = value
        update_terms.append(f"{name_key} = {value_key}")

    table.update_item(
        Key={"transfer_ticket": transfer_ticket},
        UpdateExpression="SET " + ", ".join(update_terms),
        ExpressionAttributeNames=expression_names,
        ExpressionAttributeValues=expression_values,
        ConditionExpression="attribute_exists(transfer_ticket)",
    )


def _validate_client_access(client_id, allowed_client_ids):
    if not allowed_client_ids or ("*" not in allowed_client_ids and client_id not in allowed_client_ids):
        return _response(403, {"message": f"Not authorised to access clientId '{client_id}'"})
    return None


def _load_and_validate_client(client_id, allowed_client_ids):
    access_error = _validate_client_access(client_id, allowed_client_ids)
    if access_error:
        return None, access_error

    record = _get_transfer_client(client_id)
    if record is None:
        return None, _response(404, {"message": f"Unknown clientId '{client_id}'"})

    if not record.get("enabled", True):
        return None, _response(403, {"message": f"Client '{client_id}' is disabled"})

    return record, None


def _parse_optional_int(request, field_name):
    value = request.get(field_name)
    if value is None:
        return None, None

    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, _response(400, {"message": f"{field_name} must be an integer"})


def _resolve_expiry_seconds(request):
    try:
        requested_expiry_seconds = int(request.get("requestedExpirySeconds", DEFAULT_EXPIRY_SECONDS))
    except (TypeError, ValueError):
        return None, _response(400, {"message": "requestedExpirySeconds must be an integer"})

    return max(1, min(requested_expiry_seconds, MAX_EXPIRY_SECONDS)), None


def _validate_content_type(content_type, record):
    allowed_content_types = record.get("allowed_content_types", [])
    if not allowed_content_types:
        return None

    if not content_type:
        return _response(
            400,
            {
                "message": "contentType is required for this client",
                "allowedContentTypes": allowed_content_types,
            },
        )

    if content_type not in allowed_content_types:
        return _response(
            400,
            {
                "message": "contentType is not allowed for this client",
                "allowedContentTypes": allowed_content_types,
            },
        )

    return None


def _validate_file_size(size_bytes, max_upload_size_bytes):
    if size_bytes is None:
        return _response(400, {"message": "sizeBytes is required"})

    if size_bytes < 0:
        return _response(400, {"message": "sizeBytes must be greater than or equal to 0"})

    if max_upload_size_bytes and size_bytes > max_upload_size_bytes:
        return _response(
            400,
            {
                "message": "Requested file size exceeds the configured limit",
                "maxUploadSizeBytes": max_upload_size_bytes,
            },
        )
    return None


def _select_upload_mode(size_bytes):
    return "multipart" if size_bytes >= SINGLE_PUT_LIMIT_BYTES else "single"


def _round_up(value, increment):
    return int(math.ceil(value / increment) * increment)


def _resolve_part_size_bytes(size_bytes):
    required_part_size = max(
        MULTIPART_DEFAULT_PART_SIZE_BYTES,
        MIN_MULTIPART_PART_SIZE_BYTES,
        int(math.ceil(size_bytes / MULTIPART_MAX_PARTS)),
    )
    part_size_bytes = _round_up(required_part_size, MIN_MULTIPART_PART_SIZE_BYTES)
    total_parts = int(math.ceil(size_bytes / part_size_bytes))

    if total_parts > MULTIPART_MAX_PARTS:
        return None, _response(
            400,
            {
                "message": "Requested file size exceeds multipart part limits",
                "multipartMaxParts": MULTIPART_MAX_PARTS,
            },
        )

    return part_size_bytes, None


def _persist_initial_transfer_status(transfer_ticket, client_id, file_name, size_bytes, upload_mode, expiry_seconds):
    if not TRANSFER_STATUS_TABLE:
        return
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    upload_expires_iso = (now + timedelta(seconds=expiry_seconds)).isoformat()
    item = {
        "transfer_ticket": transfer_ticket,
        "client_id": client_id,
        "file_name": Path(file_name).name,
        "declared_size_bytes": size_bytes,
        "upload_mode": upload_mode,
        "status": "UPLOAD_PENDING",
        "status_rank": 10,
        "version": 1,
        "created_at": now_iso,
        "updated_at": now_iso,
        "upload_expires_at": upload_expires_iso,
        "milestones": {"uploadRequestedAt": now_iso},
        "actions": {},
        "expires_at_epoch": int(now.timestamp()) + STATUS_RETENTION_DAYS * 24 * 60 * 60,
    }
    DYNAMODB.Table(TRANSFER_STATUS_TABLE).put_item(Item=item)


def _record_multipart_upload_completed(transfer_ticket):
    if not TRANSFER_STATUS_TABLE:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        DYNAMODB.Table(TRANSFER_STATUS_TABLE).update_item(
            Key={"transfer_ticket": transfer_ticket},
            UpdateExpression=(
                "SET #updated_at = :updated_at, "
                "#milestones.#upload_completed_at = if_not_exists(#milestones.#upload_completed_at, :completed_at), "
                "#version = if_not_exists(#version, :zero) + :one"
            ),
            ConditionExpression="attribute_exists(transfer_ticket)",
            ExpressionAttributeNames={
                "#updated_at": "updated_at",
                "#milestones": "milestones",
                "#upload_completed_at": "uploadCompletedAt",
                "#version": "version",
            },
            ExpressionAttributeValues={
                ":updated_at": now_iso,
                ":completed_at": now_iso,
                ":zero": 0,
                ":one": 1,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def _record_multipart_upload_aborted(transfer_ticket):
    if not TRANSFER_STATUS_TABLE:
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        DYNAMODB.Table(TRANSFER_STATUS_TABLE).update_item(
            Key={"transfer_ticket": transfer_ticket},
            UpdateExpression=(
                "SET #status = :aborted, #status_rank = :rank, "
                "#updated_at = :updated_at, "
                "#milestones.#upload_aborted_at = if_not_exists(#milestones.#upload_aborted_at, :aborted_at), "
                "#version = if_not_exists(#version, :zero) + :one"
            ),
            ConditionExpression="attribute_exists(transfer_ticket) AND (#status = :pending OR #status = :aborted)",
            ExpressionAttributeNames={
                "#status": "status",
                "#status_rank": "status_rank",
                "#updated_at": "updated_at",
                "#milestones": "milestones",
                "#upload_aborted_at": "uploadAbortedAt",
                "#version": "version",
            },
            ExpressionAttributeValues={
                ":aborted": "UPLOAD_ABORTED",
                ":rank": 90,
                ":pending": "UPLOAD_PENDING",
                ":updated_at": now_iso,
                ":aborted_at": now_iso,
                ":zero": 0,
                ":one": 1,
            },
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def _generate_single_upload(record, request, expiry_seconds, size_bytes):
    file_name = request["fileName"]
    client_id = request["clientId"]
    transfer_ticket = str(uuid.uuid4())
    object_key = _build_object_key(record["key_prefix"], file_name)
    content_type = request.get("contentType")
    content_md5 = request.get("contentMd5")

    put_object_params = {
        "Bucket": UPLOAD_BUCKET_NAME,
        "Key": object_key,
        "Metadata": {
            "client-id": client_id,
            "declared-size-bytes": str(size_bytes),
            "original-file-name": Path(file_name).name,
            "transfer-ticket": transfer_ticket,
        },
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": UPLOAD_BUCKET_KMS_KEY_ARN,
    }
    required_headers = {
        "x-amz-server-side-encryption": "aws:kms",
        "x-amz-server-side-encryption-aws-kms-key-id": UPLOAD_BUCKET_KMS_KEY_ARN,
        "x-amz-meta-client-id": client_id,
        "x-amz-meta-declared-size-bytes": str(size_bytes),
        "x-amz-meta-original-file-name": Path(file_name).name,
        "x-amz-meta-transfer-ticket": transfer_ticket,
    }

    if content_type:
        put_object_params["ContentType"] = content_type
        required_headers["Content-Type"] = content_type

    if content_md5:
        put_object_params["ContentMD5"] = content_md5
        required_headers["Content-MD5"] = content_md5

    presigned_url = S3_CLIENT.generate_presigned_url(
        ClientMethod="put_object",
        Params=put_object_params,
        ExpiresIn=expiry_seconds,
        HttpMethod="PUT",
    )

    _persist_initial_transfer_status(
        transfer_ticket=transfer_ticket,
        client_id=client_id,
        file_name=file_name,
        size_bytes=int(size_bytes),
        upload_mode="single_put",
        expiry_seconds=expiry_seconds,
    )

    return _response(
        200,
        {
            "transferTicket": transfer_ticket,
            "clientId": client_id,
            "upload": {
                "method": "PUT",
                "url": presigned_url,
                "headers": required_headers,
                "expiresInSeconds": expiry_seconds,
            },
            "object": {
                "bucket": UPLOAD_BUCKET_NAME,
                "key": object_key,
            },
        },
    )


def _build_session_item(request, principal, transfer_ticket, upload_id, object_key, expiry_seconds, part_size_bytes, total_parts):
    now = datetime.now(timezone.utc)
    item = {
        "transfer_ticket": transfer_ticket,
        "status": "initiated",
        "client_id": request["clientId"],
        "file_name": Path(request["fileName"]).name,
        "bucket": UPLOAD_BUCKET_NAME,
        "object_key": object_key,
        "upload_id": upload_id,
        "principal_id": principal["principal_id"],
        "role_name": principal["role_name"],
        "auth_type": principal["auth_type"],
        "declared_size_bytes": request["sizeBytes"],
        "expires_in_seconds": expiry_seconds,
        "part_size_bytes": part_size_bytes,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
        "expires_at_epoch": int(now.timestamp()) + MULTIPART_SESSION_TTL_SECONDS,
    }

    if request.get("contentType"):
        item["content_type"] = request["contentType"]
    if total_parts is not None:
        item["total_parts"] = total_parts
    return item


def _build_multipart_part_presign(transfer_ticket, upload_id, object_key, part_number, expiry_seconds):
    presigned_url = S3_CLIENT.generate_presigned_url(
        ClientMethod="upload_part",
        Params={
            "Bucket": UPLOAD_BUCKET_NAME,
            "Key": object_key,
            "PartNumber": part_number,
            "UploadId": upload_id,
        },
        ExpiresIn=expiry_seconds,
        HttpMethod="PUT",
    )
    return {
        "partNumber": part_number,
        "method": "PUT",
        "url": presigned_url,
        "headers": {},
        "expiresInSeconds": expiry_seconds,
    }


def _persist_multipart_session(item):
    table = DYNAMODB.Table(MULTIPART_SESSIONS_TABLE)
    table.put_item(Item=item)


def _generate_initial_parts(transfer_ticket, upload_id, object_key, expiry_seconds, total_parts):
    if MULTIPART_INITIAL_PRESIGN_PARTS <= 0:
        return []

    if total_parts is None:
        upper_bound = MULTIPART_INITIAL_PRESIGN_PARTS
    else:
        upper_bound = min(total_parts, MULTIPART_INITIAL_PRESIGN_PARTS)

    return [
        _build_multipart_part_presign(transfer_ticket, upload_id, object_key, part_number, expiry_seconds)
        for part_number in range(1, upper_bound + 1)
    ]


def _generate_multipart_upload(record, request, principal, expiry_seconds, size_bytes):
    if request.get("contentMd5"):
        return _response(
            400,
            {"message": "contentMd5 is only supported for single-part uploads"},
        )

    part_size_bytes, error_response = _resolve_part_size_bytes(size_bytes)
    if error_response:
        return error_response

    total_parts = int(math.ceil(size_bytes / part_size_bytes)) if size_bytes else None
    transfer_ticket = str(uuid.uuid4())
    object_key = _build_object_key(record["key_prefix"], request["fileName"])

    create_request = {
        "Bucket": UPLOAD_BUCKET_NAME,
        "Key": object_key,
        "Metadata": {
            "client-id": request["clientId"],
            "declared-size-bytes": str(request["sizeBytes"]),
            "original-file-name": Path(request["fileName"]).name,
            "transfer-ticket": transfer_ticket,
        },
        "ServerSideEncryption": "aws:kms",
        "SSEKMSKeyId": UPLOAD_BUCKET_KMS_KEY_ARN,
    }
    if request.get("contentType"):
        create_request["ContentType"] = request["contentType"]

    multipart_response = S3_CLIENT.create_multipart_upload(**create_request)
    upload_id = multipart_response["UploadId"]

    session_item = _build_session_item(
        request=request,
        principal=principal,
        transfer_ticket=transfer_ticket,
        upload_id=upload_id,
        object_key=object_key,
        expiry_seconds=expiry_seconds,
        part_size_bytes=part_size_bytes,
        total_parts=total_parts,
    )
    _persist_multipart_session(session_item)
    _persist_initial_transfer_status(
        transfer_ticket=transfer_ticket,
        client_id=request["clientId"],
        file_name=request["fileName"],
        size_bytes=int(size_bytes),
        upload_mode="multipart",
        expiry_seconds=MULTIPART_SESSION_TTL_SECONDS,
    )

    return _response(
        200,
        {
            "transferTicket": transfer_ticket,
            "clientId": request["clientId"],
            "object": {
                "bucket": UPLOAD_BUCKET_NAME,
                "key": object_key,
            },
            "multipart": {
                "uploadId": upload_id,
                "partSizeBytes": part_size_bytes,
                "totalParts": total_parts,
                "maxParts": MULTIPART_MAX_PARTS,
                "expiresInSeconds": expiry_seconds,
                "initialParts": _generate_initial_parts(
                    transfer_ticket=transfer_ticket,
                    upload_id=upload_id,
                    object_key=object_key,
                    expiry_seconds=expiry_seconds,
                    total_parts=total_parts,
                ),
                "operations": {
                    "presignPartsPath": f"/transfer-tickets/{transfer_ticket}/parts",
                    "completePath": f"/transfer-tickets/{transfer_ticket}/complete",
                    "abortPath": f"/transfer-tickets/{transfer_ticket}",
                },
            },
        },
    )


def _normalise_part_numbers(request, session):
    part_numbers = request.get("partNumbers")
    part_number_start = request.get("partNumberStart")
    part_number_end = request.get("partNumberEnd")

    if part_numbers is not None and (part_number_start is not None or part_number_end is not None):
        return None, _response(400, {"message": "Use either partNumbers or partNumberStart/partNumberEnd"})

    if part_numbers is not None:
        if not isinstance(part_numbers, list) or not part_numbers:
            return None, _response(400, {"message": "partNumbers must be a non-empty array"})
        values = part_numbers
    else:
        if part_number_start is None or part_number_end is None:
            return None, _response(400, {"message": "Provide partNumbers or both partNumberStart and partNumberEnd"})
        try:
            start_value = int(part_number_start)
            end_value = int(part_number_end)
        except (TypeError, ValueError):
            return None, _response(400, {"message": "partNumberStart and partNumberEnd must be integers"})
        if start_value > end_value:
            return None, _response(400, {"message": "partNumberStart must be less than or equal to partNumberEnd"})
        values = list(range(start_value, end_value + 1))

    try:
        normalised = sorted({int(value) for value in values})
    except (TypeError, ValueError):
        return None, _response(400, {"message": "Part numbers must be integers"})

    if not normalised:
        return None, _response(400, {"message": "At least one part number is required"})

    if any(part_number < 1 or part_number > MULTIPART_MAX_PARTS for part_number in normalised):
        return None, _response(
            400,
            {"message": f"Part numbers must be between 1 and {MULTIPART_MAX_PARTS}"},
        )

    total_parts = session.get("total_parts")
    if total_parts is not None and any(part_number > int(total_parts) for part_number in normalised):
        return None, _response(
            400,
            {
                "message": "Requested part number exceeds the number of parts for this upload",
                "totalParts": int(total_parts),
            },
        )

    return normalised, None


def _load_active_session(transfer_ticket, allowed_client_ids, allowed_terminal_status=None):
    session = _get_multipart_session(transfer_ticket)
    if session is None:
        return None, _response(404, {"message": f"Unknown transfer ticket '{transfer_ticket}'"})

    expires_at_epoch = session.get("expires_at_epoch")
    if expires_at_epoch is not None and int(expires_at_epoch) <= int(datetime.now(timezone.utc).timestamp()):
        return None, _response(409, {"message": f"Transfer ticket '{transfer_ticket}' has expired"})

    access_error = _validate_client_access(session["client_id"], allowed_client_ids)
    if access_error:
        return None, access_error

    status = session.get("status")
    if status != "initiated" and (allowed_terminal_status is None or status != allowed_terminal_status):
        return None, _response(
            409,
            {
                "message": f"Transfer ticket '{transfer_ticket}' is not active",
                "status": status,
            },
        )

    return session, None


def _handle_create_transfer_ticket(event):
    try:
        request = _load_body(event)
    except (ValueError, json.JSONDecodeError) as exc:
        return _response(400, {"message": str(exc)})

    client_id = request.get("clientId")
    file_name = request.get("fileName")
    if not client_id or not file_name:
        return _response(400, {"message": "clientId and fileName are required"})

    allowed_client_ids = _allowed_client_ids(event)
    record, error_response = _load_and_validate_client(client_id, allowed_client_ids)
    if error_response:
        return error_response

    content_type = request.get("contentType")
    error_response = _validate_content_type(content_type, record)
    if error_response:
        return error_response

    size_bytes, error_response = _parse_optional_int(request, "sizeBytes")
    if error_response:
        return error_response

    max_upload_size_bytes = int(record.get("max_upload_size_bytes") or 0)
    error_response = _validate_file_size(size_bytes, max_upload_size_bytes)
    if error_response:
        return error_response

    upload_mode = _select_upload_mode(size_bytes)

    expiry_seconds, error_response = _resolve_expiry_seconds(request)
    if error_response:
        return error_response

    if upload_mode == "multipart":
        return _generate_multipart_upload(
            record=record,
            request=request,
            principal=_principal_context(event),
            expiry_seconds=expiry_seconds,
            size_bytes=size_bytes,
        )

    return _generate_single_upload(
        record=record,
        request=request,
        expiry_seconds=expiry_seconds,
        size_bytes=size_bytes,
    )


def _handle_presign_parts(event):
    transfer_ticket = (event.get("pathParameters") or {}).get("transferTicket")
    if not transfer_ticket:
        return _response(400, {"message": "transferTicket path parameter is required"})

    try:
        request = _load_body(event)
    except (ValueError, json.JSONDecodeError) as exc:
        return _response(400, {"message": str(exc)})

    session, error_response = _load_active_session(transfer_ticket, _allowed_client_ids(event))
    if error_response:
        return error_response

    part_numbers, error_response = _normalise_part_numbers(request, session)
    if error_response:
        return error_response

    parts = [
        _build_multipart_part_presign(
            transfer_ticket=transfer_ticket,
            upload_id=session["upload_id"],
            object_key=session["object_key"],
            part_number=part_number,
            expiry_seconds=int(session["expires_in_seconds"]),
        )
        for part_number in part_numbers
    ]

    return _response(
        200,
        {
            "transferTicket": transfer_ticket,
            "clientId": session["client_id"],
            "uploadId": session["upload_id"],
            "parts": parts,
        },
    )


def _handle_complete_multipart(event):
    transfer_ticket = (event.get("pathParameters") or {}).get("transferTicket")
    if not transfer_ticket:
        return _response(400, {"message": "transferTicket path parameter is required"})

    try:
        request = _load_body(event)
    except (ValueError, json.JSONDecodeError) as exc:
        return _response(400, {"message": str(exc)})

    session, error_response = _load_active_session(
        transfer_ticket,
        _allowed_client_ids(event),
        allowed_terminal_status="completed",
    )
    if error_response:
        return error_response

    if session.get("status") == "completed":
        _record_multipart_upload_completed(transfer_ticket)
        result = {}
        if session.get("completed_etag"):
            result["eTag"] = session["completed_etag"]
        return _response(
            200,
            {
                "transferTicket": transfer_ticket,
                "clientId": session["client_id"],
                "status": "completed",
                "object": {
                    "bucket": session["bucket"],
                    "key": session["object_key"],
                },
                "result": result,
            },
        )

    parts = request.get("parts")
    if not isinstance(parts, list) or not parts:
        return _response(400, {"message": "parts must be a non-empty array"})

    normalised_parts = []
    try:
        for entry in parts:
            part_number = entry["partNumber"]
            etag = entry["eTag"]
            if type(part_number) is not int:
                raise ValueError("partNumber must be an integer")
            if not isinstance(etag, str) or not etag.strip():
                raise ValueError("eTag must be a non-empty string returned by S3")
            etag = etag.strip()
            normalised_parts.append({"PartNumber": part_number, "ETag": etag})
    except (KeyError, TypeError, ValueError) as exc:
        return _response(400, {"message": f"Invalid multipart completion payload: {exc}"})

    normalised_parts.sort(key=lambda item: item["PartNumber"])
    if len({item["PartNumber"] for item in normalised_parts}) != len(normalised_parts):
        return _response(400, {"message": "Duplicate partNumber values are not allowed"})

    total_parts = session.get("total_parts")
    if total_parts is not None and any(item["PartNumber"] > int(total_parts) for item in normalised_parts):
        return _response(
            400,
            {"message": "Requested part number exceeds the number of parts for this upload", "totalParts": int(total_parts)},
        )

    if any(item["PartNumber"] < 1 or item["PartNumber"] > MULTIPART_MAX_PARTS for item in normalised_parts):
        return _response(400, {"message": f"partNumber must be between 1 and {MULTIPART_MAX_PARTS}"})
    try:
        complete_response = S3_CLIENT.complete_multipart_upload(
            Bucket=session["bucket"],
            Key=session["object_key"],
            UploadId=session["upload_id"],
            MultipartUpload={"Parts": normalised_parts},
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        errors = {
            "InvalidPart": (400, "One or more parts were not uploaded or their ETags do not match. Use the ETag returned by each S3 part PUT."),
            "InvalidPartOrder": (400, "Multipart parts are not in a valid order."),
            "EntityTooSmall": (400, "Every part except the last must be at least 5 MiB."),
            "InvalidRequest": (400, "S3 rejected the multipart completion request. Check the uploaded parts and completion payload."),
            "NoSuchUpload": (404, "The multipart upload no longer exists. It may have been completed, aborted or expired."),
        }
        if code not in errors:
            raise
        status, message = errors[code]
        return _response(status, {"message": message, "code": code})


    _update_multipart_session(
        transfer_ticket,
        "completed",
        {
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "completed_etag": complete_response.get("ETag", ""),
        },
    )
    _record_multipart_upload_completed(transfer_ticket)

    return _response(
        200,
        {
            "transferTicket": transfer_ticket,
            "clientId": session["client_id"],
            "status": "completed",
            "object": {
                "bucket": session["bucket"],
                "key": session["object_key"],
            },
            "result": {
                "eTag": complete_response.get("ETag"),
                "location": complete_response.get("Location"),
                "partCount": len(normalised_parts),
            },
        },
    )


def _handle_abort_multipart(event):
    transfer_ticket = (event.get("pathParameters") or {}).get("transferTicket")
    if not transfer_ticket:
        return _response(400, {"message": "transferTicket path parameter is required"})

    session, error_response = _load_active_session(
        transfer_ticket,
        _allowed_client_ids(event),
        allowed_terminal_status="aborted",
    )
    if error_response:
        return error_response

    if session.get("status") == "aborted":
        _record_multipart_upload_aborted(transfer_ticket)
        return _response(
            200,
            {
                "transferTicket": transfer_ticket,
                "clientId": session["client_id"],
                "status": "aborted",
            },
        )

    S3_CLIENT.abort_multipart_upload(
        Bucket=session["bucket"],
        Key=session["object_key"],
        UploadId=session["upload_id"],
    )

    _update_multipart_session(
        transfer_ticket,
        "aborted",
        {"aborted_at": datetime.now(timezone.utc).isoformat()},
    )
    _record_multipart_upload_aborted(transfer_ticket)

    return _response(
        200,
        {
            "transferTicket": transfer_ticket,
            "clientId": session["client_id"],
            "status": "aborted",
        },
    )


def lambda_handler(event, _context):
    if not _authorizer_context(event):
        return _response(403, {"message": "Application is not authorised for file transfer"})
    route_key = event.get("routeKey")
    request_id = event.get("requestContext", {}).get("requestId")
    principal = _principal_context(event)

    _log(
        "INFO",
        "API request received",
        routeKey=route_key,
        requestId=request_id,
        principalId=principal.get("principal_id"),
        authType=principal.get("auth_type"),
    )

    try:
        if route_key == "POST /transfer-tickets":
            response = _handle_create_transfer_ticket(event)
        elif route_key == "POST /transfer-tickets/{transferTicket}/parts":
            response = _handle_presign_parts(event)
        elif route_key == "POST /transfer-tickets/{transferTicket}/complete":
            response = _handle_complete_multipart(event)
        elif route_key == "DELETE /transfer-tickets/{transferTicket}":
            response = _handle_abort_multipart(event)
        else:
            response = _response(404, {"message": f"Unsupported route '{route_key}'"})

        _log(
            "INFO",
            "API request handled",
            routeKey=route_key,
            requestId=request_id,
            statusCode=response.get("statusCode"),
        )
        return response
    except Exception as exc:
        _log(
            "ERROR",
            "Unhandled exception while handling API request",
            routeKey=route_key,
            requestId=request_id,
            error=str(exc),
        )
        raise
