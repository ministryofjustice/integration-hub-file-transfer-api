import json
import os
import sys
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("TRANSFER_STATUS_TABLE", "transfer-status")
os.environ["ENTRA_TENANT_ID"] = "tenant-test"
os.environ["ENTRA_API_AUDIENCE"] = "api-test"
os.environ["ENTRA_APPLICATION_CLIENTS"] = json.dumps(
    {"consumer-test": ["products-poc"], "other-consumer": ["other-client"]}
)

sys.modules["boto3"] = SimpleNamespace(
    resource=lambda _service_name, **_kwargs: SimpleNamespace(),
)

import lambda_function as handler


class FakeTable:
    def __init__(self, items=None):
        self.items = items or {}

    def get_item(self, Key, **_kwargs):
        item = self.items.get(Key["transfer_ticket"])
        return {"Item": item} if item is not None else {}


class FakeDynamo:
    def __init__(self, table):
        self.table = table

    def Table(self, _name):
        return self.table


def _event(ticket="ticket-1", azp="consumer-test", roles=None):
    return {
        "routeKey": "GET /transfer-tickets/{transferTicket}",
        "pathParameters": {"transferTicket": ticket},
        "requestContext": {
            "requestId": "req-1",
            "authorizer": {
                "jwt": {
                    "claims": {
                        "iss": "https://login.microsoftonline.com/tenant-test/v2.0",
                        "tid": "tenant-test",
                        "aud": "api-test",
                        "ver": "2.0",
                        "idtyp": "app",
                        "roles": roles if roles is not None else ["FileTransfer.Upload"],
                        "azp": azp,
                    }
                }
            },
        },
    }


class GetTransferStatusTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable(
            {
                "ticket-1": {
                    "transfer_ticket": "ticket-1",
                    "client_id": "products-poc",
                    "file_name": "report.csv",
                    "declared_size_bytes": Decimal("4096"),
                    "actual_size_bytes": Decimal("4096"),
                    "upload_mode": "single_put",
                    "status": "DELIVERED",
                    "status_rank": Decimal("70"),
                    "file_id": "internal-file-id",
                    "manual_intervention": {"required": True, "reasonCode": "ACTION_FAILED"},
                    "created_at": "2026-12-21T14:00:00Z",
                    "updated_at": "2026-12-21T14:05:00Z",
                    "milestones": {"receivedAt": "2026-12-21T14:01:00Z", "completedAt": "2026-12-21T14:05:00Z"},
                    "scan": {"status": "NO_THREATS_FOUND", "recordedAt": "2026-12-21T14:02:00Z"},
                    "actions": {
                        "exec-1": {
                            "actionExecutionId": "exec-1",
                            "actionName": "push-to-s3",
                            "status": "succeeded",
                            "requestedAt": "2026-12-21T14:04:00Z",
                            "completedAt": "2026-12-21T14:05:00Z",
                        }
                    },
                },
                "expired-ticket": {
                    "transfer_ticket": "expired-ticket",
                    "client_id": "products-poc",
                    "file_name": "never-uploaded.csv",
                    "status": "UPLOAD_PENDING",
                    "upload_expires_at": "2020-01-01T00:00:00+00:00",
                    "created_at": "2020-01-01T00:00:00+00:00",
                    "updated_at": "2020-01-01T00:00:00+00:00",
                    "milestones": {},
                    "actions": {},
                },
            }
        )
        self.dynamo = FakeDynamo(self.table)

    def test_returns_sanitised_status_for_authorised_client(self):
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("ticket-1"), None)

        self.assertEqual(200, response["statusCode"])
        body = json.loads(response["body"])
        self.assertEqual("ticket-1", body["transferTicket"])
        self.assertEqual("DELIVERED", body["status"])
        self.assertEqual(4096, body["declaredSizeBytes"])
        self.assertEqual(1, len(body["deliveries"]))
        self.assertNotIn("file_id", body)
        self.assertNotIn("status_rank", body)
        self.assertNotIn("manual_intervention", body)

    def test_accepts_dedicated_status_role(self):
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("ticket-1", roles=["FileTransfer.Status"]), None)
        self.assertEqual(200, response["statusCode"])

    def test_derives_upload_expired_when_pending_ticket_past_expiry(self):
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("expired-ticket"), None)

        self.assertEqual(200, response["statusCode"])
        self.assertEqual("UPLOAD_EXPIRED", json.loads(response["body"])["status"])

    def test_completed_multipart_upload_does_not_report_upload_expired(self):
        self.table.items["completed-pending-ticket"] = {
            "transfer_ticket": "completed-pending-ticket",
            "client_id": "products-poc",
            "file_name": "big.bin",
            "status": "UPLOAD_PENDING",
            "upload_expires_at": "2020-01-01T00:00:00+00:00",
            "created_at": "2020-01-01T00:00:00+00:00",
            "updated_at": "2020-01-01T00:00:00+00:00",
            "milestones": {"uploadCompletedAt": "2020-01-01T00:05:00+00:00"},
            "actions": {},
        }
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("completed-pending-ticket"), None)

        self.assertEqual(200, response["statusCode"])
        self.assertEqual("UPLOAD_PENDING", json.loads(response["body"])["status"])

    def test_returns_404_for_unknown_ticket(self):
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("missing-ticket"), None)
        self.assertEqual(404, response["statusCode"])

    def test_returns_404_for_non_api_marker_item(self):
        self.table.items["non-api#file-1"] = {"transfer_ticket": "non-api#file-1", "file_id": "file-1", "non_api": True}
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("non-api#file-1"), None)
        self.assertEqual(404, response["statusCode"])

    def test_returns_403_for_other_client_ticket(self):
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("ticket-1", azp="other-consumer"), None)
        self.assertEqual(403, response["statusCode"])

    def test_returns_403_when_missing_authorised_role(self):
        with patch.object(handler, "DYNAMODB", self.dynamo):
            response = handler.lambda_handler(_event("ticket-1", roles=["Unrelated.Role"]), None)
        self.assertEqual(403, response["statusCode"])


if __name__ == "__main__":
    unittest.main()
