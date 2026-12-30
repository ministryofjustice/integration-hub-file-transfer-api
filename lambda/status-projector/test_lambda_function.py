import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("TRANSFER_STATUS_TABLE", "transfer-status")
os.environ.setdefault("STATUS_RETENTION_DAYS", "30")


class FakeKeyCondition:
    def __init__(self, name):
        self.name = name

    def eq(self, value):
        return (self.name, value)


class FakeClientError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


sys.modules["boto3"] = SimpleNamespace(
    resource=lambda _service_name, **_kwargs: SimpleNamespace(),
)
sys.modules["boto3.dynamodb"] = SimpleNamespace()
sys.modules["boto3.dynamodb.conditions"] = SimpleNamespace(Key=FakeKeyCondition)
sys.modules["botocore"] = SimpleNamespace()
sys.modules["botocore.exceptions"] = SimpleNamespace(ClientError=FakeClientError)

import lambda_function as projector


class FakeStatusTable:
    def __init__(self, items=None):
        self.items = items or {}
        self.fail_next_put_with_conflict = False

    def get_item(self, Key, **_kwargs):
        item = self.items.get(Key["transfer_ticket"])
        return {"Item": dict(item)} if item is not None else {}

    def put_item(self, Item, **_kwargs):
        if self.fail_next_put_with_conflict:
            self.fail_next_put_with_conflict = False
            raise FakeClientError("ConditionalCheckFailedException")
        self.items[Item["transfer_ticket"]] = dict(Item)

    def query(self, IndexName, KeyConditionExpression, Limit=1):
        field, value = KeyConditionExpression
        matches = [
            {"transfer_ticket": item["transfer_ticket"], field: item[field]}
            for item in self.items.values()
            if item.get(field) == value
        ]
        return {"Items": matches[:Limit]}


class FakeDynamo:
    def __init__(self, table):
        self.table = table

    def Table(self, _name):
        return self.table


def _event(detail_type, data, event_time="2026-12-21T14:00:00Z"):
    return {
        "version": "0",
        "id": "evt-1",
        "source": "uk.gov.justice.service.managed-file-transfer",
        "detail-type": detail_type,
        "time": event_time,
        "detail": {
            "metadata": {
                "correlationId": "corr-1",
                "idempotencyKey": "idem-1",
            },
            "data": data,
        },
    }


