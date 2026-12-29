import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError


DYNAMODB = boto3.resource("dynamodb")

TRANSFER_STATUS_TABLE = os.environ["TRANSFER_STATUS_TABLE"]
STATUS_RETENTION_DAYS = int(os.environ.get("STATUS_RETENTION_DAYS", "30"))
MAX_OPTIMISTIC_LOCK_RETRIES = 5

EVENT_SOURCE = "uk.gov.justice.service.managed-file-transfer"
FILE_ID_INDEX = "file_id-index"
NON_API_TICKET_PREFIX = "non-api#"

TERMINAL_NON_DELIVERY_STATUSES = {
    "QUARANTINED",
    "INVESTIGATION_REQUIRED",
    "UPLOAD_ABORTED",
}

STATUS_RANKS = {
    "UPLOAD_PENDING": 10,
    "RECEIVED": 20,
    "SCANNING": 30,
    "CLEAN": 40,
    "DELIVERY_IN_PROGRESS": 50,
    "READY_FOR_PICKUP": 65,
    "DELIVERED": 70,
    "DELIVERY_FAILED": 80,
    "INVESTIGATION_REQUIRED": 85,
    "UPLOAD_ABORTED": 90,
    "QUARANTINED": 90,
}

PICKUP_ACTION_NAMES = {
    "push-to-s3-with-hosted-pickup",
    "pull-from-presigned-url",
    "notification",
}

LOGGER = logging.getLogger()
LOGGER.setLevel(logging.INFO)


def _log(level, message, **fields):
    payload = {
        "level": level,
        "message": message,
        "service": "integration-hub-api-status-projector",
    }
    payload.update({k: v for k, v in fields.items() if v not in (None, "")})
    LOGGER.log(getattr(logging, level, logging.INFO), json.dumps(payload, default=str))


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _advance_status(item, new_status):
    current_rank = int(item.get("status_rank", 0))
    new_rank = STATUS_RANKS[new_status]
    if new_rank > current_rank:
        item["status"] = new_status
        item["status_rank"] = new_rank


def _recompute_delivery_status(item, milestones, actions):
    if not actions or item.get("status") in TERMINAL_NON_DELIVERY_STATUSES:
        return

    statuses = [entry.get("status") for entry in actions.values()]
    if "failed" in statuses:
        _advance_status(item, "DELIVERY_FAILED")
        failed_entry = next(entry for entry in actions.values() if entry.get("status") == "failed")
        item.setdefault(
            "failure",
            {
                "code": failed_entry.get("failureCode", "DELIVERY_FAILED"),
                "summary": "One or more downstream delivery actions failed.",
            },
        )
    elif all(status == "succeeded" for status in statuses):
        item.pop("failure", None)
        for entry in actions.values():
            entry.pop("failureCode", None)
            entry.pop("retryable", None)
        all_pickup = all(entry.get("actionName") in PICKUP_ACTION_NAMES for entry in actions.values())
        completed_times = [entry["completedAt"] for entry in actions.values() if entry.get("completedAt")]
        latest_completed = max(completed_times, key=_parse_iso) if completed_times else None
        if all_pickup:
            item["status"] = "READY_FOR_PICKUP"
            item["status_rank"] = STATUS_RANKS["READY_FOR_PICKUP"]
            milestones.pop("completedAt", None)
            if latest_completed:
                milestones["readyForPickupAt"] = latest_completed
        else:
            item["status"] = "DELIVERED"
            item["status_rank"] = STATUS_RANKS["DELIVERED"]
            milestones.pop("readyForPickupAt", None)
            if latest_completed:
                milestones["completedAt"] = latest_completed
    else:
        # An additional action was requested after an earlier action already succeeded;
        # keep status as DELIVERY_IN_PROGRESS until all observed actions finish.
        item["status"] = "DELIVERY_IN_PROGRESS"
        item["status_rank"] = STATUS_RANKS["DELIVERY_IN_PROGRESS"]
        milestones.pop("completedAt", None)
        milestones.pop("readyForPickupAt", None)


def _table():
    return DYNAMODB.Table(TRANSFER_STATUS_TABLE)


def _conditional_put_item(item, previous_exists, previous_version):
    next_version = (int(previous_version) if previous_version is not None else 0) + 1
    item["version"] = next_version

    if not previous_exists:
        _table().put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(transfer_ticket)",
        )
    elif previous_version is None:
        _table().put_item(
            Item=item,
            ConditionExpression="attribute_exists(transfer_ticket) AND attribute_not_exists(#version)",
            ExpressionAttributeNames={"#version": "version"},
        )
    else:
        _table().put_item(
            Item=item,
            ConditionExpression="attribute_exists(transfer_ticket) AND #version = :expected_version",
            ExpressionAttributeNames={"#version": "version"},
            ExpressionAttributeValues={":expected_version": int(previous_version)},
        )


