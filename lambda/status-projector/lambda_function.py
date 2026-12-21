import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key


DYNAMODB = boto3.resource("dynamodb")

TRANSFER_STATUS_TABLE = os.environ["TRANSFER_STATUS_TABLE"]
STATUS_RETENTION_DAYS = int(os.environ.get("STATUS_RETENTION_DAYS", "30"))

EVENT_SOURCE = "uk.gov.justice.service.managed-file-transfer"
FILE_ID_INDEX = "file_id-index"

STATUS_RANKS = {
    "UPLOAD_PENDING": 10,
    "RECEIVED": 20,
    "SCANNING": 30,
    "CLEAN": 40,
    "DELIVERY_IN_PROGRESS": 50,
    "DELIVERED": 70,
    "DELIVERY_FAILED": 80,
    "INVESTIGATION_REQUIRED": 85,
    "UPLOAD_ABORTED": 90,
    "QUARANTINED": 90,
    "MANUAL_INTERVENTION_REQUIRED": 95,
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


def _advance_status(item, new_status):
    current_rank = int(item.get("status_rank", 0))
    new_rank = STATUS_RANKS[new_status]
    if new_rank > current_rank:
        item["status"] = new_status
        item["status_rank"] = new_rank


def _table():
    return DYNAMODB.Table(TRANSFER_STATUS_TABLE)


def _find_transfer_ticket_by_file_id(file_id):
    response = _table().query(
        IndexName=FILE_ID_INDEX,
        KeyConditionExpression=Key("file_id").eq(file_id),
        Limit=1,
    )
    items = response.get("Items") or []
    return items[0]["transfer_ticket"] if items else None


def _handle_file_received(event, data, metadata):
    provenance = data.get("provenance") or {}
    if provenance.get("ingressMethod") != "api" or not provenance.get("transferTicket"):
        return {"ignored": True, "reason": "non-api-transfer"}

    transfer_ticket = provenance["transferTicket"]
    file_id = data["fileId"]
    event_time = event.get("time") or _now_iso()
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    existing = _table().get_item(Key={"transfer_ticket": transfer_ticket}).get("Item")
    if existing:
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

    _table().put_item(Item=item)
    return {"projected": True, "transferTicket": transfer_ticket, "status": item["status"]}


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
        _advance_status(item, "DELIVERY_IN_PROGRESS")

    elif detail_type == "FileActionExecutionCompleted.v1":
        execution_id = data["actionExecutionId"]
        completed_at = data.get("completedAt") or event_time
        action_status = data["status"]
        existing_action = dict(actions.get(execution_id) or {})
        existing_action["actionExecutionId"] = execution_id
        existing_action.setdefault("actionName", data.get("actionDefinitionId", "delivery"))
        existing_action["status"] = action_status
        existing_action["completedAt"] = completed_at

        if action_status == "failed":
            failure_detail = data.get("failure") or {}
            existing_action["failureCode"] = failure_detail.get("code", "DELIVERY_FAILED")
            if "retryable" in failure_detail:
                existing_action["retryable"] = bool(failure_detail["retryable"])

        actions[execution_id] = existing_action

        action_statuses = [entry.get("status") for entry in actions.values()]
        if "failed" in action_statuses:
            _advance_status(item, "DELIVERY_FAILED")
            failure_code = existing_action.get("failureCode", "DELIVERY_FAILED")
            item.setdefault(
                "failure",
                {
                    "code": failure_code,
                    "summary": "One or more downstream delivery actions failed.",
                },
            )
        elif action_statuses and all(s == "succeeded" for s in action_statuses):
            _advance_status(item, "DELIVERED")
            milestones["completedAt"] = completed_at

    elif detail_type == "FileManualInterventionRequired.v1":
        required_at = data.get("requiredAt") or event_time
        milestones["manualInterventionRequiredAt"] = required_at
        _advance_status(item, "MANUAL_INTERVENTION_REQUIRED")
        item["failure"] = {
            "code": data.get("reasonCode", "PROCESSING_ERROR"),
            "summary": "Automated processing halted; manual intervention is required.",
        }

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
        _log("INFO", "Ignoring event for non-API fileId", detailType=detail_type, fileId=file_id)
        return {"ignored": True, "reason": "unknown-file-id"}

    item = _table().get_item(Key={"transfer_ticket": transfer_ticket}).get("Item")
    if not item:
        return {"ignored": True, "reason": "missing-status-item"}

    updated = _apply_downstream_event(dict(item), detail_type, event_time, data)
    _table().put_item(Item=updated)

    _log(
        "INFO",
        "Projected MFT lifecycle event",
        detailType=detail_type,
        transferTicket=transfer_ticket,
        fileId=file_id,
        status=updated["status"],
    )
    return {"projected": True, "transferTicket": transfer_ticket, "status": updated["status"]}