class StatusProjectorTests(unittest.TestCase):
    def setUp(self):
        self.ticket = "9a1b2c3d-4e5f-6789-abcd-ef0123456789"
        self.file_id = "3f4e3d7a-4e2f-4bc2-9c4e-5f1ef2d4c501"
        self.table = FakeStatusTable(
            {
                self.ticket: {
                    "transfer_ticket": self.ticket,
                    "client_id": "products-poc",
                    "file_name": "report.csv",
                    "declared_size_bytes": 4096,
                    "upload_mode": "single_put",
                    "status": "UPLOAD_PENDING",
                    "status_rank": 10,
                    "created_at": "2026-12-21T13:59:00Z",
                    "updated_at": "2026-12-21T13:59:00Z",
                    "milestones": {"uploadRequestedAt": "2026-12-21T13:59:00Z"},
                    "actions": {},
                }
            }
        )
        self.dynamo = FakeDynamo(self.table)

    def _run(self, event):
        with patch.object(projector, "DYNAMODB", self.dynamo):
            return projector.lambda_handler(event, None)

    def test_ignores_non_api_file_received(self):
        result = self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "sftp/a.csv", "versionId": "v1", "sizeBytes": 10},
                    "provenance": {"ingressMethod": "s3"},
                },
            )
        )
        self.assertEqual({"ignored": True, "reason": "non-api-transfer"}, result)

    def test_full_happy_path_to_delivered_and_redacts_secrets(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 4096},
                    "provenance": {
                        "ingressMethod": "api",
                        "transferTicket": self.ticket,
                        "clientId": "products-poc",
                    },
                },
                "2026-12-21T14:00:00Z",
            )
        )
        self.assertEqual("RECEIVED", self.table.items[self.ticket]["status"])
        self.assertEqual(self.file_id, self.table.items[self.ticket]["file_id"])

        self._run(_event("FileStagedForScanning.v1", {"fileId": self.file_id}, "2026-12-21T14:01:00Z"))
        self.assertEqual("SCANNING", self.table.items[self.ticket]["status"])

        self._run(
            _event(
                "FileScanResultRecorded.v1",
                {
                    "fileId": self.file_id,
                    "scanResultStatus": "NO_THREATS_FOUND",
                    "recordedAt": "2026-12-21T14:02:00Z",
                },
            )
        )
        self.assertEqual("NO_THREATS_FOUND", self.table.items[self.ticket]["scan"]["status"])

        self._run(
            _event(
                "FileRouted.v1",
                {"fileId": self.file_id, "route": "clean", "scanResultStatus": "NO_THREATS_FOUND"},
                "2026-12-21T14:03:00Z",
            )
        )
        self.assertEqual("CLEAN", self.table.items[self.ticket]["status"])

        self._run(
            _event(
                "FileActionExecutionRequested.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-1",
                    "action": {"name": "push-to-s3"},
                    "requestedAt": "2026-12-21T14:04:00Z",
                    "notifications": [],
                    "configurationReference": {
                        "secretArn": "arn:aws:secretsmanager:eu-west-2:123456789012:secret:private",
                        "secretVersionId": "ver-1",
                    },
                },
            )
        )
        self.assertEqual("DELIVERY_IN_PROGRESS", self.table.items[self.ticket]["status"])
        # Ensure configurationReference / secretArn is never persisted.
        self.assertNotIn("secretArn", str(self.table.items[self.ticket]))

        self._run(
            _event(
                "FileActionExecutionCompleted.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-1",
                    "actionDefinitionId": "push-to-s3",
                    "status": "succeeded",
                    "completedAt": "2026-12-21T14:05:00Z",
                },
            )
        )
        item = self.table.items[self.ticket]
        self.assertEqual("DELIVERED", item["status"])
        self.assertEqual("2026-12-21T14:05:00Z", item["milestones"]["completedAt"])

        # Out-of-order late event must not regress DELIVERED back to SCANNING.
        self._run(_event("FileStagedForScanning.v1", {"fileId": self.file_id}, "2026-12-21T14:01:00Z"))
        self.assertEqual("DELIVERED", self.table.items[self.ticket]["status"])

    def test_quarantine_sets_quarantined_and_failure(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/eicar.txt", "versionId": "v1", "sizeBytes": 68},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        self._run(
            _event(
                "FileRouted.v1",
                {"fileId": self.file_id, "route": "quarantine", "scanResultStatus": "THREATS_FOUND"},
            )
        )
        item = self.table.items[self.ticket]
        self.assertEqual("QUARANTINED", item["status"])
        self.assertEqual("THREATS_FOUND", item["failure"]["code"])

    def test_delivery_failure_and_manual_intervention(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        self._run(
            _event(
                "FileActionExecutionCompleted.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-1",
                    "actionDefinitionId": "push-to-sftp",
                    "status": "failed",
                    "completedAt": "2026-12-21T14:05:00Z",
                    "failure": {"code": "CONNECTION_REFUSED", "message": "internal host detail", "retryable": True},
                },
            )
        )
        self.assertEqual("DELIVERY_FAILED", self.table.items[self.ticket]["status"])
        self.assertEqual("CONNECTION_REFUSED", self.table.items[self.ticket]["actions"]["exec-1"]["failureCode"])

        self._run(
            _event(
                "FileManualInterventionRequired.v1",
                {
                    "fileId": self.file_id,
                    "reasonCode": "ACTION_FAILED",
                    "description": "Exhausted retries",
                    "requiredAt": "2026-12-21T14:06:00Z",
                },
            )
        )
        item = self.table.items[self.ticket]
        self.assertEqual("DELIVERY_FAILED", item["status"])
        self.assertEqual("CONNECTION_REFUSED", item["failure"]["code"])
        self.assertNotIn("manualInterventionRequiredAt", item["milestones"])
        self.assertEqual(
            {
                "required": True,
                "reasonCode": "ACTION_FAILED",
                "requiredAt": "2026-12-21T14:06:00Z",
            },
            item["manual_intervention"],
        )

    def test_investigation_status_preserved_when_manual_intervention_recorded(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        self._run(
            _event(
                "FileRouted.v1",
                {"fileId": self.file_id, "route": "investigation", "scanResultStatus": "UNSUPPORTED"},
            )
        )
        self._run(
            _event(
                "FileManualInterventionRequired.v1",
                {
                    "fileId": self.file_id,
                    "reasonCode": "INVESTIGATION_REQUIRED",
                    "description": "Unsupported file type",
                    "requiredAt": "2026-12-21T14:06:00Z",
                },
            )
        )
        item = self.table.items[self.ticket]
        self.assertEqual("INVESTIGATION_REQUIRED", item["status"])
        self.assertEqual("UNSUPPORTED", item["failure"]["code"])
        self.assertTrue(item["manual_intervention"]["required"])

    def test_late_action_request_reopens_delivery_and_uses_max_completed_at(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        # Action A completes first
        self._run(
            _event(
                "FileActionExecutionCompleted.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-a",
                    "actionDefinitionId": "push-to-s3",
                    "status": "succeeded",
                    "completedAt": "2026-12-21T14:05:00Z",
                },
            )
        )
        self.assertEqual("DELIVERED", self.table.items[self.ticket]["status"])

        # Action B request arrives late -> must revert to DELIVERY_IN_PROGRESS
        self._run(
            _event(
                "FileActionExecutionRequested.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-b",
                    "action": {"name": "notify-email"},
                    "requestedAt": "2026-12-21T14:04:30Z",
                },
            )
        )
        self.assertEqual("DELIVERY_IN_PROGRESS", self.table.items[self.ticket]["status"])
        self.assertNotIn("completedAt", self.table.items[self.ticket]["milestones"])

        # Action B completes later -> DELIVERED with max timestamp
        self._run(
            _event(
                "FileActionExecutionCompleted.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-b",
                    "actionDefinitionId": "notify-email",
                    "status": "succeeded",
                    "completedAt": "2026-12-21T14:06:00Z",
                },
            )
        )
        self.assertEqual("DELIVERED", self.table.items[self.ticket]["status"])
        self.assertEqual("2026-12-21T14:06:00Z", self.table.items[self.ticket]["milestones"]["completedAt"])

        # Replaying Action A's earlier completion must not move completedAt backward
        self._run(
            _event(
                "FileActionExecutionCompleted.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-a",
                    "actionDefinitionId": "push-to-s3",
                    "status": "succeeded",
                    "completedAt": "2026-12-21T14:05:00Z",
                },
            )
        )
        self.assertEqual("2026-12-21T14:06:00Z", self.table.items[self.ticket]["milestones"]["completedAt"])

    def test_unresolved_file_id_raises_while_recorded_non_api_is_ignored(self):
        with self.assertRaisesRegex(RuntimeError, "not yet projected"):
            self._run(_event("FileStagedForScanning.v1", {"fileId": "missing-file"}, "2020-01-01T00:00:00Z"))

        non_api_file_id = "non-api-file-1"
        self.assertEqual(
            {"ignored": True, "reason": "non-api-transfer"},
            self._run(
                _event(
                    "FileReceived.v1",
                    {
                        "fileId": non_api_file_id,
                        "object": {"bucket": "incoming", "key": "sftp/a.csv", "versionId": "v1", "sizeBytes": 10},
                        "provenance": {"ingressMethod": "s3"},
                    },
                )
            ),
        )
        downstream = self._run(_event("FileStagedForScanning.v1", {"fileId": non_api_file_id}))
        self.assertEqual({"ignored": True, "reason": "non-api-transfer"}, downstream)

    def test_does_not_rebind_transfer_ticket_to_different_file_id(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        second_result = self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": "different-file-id",
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v2", "sizeBytes": 200},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        self.assertEqual({"ignored": True, "reason": "ticket-already-bound"}, second_result)
        self.assertEqual(self.file_id, self.table.items[self.ticket]["file_id"])
        self.assertEqual(100, self.table.items[self.ticket]["actual_size_bytes"])

    def test_pickup_patterns_transition_to_ready_for_pickup(self):
        for label, req_action, comp_def in (
            ("pull-from-presigned-url", None, "pull-from-presigned-url"),
            ("hosted-pickup", {"name": "push-to-s3-with-hosted-pickup"}, "arn:aws:secretsmanager:eu-west-2:123456789012:secret:dispatch"),
        ):
            with self.subTest(pattern=label):
                self.setUp()
                self._run(
                    _event(
                        "FileReceived.v1",
                        {
                            "fileId": self.file_id,
                            "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                            "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                        },
                    )
                )
                req_data = {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-pickup",
                    "requestedAt": "2026-12-21T14:04:00Z",
                    "notifications": ["slack"] if req_action is None else [],
                }
                if req_action is not None:
                    req_data["action"] = req_action
                self._run(_event("FileActionExecutionRequested.v1", req_data))
                self.assertEqual("DELIVERY_IN_PROGRESS", self.table.items[self.ticket]["status"])

                self._run(
                    _event(
                        "FileActionExecutionCompleted.v1",
                        {
                            "fileId": self.file_id,
                            "actionExecutionId": "exec-pickup",
                            "actionDefinitionId": comp_def,
                            "status": "succeeded",
                            "completedAt": "2026-12-21T14:05:00Z",
                        },
                    )
                )
                item = self.table.items[self.ticket]
                self.assertEqual("READY_FOR_PICKUP", item["status"])
                self.assertEqual("2026-12-21T14:05:00Z", item["milestones"]["readyForPickupAt"])
                self.assertNotIn("completedAt", item["milestones"])

    def test_pickup_completion_before_request_reclassifies_from_delivered_to_ready_for_pickup(self):
        self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        # Completion arrives first with secret ARN actionDefinitionId (not yet known to be hosted pickup)
        self._run(
            _event(
                "FileActionExecutionCompleted.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-pickup",
                    "actionDefinitionId": "arn:aws:secretsmanager:eu-west-2:123456789012:secret:dispatch",
                    "status": "succeeded",
                    "completedAt": "2026-12-21T14:05:00Z",
                },
            )
        )
        self.assertEqual("DELIVERED", self.table.items[self.ticket]["status"])
        self.assertEqual("2026-12-21T14:05:00Z", self.table.items[self.ticket]["milestones"]["completedAt"])

        # Request arrives later and identifies the action as hosted pickup -> reclassify and clear completedAt
        self._run(
            _event(
                "FileActionExecutionRequested.v1",
                {
                    "fileId": self.file_id,
                    "actionExecutionId": "exec-pickup",
                    "action": {"name": "push-to-s3-with-hosted-pickup"},
                    "requestedAt": "2026-12-21T14:04:00Z",
                    "notifications": [],
                },
            )
        )
        item = self.table.items[self.ticket]
        self.assertEqual("READY_FOR_PICKUP", item["status"])
        self.assertEqual("2026-12-21T14:05:00Z", item["milestones"]["readyForPickupAt"])
        self.assertNotIn("completedAt", item["milestones"])

    def test_optimistic_lock_retries_on_conditional_check_failure(self):
        self.table.fail_next_put_with_conflict = True
        result = self._run(
            _event(
                "FileReceived.v1",
                {
                    "fileId": self.file_id,
                    "object": {"bucket": "incoming", "key": "products-poc/uploads/a.csv", "versionId": "v1", "sizeBytes": 100},
                    "provenance": {"ingressMethod": "api", "transferTicket": self.ticket, "clientId": "products-poc"},
                },
            )
        )
        self.assertTrue(result["projected"])
        self.assertEqual("RECEIVED", self.table.items[self.ticket]["status"])
        self.assertEqual(1, self.table.items[self.ticket]["version"])


if __name__ == "__main__":
    unittest.main()