def _find_transfer_ticket_by_file_id(file_id):
    response = _table().query(
        IndexName=FILE_ID_INDEX,
        KeyConditionExpression=Key("file_id").eq(file_id),
        Limit=1,
    )
    items = response.get("Items") or []
    return items[0]["transfer_ticket"] if items else None


def _record_non_api_file(file_id):
    now = datetime.now(timezone.utc)
    item = {
        "transfer_ticket": f"{NON_API_TICKET_PREFIX}{file_id}",
        "file_id": file_id,
        "non_api": True,
        "expires_at_epoch": int(now.timestamp()) + STATUS_RETENTION_DAYS * 24 * 60 * 60,
    }
    try:
        _table().put_item(
            Item=item,
            ConditionExpression="attribute_not_exists(transfer_ticket)",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise


def _handle_file_received(event, data, metadata):
    file_id = data["fileId"]
    provenance = data.get("provenance") or {}
    if provenance.get("ingressMethod") != "api" or not provenance.get("transferTicket"):
        _record_non_api_file(file_id)
        return {"ignored": True, "reason": "non-api-transfer"}

    transfer_ticket = provenance["transferTicket"]
    event_time = event.get("time") or _now_iso()

    for _attempt in range(MAX_OPTIMISTIC_LOCK_RETRIES):
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        existing = _table().get_item(
            Key={"transfer_ticket": transfer_ticket},
            ConsistentRead=True,
        ).get("Item")
        previous_exists = existing is not None
        previous_version = existing.get("version") if existing else None

        if existing:
            existing_file_id = existing.get("file_id")
            if existing_file_id and existing_file_id != file_id:
                _log(
                    "WARNING",
                    "Ignoring FileReceived.v1 for transferTicket already bound to another fileId",
                    transferTicket=transfer_ticket,
                    existingFileId=existing_file_id,
                    ignoredFileId=file_id,
                )
                _record_non_api_file(file_id)
                return {"ignored": True, "reason": "ticket-already-bound"}
            item = dict(existing)
        else:
            item = {
                "transfer_ticket": transfer_ticket,
                "client_id": provenance.get("clientId", ""),
                "file_name": Path(data["object"]["key"]).name,
                "upload_mode": "unknown",
                "status": "RECEIVED",
                "status_rank": STATUS_RANKS["RECEIVED"],
                "created_at": event_time,
                "milestones": {},
                "actions": {},
                "expires_at_epoch": int(now.timestamp()) + STATUS_RETENTION_DAYS * 24 * 60 * 60,
            }

        item["file_id"] = file_id
        item["actual_size_bytes"] = int(data["object"]["sizeBytes"])
        if metadata.get("correlationId"):
            item["correlation_id"] = metadata["correlationId"]
        if provenance.get("clientId") and not item.get("client_id"):
            item["client_id"] = provenance["clientId"]

        milestones = dict(item.get("milestones") or {})
        milestones.setdefault("receivedAt", event_time)
        item["milestones"] = milestones
        item.setdefault("actions", {})
        _advance_status(item, "RECEIVED")
        item["updated_at"] = now_iso

        try:
            _conditional_put_item(item, previous_exists, previous_version)
            return {"projected": True, "transferTicket": transfer_ticket, "status": item["status"]}
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    raise RuntimeError(f"Optimistic lock contention projecting FileReceived.v1 for {transfer_ticket}")


def _apply_downstream_event(item, detail_type, event_time, data):
    milestones = dict(item.get("milestones") or {})
    actions = dict(item.get("actions") or {})

    if detail_type == "FileStagedForScanning.v1":
        milestones.setdefault("stagedAt", event_time)
        _advance_status(item, "SCANNING")

    elif detail_type == "FileScanResultRecorded.v1":
        recorded_at = data.get("recordedAt") or event_time
        scan = {
            "status": data["scanResultStatus"],
            "recordedAt": recorded_at,
        }
        if data.get("statusReasons"):
            scan["statusReasons"] = list(data["statusReasons"])
        item["scan"] = scan
        milestones.setdefault("scannedAt", recorded_at)

    elif detail_type == "FileRouted.v1":
        milestones.setdefault("routedAt", event_time)
        route = data["route"]
        item["route"] = route
        if "scan" not in item and data.get("scanResultStatus"):
            item["scan"] = {"status": data["scanResultStatus"], "recordedAt": event_time}

        if route == "clean":
            _advance_status(item, "CLEAN")
        elif route == "quarantine":
            _advance_status(item, "QUARANTINED")
            item["failure"] = {
                "code": data.get("scanResultStatus", "THREATS_FOUND"),
                "summary": "File failed malware scanning and was quarantined.",
            }
        elif route == "investigation":
            _advance_status(item, "INVESTIGATION_REQUIRED")
            item["failure"] = {
                "code": data.get("scanResultStatus", "INVESTIGATION_REQUIRED"),
                "summary": "File could not be cleared by malware scanning and requires investigation.",
            }

    elif detail_type == "FileActionExecutionRequested.v1":
        execution_id = data["actionExecutionId"]
        action_info = data.get("action") or {}
        action_name = action_info.get("name") or "notification"
        existing_action = dict(actions.get(execution_id) or {})
        existing_action["actionExecutionId"] = execution_id
        existing_action["actionName"] = action_name
        existing_action.setdefault("status", "requested")
        existing_action["requestedAt"] = data.get("requestedAt") or event_time
        actions[execution_id] = existing_action
        _recompute_delivery_status(item, milestones, actions)

    elif detail_type == "FileActionExecutionCompleted.v1":
        execution_id = data["actionExecutionId"]
        completed_at = data.get("completedAt") or event_time
        action_status = data["status"]
        existing_action = dict(actions.get(execution_id) or {})
        existing_action["actionExecutionId"] = execution_id
        existing_action.setdefault("actionName", "delivery")
        existing_action["status"] = action_status
        existing_action["completedAt"] = completed_at

        if action_status == "failed":
            failure_detail = data.get("failure") or {}
            existing_action["failureCode"] = failure_detail.get("code", "DELIVERY_FAILED")
            if "retryable" in failure_detail:
                existing_action["retryable"] = bool(failure_detail["retryable"])

        actions[execution_id] = existing_action
        _recompute_delivery_status(item, milestones, actions)

    elif detail_type == "FileManualInterventionRequired.v1":
        required_at = data.get("requiredAt") or event_time
        reason_code = data.get("reasonCode", "PROCESSING_ERROR")
        item["manual_intervention"] = {
            "required": True,
            "reasonCode": reason_code,
            "requiredAt": required_at,
        }
        # Keep manual intervention internal; only derive a public failure status if the
        # triggering routing/delivery event has not been projected yet.
        if reason_code == "ACTION_FAILED":
            _advance_status(item, "DELIVERY_FAILED")
            item.setdefault(
                "failure",
                {
                    "code": "DELIVERY_FAILED",
                    "summary": "One or more downstream delivery actions failed.",
                },
            )
        elif reason_code in ("INVESTIGATION_REQUIRED", "UNSUPPORTED_SCAN_RESULT", "PROCESSING_ERROR"):
            _advance_status(item, "INVESTIGATION_REQUIRED")
            item.setdefault(
                "failure",
                {
                    "code": reason_code,
                    "summary": "File could not be cleared by malware scanning and requires investigation.",
                },
            )

    item["milestones"] = milestones
    item["actions"] = actions
    item["updated_at"] = _now_iso()
    return item


def lambda_handler(event, _context):
    if event.get("source") != EVENT_SOURCE:
        return {"ignored": True, "reason": "unsupported-source"}

    detail_type = event.get("detail-type")
    detail = event.get("detail") or {}
    data = detail.get("data") or {}
    metadata = detail.get("metadata") or {}
    event_time = event.get("time") or _now_iso()

    if detail_type == "FileReceived.v1":
        result = _handle_file_received(event, data, metadata)
        _log("INFO", "Processed FileReceived.v1", detailType=detail_type, **result)
        return result

    file_id = data.get("fileId")
    if not file_id:
        raise ValueError(f"Missing fileId in {detail_type} event")

    transfer_ticket = _find_transfer_ticket_by_file_id(file_id)
    if not transfer_ticket:
        raise RuntimeError(
            f"Transfer status record not yet projected for fileId '{file_id}' ({detail_type})"
        )
    if transfer_ticket.startswith(NON_API_TICKET_PREFIX):
        _log("INFO", "Ignoring event for recorded non-API fileId", detailType=detail_type, fileId=file_id)
        return {"ignored": True, "reason": "non-api-transfer"}

    for _attempt in range(MAX_OPTIMISTIC_LOCK_RETRIES):
        item = _table().get_item(
            Key={"transfer_ticket": transfer_ticket},
            ConsistentRead=True,
        ).get("Item")
        if not item:
            raise RuntimeError(
                f"Transfer status item '{transfer_ticket}' not found after GSI lookup ({detail_type})"
            )

        previous_version = item.get("version")
        updated = _apply_downstream_event(dict(item), detail_type, event_time, data)
        try:
            _conditional_put_item(updated, True, previous_version)
            _log(
                "INFO",
                "Projected MFT lifecycle event",
                detailType=detail_type,
                transferTicket=transfer_ticket,
                fileId=file_id,
                status=updated["status"],
            )
            return {"projected": True, "transferTicket": transfer_ticket, "status": updated["status"]}
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise

    raise RuntimeError(f"Optimistic lock contention projecting {detail_type} for {transfer_ticket}")
