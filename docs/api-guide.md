# File Transfer API: developer guide

This guide is for developers working on the File Transfer API. It explains how the API works, how to interact with it, and where its code and configurations live. To try the API in
development, start with the [command-line example](#working-command-line-example).

If you're connecting an application to the service, start with the
[File Transfer API user guide](https://user-guide.integration-hub.service.justice.gov.uk/file-transfer-service/user-guide/uploading-files-with-the-file-transfer-api.html).
For help setting up a test token, see [Entra authentication](oauth2.md).

## Contents

- [How it works](#how-it-works)
- [Where things live](#where-things-live)
- [Authentication](#authentication)
- [How the upload handler works](#how-the-upload-handler-works)
- [Create a transfer ticket](#create-a-transfer-ticket)
- [Upload a single file](#upload-a-single-file)
- [Upload a large file in parts](#upload-a-large-file-in-parts)
- [Configuration](#configuration)
- [State](#state)
- [What MFT depends on](#what-mft-depends-on)
- [HTTP responses and errors](#http-responses-and-errors)
- [Failures and recovery](#failures-and-recovery)
- [Known limitations](#known-limitations)
- [Confirm processing and collection](#confirm-processing-and-collection)
- [Tracing an upload](#tracing-an-upload)
- [Support](#support)
- [Making changes](#making-changes)

## How it works

A user's application asks the API for a transfer ticket and tells it how large the
file is. For a small file, the API returns one signed URL. But for a larger file,
it returns a multipart session so the application can upload the file in
pieces. In both cases, the file goes straight to the Managed File Transfer
(MFT) incoming bucket in S3.

Once the whole file is in S3, MFT scans it for malware. For a clean file, MFT
uses the client's dispatch configuration to decide what happens next. The
diagram shows one example: a recipient gets a Slack notification and collects
the file from the Transfer web app.

```mermaid
flowchart TD
    A[Client requests a transfer ticket] --> B[API authenticates caller and checks client permissions]
    B --> C{Declared file size}
    C -->|Under 1 GiB| D[Return signed PUT URL and required headers]
    C -->|1 GiB or more| E[Create multipart session and return part URLs]
    D --> F[Client uploads bytes to incoming S3 bucket]
    E --> G[Client uploads parts and completes session]
    G --> F
    F --> H[MFT scanning and routing]
    H -->|Clean and configured for pickup| I[Copy to private pickup bucket]
    I --> J[Notify configured Slack channel]
    J --> K[Recipient signs in to Transfer web app and downloads]
    H -->|Not clean or processing fails| L[Investigate scan or processing outcome]
```

| Step | Owned by |
| --- | --- |
| Token issue | Entra ID, registrations managed by IDAM |
| Token validation, tickets, multipart sessions | This API |
| Incoming bucket and its access grants | MFT |
| Staging, malware scan, routing, dispatch, delivery | MFT |

When you're checking progress, look at the response for the step you just
finished. A ticket grants permission to upload. A successful S3 PUT confirms
receipt of a single file or one part. For a multipart file, the `/complete`
response confirms that S3 has assembled the parts. From there, use the
[MFT events to follow scanning and delivery](#tracing-an-upload).

## Where things live

| What | Where |
| --- | --- |
| Lambda code, OpenAPI contract, Bruno collection, test scripts, deploy workflow | This repository |
| API Gateway, Lambda functions, DynamoDB tables, alarms, custom domain, deploy role | [`integration-hub-api/file-transfer-api`](https://github.com/ministryofjustice/modernisation-platform-environments/tree/main/terraform/environments/integration-hub-api/file-transfer-api) in `modernisation-platform-environments`. Its `OPERATIONS.md` is the runbook |
| Incoming bucket, upload grants for the API, scanning and delivery | [`integration-hub-file-transfer`](https://github.com/ministryofjustice/modernisation-platform-environments/tree/main/terraform/environments/integration-hub-file-transfer) in the same repository |
| Entra app registrations and role assignments | [`staff-identity-idam-entra-infra`](https://github.com/ministryofjustice/staff-identity-idam-entra-infra/tree/main/terraform/envs/devl/justice-digital-integration-hub) |

Terraform creates the Lambda functions with placeholder code. This repository's
`deploy-development` workflow deploys the application code, and Terraform leaves
it in place.

Use these endpoints and resources when working in development:

| Resource | Development |
| --- | --- |
| API base URL | `https://api.development.file-transfer.service.justice.gov.uk` |
| Swagger UI | [Interactive API documentation](https://api.development.file-transfer.service.justice.gov.uk/docs) |
| OpenAPI document | [openapi.yaml](https://api.development.file-transfer.service.justice.gov.uk/openapi.yaml) |
| Version-controlled contract | [Repository OpenAPI definition](../openapi.yaml) |
| AWS account | `integration-hub-api-development` |
| Incoming bucket | `integration-hub-file-transfer-development-incoming`, in the MFT account |

The default `execute-api` address is also enabled. Use it to rule out a custom
domain problem while troubleshooting.

Swagger UI and the hosted OpenAPI document use Basic authentication, separate
from upload authentication. The credentials are in the Secrets Manager secret
`integration-hub-api-file-transfer-api-development-docs-basic-auth`. Inside
Swagger UI, use **Authorize** with an Entra access token to call the upload
operations. The deployed contract is the copy bundled with the last release, so
it reflects `main` after deployment.

## Authentication

All four upload operations require an Entra application access token:

```http
Authorization: Bearer <access_token>
```

API Gateway checks the token's signature, issuer, audience and expiry. The
upload handler then checks two things: does the application have the
`FileTransfer.Upload` role, and can it upload for this transfer `clientId`?
For multipart requests, the handler reads the `clientId` from the session.
Any application mapped to that `clientId` can continue the upload.
[Entra authentication](oauth2.md) explains the setup, the checks and how to get
a token for testing.

When you send the file to S3, the signed URL authorises the PUT. In your HTTP
client, select **No Auth** and use the URL and headers exactly as the API
returned them. Treat signed URLs as
temporary credentials and keep them out of tickets, screenshots and shared logs.

## How the upload handler works

All four upload routes go to one Lambda,
[`request-upload-ticket/lambda_function.py`](../lambda/request-upload-ticket/lambda_function.py).

| Route | Handler function |
| --- | --- |
| `POST /transfer-tickets` | `_handle_create_transfer_ticket` |
| `POST /transfer-tickets/{transferTicket}/parts` | `_handle_presign_parts` |
| `POST /transfer-tickets/{transferTicket}/complete` | `_handle_complete_multipart` |
| `DELETE /transfer-tickets/{transferTicket}` | `_handle_abort_multipart` |

`lambda_handler` first calls `_authorizer_context`. If the token claims or the
application mapping are invalid, it returns `403` before routing.

Once those checks pass, `lambda_handler` uses `routeKey` to select the function
in the table above. It logs the request and response status as structured JSON.
If an unexpected exception occurs, the handler logs it and raises it again;
API Gateway then returns a `5xx`.

The other two functions are:

- [`request-docs`](../lambda/request-docs/lambda_function.py), which serves Swagger UI and the bundled `openapi.yaml`
- [`request-authorizer`](../lambda/request-authorizer/lambda_function.py), a retired authorizer kept for safe deployment ordering. It denies every request

## Create a transfer ticket

Start by describing the file you want to send. The same ticket request works
for both upload types; the file size determines which instructions you get
back. The examples use placeholder values. For the full request and response
definitions, see [`openapi.yaml`](../openapi.yaml).

### Request

Send a `POST` to `/transfer-tickets` with your bearer token and
`Content-Type: application/json`. Here's a request for a six-byte text file:

```json
{
  "clientId": "products-poc",
  "fileName": "sample.txt",
  "contentType": "text/plain",
  "sizeBytes": 6,
  "requestedExpirySeconds": 900
}
```

| Field | Required | Meaning and validation |
| --- | --- | --- |
| `clientId` | Yes | A transfer client that is configured, enabled and mapped to the calling application. |
| `fileName` | Yes | Original filename. Storage uses a generated UUID with a normalised extension; the original base name is kept as metadata. |
| `sizeBytes` | Yes | Actual byte count, including newlines. A JSON integer, zero or more, within the client's configured maximum. Selects single or multipart upload. |
| `contentType` | Conditional | Required when the client has an allow-list, and must match it. |
| `requestedExpirySeconds` | No | Defaults to `PRESIGNED_URL_EXPIRY_SECONDS`. Clamped between 1 second and `MAX_PRESIGNED_URL_EXPIRY_SECONDS`. |
| `contentMd5` | No | Base64-encoded MD5, single uploads only. Sent to S3 as `Content-MD5`. |

Limits, content types and the initial part count are set per client or per
environment in infrastructure. Clients should use the upload mode, part size and
expiry from the response.

### Validation order

If a ticket request fails, `_handle_create_transfer_ticket` reports the first
problem it finds. It checks these in order:

1. **Request body:** a missing `clientId` or `fileName`, or a body that isn't a
   JSON object, returns `400`.
2. **Permission:** the handler returns `403` if the calling application isn't
   mapped to that `clientId`.
3. **Client record:** an unknown client returns `404`; a disabled client
   returns `403`.
4. **File type:** when the client has an `allowed_content_types` list, a
   missing or unlisted `contentType` returns `400`.
5. **File size:** supply `sizeBytes` between zero and the client's
   `max_upload_size_bytes`, inclusive. A missing or out-of-range value returns `400`.
6. **URL lifetime:** if you set `requestedExpirySeconds`, supply an integer.
   A value that can't be converted to an integer returns `400`.

In development, `SINGLE_PUT_LIMIT_BYTES` is 1 GiB. Below that threshold, the
response contains `upload`; at or above it, look for `multipart`.

### Object key

Each request gets a new ticket ID (a UUID). The API also chooses where the
file will live in S3. `_build_object_key` combines the client's prefix, the
UTC date and a generated filename:

```text
<key_prefix>/<YYYY>/<MM>/<DD>/<uuid><extension>
products-poc/uploads/2026/12/07/<uuid>.txt
```

The API keeps the extension in lower case if it contains 1 to 10 letters or digits. Because
the API chooses the whole key, each client's files stay under its own prefix.

## Upload a single file

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Upload API
    participant S as S3 incoming bucket
    participant F as MFT processing
    C->>A: POST /transfer-tickets with token and file details
    A-->>C: 200 ticket, PUT URL and headers
    C->>S: PUT raw file bytes with returned headers
    S-->>C: 200 and ETag
    S->>F: Object available for asynchronous processing
```

### Single-upload response: HTTP 200

For a single upload, `_generate_single_upload` signs an S3 `put_object` URL.
You'll use `upload.url` and `upload.headers` for the PUT. Keep `transferTicket`
and `object.key` in case you need to trace the file later.

```json
{
  "transferTicket": "<transfer-ticket>",
  "clientId": "products-poc",
  "upload": {
    "method": "PUT",
    "url": "https://<incoming-bucket>.s3.eu-west-2.amazonaws.com/<object-key>?X-Amz-Algorithm=...&X-Amz-Signature=...",
    "headers": {
      "x-amz-server-side-encryption": "aws:kms",
      "x-amz-server-side-encryption-aws-kms-key-id": "<kms-key-arn>",
      "x-amz-meta-client-id": "products-poc",
      "x-amz-meta-declared-size-bytes": "6",
      "x-amz-meta-original-file-name": "sample.txt",
      "x-amz-meta-transfer-ticket": "<transfer-ticket>",
      "Content-Type": "text/plain"
    },
    "expiresInSeconds": 900
  },
  "object": {
    "bucket": "<incoming-bucket>",
    "key": "products-poc/uploads/<YYYY>/<MM>/<DD>/<uuid>.txt"
  }
}
```

Copy every header in `upload.headers` into your PUT request. The signature
covers their values, including `Content-MD5` if you supplied `contentMd5`.
The KMS headers tell S3 which key to use for encryption, and the metadata
links the stored file to its client and ticket.

The URL's `X-Amz-*` query parameters carry the signing information: credential
scope, timestamp, expiry, signed headers, temporary session token and signature.
Keep the whole URL exactly as returned. The temporary credentials behind it can
expire before the requested URL expiry.

### Working command-line example

You'll need `curl`, Python 3 and an [Entra access token](oauth2.md) in
`ENTRA_ACCESS_TOKEN`. First, create a six-byte file and request a ticket for
it. The `curl` command saves the response for the upload step.

```bash
printf 'Hello\n' > /tmp/sample.txt
curl --fail-with-body --header "Authorization: Bearer ${ENTRA_ACCESS_TOKEN}" \
  --header 'Content-Type: application/json' \
  --data '{"clientId":"products-poc","fileName":"sample.txt","contentType":"text/plain","sizeBytes":6,"requestedExpirySeconds":900}' \
  'https://api.development.file-transfer.service.justice.gov.uk/transfer-tickets' \
  --output /tmp/upload-ticket.json
```

Once that request succeeds, upload using the returned URL and headers:

```bash
python3 - <<'PY'
import json
import urllib.request
from pathlib import Path

ticket = json.loads(Path('/tmp/upload-ticket.json').read_text())
upload = ticket['upload']
request = urllib.request.Request(
    upload['url'],
    data=Path('/tmp/sample.txt').read_bytes(),
    headers=upload['headers'],
    method=upload['method'],
)
with urllib.request.urlopen(request, timeout=60) as response:
    print('Upload HTTP status:', response.status)
    print('ETag:', response.headers.get('ETag'))
PY
```

This example reads the file into memory, which suits small files. For large
files, use streaming or the multipart tooling. S3 returns **200 with an empty
body and an `ETag` header**. That PUT completes a single upload.

### Bruno configuration

The [Bruno collection](../mft-upload-test/README.md) already contains these
requests. To build them yourself, add this to the ticket request's
post-response script:

```javascript
const ticket = res.getBody();
if (!ticket.upload?.url) throw new Error('No single-upload URL returned');
bru.setVar('upload_url', ticket.upload.url);
bru.setVar('upload_headers', ticket.upload.headers);
bru.setVar('transfer_ticket', ticket.transferTicket);
```

Create a second request with method **PUT**, URL **`{{upload_url}}`**,
**No Auth**, and a **File/Binary** body that selects the file described in the
ticket. Turn off **URL Encoding** in that request's settings to keep the encoded
signature intact. Keep TLS certificate verification on.

Use this pre-request script on the PUT:

```javascript
const url = bru.getVar('upload_url');
const headers = bru.getVar('upload_headers');
if (!url || !headers) throw new Error('Run the ticket request successfully first');
req.deleteHeader('Authorization');
for (const [name, value] of Object.entries(headers)) {
  req.setHeader(name, String(value));
}
```

`{{upload_url}}` already includes `https://`. Send the file as a raw binary
body. Run the ticket request again whenever you need a fresh URL, so the
variables always come from a successful response.

## Upload a large file in parts

When the ticket response contains `multipart`, split the file using the
`partSizeBytes` in that response. For example, with the development default of
100 MiB (104,857,600 bytes) per part, a 1 GiB file (1,073,741,824 bytes)
becomes ten 100 MiB parts and a final 24 MiB part. Upload each part to its
own URL, then tell the API which parts to assemble.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as Upload API
    participant S as S3
    C->>A: POST /transfer-tickets (large sizeBytes)
    A->>S: Create multipart upload
    A-->>C: 200 session, part size, initial URLs, operation paths
    loop Each batch of parts
        C->>A: POST /transfer-tickets/{ticket}/parts if more URLs needed
        A-->>C: 200 signed part URLs
        C->>S: PUT bytes for each part
        S-->>C: 200 with ETag per part
    end
    C->>A: POST /transfer-tickets/{ticket}/complete with all ETags
    A->>S: Complete multipart upload
    A-->>C: 200 completed
    Note over C,S: To abandon the upload, DELETE the active ticket
```

### How a session is created

`_generate_multipart_upload`:

1. Rejects `contentMd5`.
2. Calculates the part size: the largest of `MULTIPART_DEFAULT_PART_SIZE_BYTES`,
   5 MiB and `sizeBytes / MULTIPART_MAX_PARTS`, rounded up to a multiple of
   5 MiB. A 6 GiB file gets 100 MiB parts, 62 in total.
3. Calls S3 `create_multipart_upload` with the same metadata and encryption as
   a single upload.
4. Saves a session in the multipart uploads table with status `initiated` and
   an expiry seven days after creation.
5. Returns signed URLs for the first `MULTIPART_INITIAL_PRESIGN_PARTS` parts and
   the paths for the follow-up operations.

### Multipart ticket response: HTTP 200

For a 6 GiB file:

```json
{
  "transferTicket": "<transfer-ticket>",
  "clientId": "products-poc",
  "object": {
    "bucket": "<incoming-bucket>",
    "key": "products-poc/uploads/<YYYY>/<MM>/<DD>/<uuid>.bin"
  },
  "multipart": {
    "uploadId": "<s3-upload-id>",
    "partSizeBytes": 104857600,
    "totalParts": 62,
    "maxParts": 10000,
    "expiresInSeconds": 900,
    "initialParts": [
      {"partNumber": 1, "method": "PUT", "url": "https://<incoming-bucket>.s3.eu-west-2.amazonaws.com/<object-key>?partNumber=1&uploadId=...&X-Amz-Signature=...", "headers": {}, "expiresInSeconds": 900}
    ],
    "operations": {
      "presignPartsPath": "/transfer-tickets/<transfer-ticket>/parts",
      "completePath": "/transfer-tickets/<transfer-ticket>/complete",
      "abortPath": "/transfer-tickets/<transfer-ticket>"
    }
  }
}
```

Start with the URLs in `initialParts`. The example shows one; the API returns
up to `MULTIPART_INITIAL_PRESIGN_PARTS`. Send `partSizeBytes` bytes to each
URL, with the remaining bytes in the last part. Save the `ETag` that S3
returns alongside the part number, including the quotes around its value.
You'll send these pairs back to the API to complete the upload. Use the ETag
from S3: it can differ from an MD5 checksum, especially with KMS encryption.

### Follow-up calls and session checks

Every follow-up call loads the session with `_load_active_session`. It returns:

- `404` for an unknown ticket
- `409` once the session's seven-day expiry has passed
- `403` when the session's `clientId` is outside the caller's mapping
- `409` when the status is `completed` or `aborted`

A session can stay open for seven days. The URLs for its parts are
shorter-lived: `expiresInSeconds` gives the requested lifetime of each URL.
If a URL expires while the session is active, request a fresh URL for that part.

### Request or refresh part URLs

`POST /transfer-tickets/{transferTicket}/parts`, with a bearer token and a JSON
body listing part numbers:

```json
{"partNumbers": [1, 2, 3]}
```

Or an inclusive range, used on its own:

```json
{"partNumberStart": 4, "partNumberEnd": 10}
```

HTTP 200 response:

```json
{
  "transferTicket": "<transfer-ticket>",
  "clientId": "products-poc",
  "uploadId": "<s3-upload-id>",
  "parts": [
    {"partNumber": 1, "method": "PUT", "url": "https://<incoming-bucket>.s3.eu-west-2.amazonaws.com/<object-key>?partNumber=1&uploadId=...&X-Amz-Signature=...", "headers": {}, "expiresInSeconds": 900},
    {"partNumber": 2, "method": "PUT", "url": "https://<incoming-bucket>.s3.eu-west-2.amazonaws.com/<object-key>?partNumber=2&uploadId=...&X-Amz-Signature=...", "headers": {}, "expiresInSeconds": 900}
  ]
}
```

The API removes duplicate part numbers and sorts the rest. Number parts from 1
to the session's `totalParts`, within the `MULTIPART_MAX_PARTS` limit.

### Upload each part to S3

Each part uses its `method`, `url` and `headers`, with **No Auth**. S3 returns
**HTTP 200**, an `ETag` header and an empty body. The client stores the ETag for
each part number. Uploading the same part number again replaces that part, so
the latest ETag is the one to use.

### Complete the upload

`POST /transfer-tickets/{transferTicket}/complete`, with a bearer token and a
JSON body listing **every uploaded part**:

```json
{
  "parts": [
    {"partNumber": 1, "eTag": "\"<etag-for-part-1>\""},
    {"partNumber": 2, "eTag": "\"<etag-for-part-2>\""}
  ]
}
```

This shows two parts; a 62-part upload needs all 62 entries. The handler sorts
the parts and rejects duplicate or out-of-range part numbers with `400`. S3 then
validates the parts and ETags.

HTTP 200 response:

```json
{
  "transferTicket": "<transfer-ticket>",
  "clientId": "products-poc",
  "status": "completed",
  "object": {"bucket": "<incoming-bucket>", "key": "products-poc/uploads/<YYYY>/<MM>/<DD>/<uuid>.bin"},
  "result": {"eTag": "\"<completed-etag>\"", "location": "https://<incoming-bucket>.s3.eu-west-2.amazonaws.com/<object-key>", "partCount": 2}
}
```

`result.location` identifies the object for reference; downloads go through the
pickup process. Completion hands the object to MFT for processing.

If S3 rejects completion with one of the errors below, the API leaves the
session marked `initiated`. Use the S3 error to decide whether to correct the
part list or check what happened to the upload:

| S3 error | Response |
| --- | --- |
| `InvalidPart` | `400`: a listed part is missing from S3, or its ETag differs. Use the ETag returned by each part PUT |
| `InvalidPartOrder` | `400`: the parts are in an invalid order |
| `EntityTooSmall` | `400`: every part except the last must be at least 5 MiB |
| `InvalidRequest` | `400`: S3 rejected the request. Check the uploaded parts and payload |
| `NoSuchUpload` | `404`: the upload was completed, aborted or expired |

Any other S3 error is re-raised as a `5xx`. The outcome may then be unknown, so
check S3 and the session before the client retries.

### Abort an abandoned upload

`DELETE /transfer-tickets/{transferTicket}`, with a bearer token and an empty
body.

HTTP 200 response:

```json
{
  "transferTicket": "<transfer-ticket>",
  "clientId": "products-poc",
  "status": "aborted"
}
```

Abort applies to an active multipart session. Single uploads and completed files
stay in the pipeline. After completion or abort, further operations on the
session return `409` while the record exists. S3 errors during abort are
re-raised as a `5xx`.

## Configuration

Per-environment settings are in the API component's
[`application_variables.json`](https://github.com/ministryofjustice/modernisation-platform-environments/blob/main/terraform/environments/integration-hub-api/file-transfer-api/application_variables.json).
Terraform passes them to the upload Lambda as environment variables:

| Environment variable | Source | Development value |
| --- | --- | --- |
| `ENTRA_TENANT_ID`, `ENTRA_API_AUDIENCE`, `ENTRA_APPLICATION_CLIENTS` | `entra` | See [Entra authentication](oauth2.md) |
| `PRESIGNED_URL_EXPIRY_SECONDS` | `api_configuration.presigned_url_expiry_seconds` | `900` |
| `MAX_PRESIGNED_URL_EXPIRY_SECONDS` | `api_configuration.max_presigned_url_expiry_seconds` | `3600` |
| `SINGLE_PUT_LIMIT_BYTES` | `api_configuration.multipart_upload.single_put_limit_bytes` | `1073741824` (1 GiB) |
| `MULTIPART_DEFAULT_PART_SIZE_BYTES` | `api_configuration.multipart_upload.multipart_default_part_size_bytes` | `104857600` (100 MiB) |
| `MULTIPART_MAX_PARTS` | `api_configuration.multipart_upload.multipart_max_parts` | `10000` |
| `MULTIPART_INITIAL_PRESIGN_PARTS` | `api_configuration.multipart_upload.multipart_initial_presign_parts` | `10` |
| `UPLOAD_BUCKET_NAME`, `UPLOAD_BUCKET_KMS_KEY_ARN` | Derived from the MFT incoming bucket | |
| `TRANSFER_CLIENTS_TABLE`, `MULTIPART_SESSIONS_TABLE` | Table names created by Terraform | |

Use `transfer_clients` to set the upload prefix and size limit for each client.
For example, `products-poc` can upload files of up to 100 GiB under
`products-poc/uploads`:

```json
"products-poc": {
  "enabled": true,
  "key_prefix": "products-poc/uploads",
  "max_upload_size_bytes": 107374182400
}
```

`allowed_content_types` is optional. When it's set, `contentType` is required
and must match the list.

Authentication uses the `entra` block. The `auth_configuration` block is left
over from Basic authentication and is due for cleanup.

## State

The handler uses two DynamoDB tables. Look up a `client_id` to check a
client's upload settings, or a `transfer_ticket` to check a multipart session.

| DynamoDB table | Key | Contents |
| --- | --- | --- |
| `integration-hub-api-file-transfer-api-transfer-clients` | `client_id` | One item per transfer client, written by Terraform from `transfer_clients`. The handler reads it |
| `integration-hub-api-file-transfer-api-multipart-uploads` | `transfer_ticket` | One item per multipart session |

A multipart session item contains:

- `status`: `initiated`, `completed` or `aborted`
- `client_id`, `file_name`, `bucket`, `object_key`, `upload_id`
- `principal_id`: the calling application's ID
- `role_name` (`FileTransfer.Upload`) and `auth_type` (`oauth2`)
- `content_type`, when the request supplied one
- `declared_size_bytes`, `part_size_bytes`, `total_parts`, `expires_in_seconds`
- `created_at`, `updated_at`, and `completed_at` with `completed_etag`, or
  `aborted_at`
- `expires_at_epoch`: seven days after creation. This is also the DynamoDB TTL
  attribute, so DynamoDB deletes expired items some time after that

The `auth-roles` and `auth-principals` tables are left over from Basic
authentication and are due for cleanup.

## What MFT depends on

The API and MFT deploy separately. Four details connect an upload to its
delivery:

- **File identity.** MFT tracks the exact object version uploaded to the incoming
  bucket. Pickup delivery reads `x-amz-meta-original-file-name` to restore the
  file name.
- **Upload grants.** MFT's `api-upload.tf` and `locals-api-upload.tf` read this
  component's `transfer_clients`. They let the upload Lambda's role write and
  encrypt only under enabled clients' `key_prefix` values. The upload Lambda's
  own IAM policy in the API component is scoped to the same prefixes. When you
  add or change a client, apply both MFT and the API component.
- **Dispatch route.** MFT chooses what to do with a clean file by its key prefix.
  A client with `key_prefix` `products-poc/uploads` needs a dispatch entry for
  identity `products-poc` and prefix `/uploads/` in
  `modules/file-dispatch-configuration/locals-<environment>.tf`. This entry is
  what delivers or notifies after a clean scan.
- **Unfinished uploads.** MFT's incoming bucket removes the parts of multipart
  uploads left unfinished for 1 day. The API's session lasts 7 days, so after
  day 1 completion returns `404` `NoSuchUpload`. The user guide tells consumers
  to finish within a day.

## HTTP responses and errors

Start with the request that failed. For a call to `/transfer-tickets` or one
of its follow-up routes, read the API response. For a PUT to a signed URL,
look at the [S3 response](#direct-s3-uploads).

### Upload API

| HTTP code | Source and meaning | What to do |
| --- | --- | --- |
| `200` | Ticket or part URLs created, multipart completed or aborted. | Inspect the body. A ticket grants permission; the upload happens next. |
| `400` | Handler rejected the request: invalid JSON or body shape, missing fields, disallowed content type, declared size over the limit, invalid part selection or completion payload, multipart `contentMd5`, or an S3 completion error listed above. | Correct the request before retrying. |
| `401` | API Gateway rejected a missing, invalid or expired token. | Get a new token. |
| `403` | Handler rejected the application's token claims or mapping, the `clientId` is outside the caller's mapping, or the client is disabled. | Check the application's `FileTransfer.Upload` role, its mapping to this `clientId`, and the client's `enabled` setting. |
| `404` | Unknown `clientId`, unknown multipart ticket, unsupported route, or `NoSuchUpload` on completion. | Check the endpoint and IDs. Sessions exist for multipart uploads only, so follow-up calls with a single-upload ticket return `404`. |
| `409` | Multipart session expired, completed or aborted. | Stop using that session. Check whether it completed before starting a new transfer. |
| `429` | API Gateway throttling. | Back off with jitter and bounded retries. Raise sustained throttling with the team. |
| `5xx` | API Gateway, integration or unhandled Lambda error, including S3 errors during abort or multipart creation. | Capture request IDs and investigate before retrying operations with side effects. |

Ticket creation returns `200`, `400`, `403` or `404` from the handler. Parts,
completion and abort also use `409` for session state. Authentication,
throttling and integration errors can affect every operation, and API Gateway's
error bodies use their own format.

Handler errors are JSON with a `message`:

```json
{"message": "sizeBytes is required"}
```

Some include supporting fields:

```json
{"message": "contentType is not allowed for this client", "allowedContentTypes": ["text/plain"]}
```

```json
{"message": "Transfer ticket '<transfer-ticket>' is not active", "status": "completed"}
```

Handler responses use `application/json` and `Cache-Control: no-store`. For
correlation, use the API Gateway request ID from the response headers.

### Direct S3 uploads

Clients send files directly to S3, so these errors appear only in the client's
response. S3 errors are XML, for example:

```xml
<Error>
  <Code>SignatureDoesNotMatch</Code>
  <Message>The request signature we calculated does not match the signature you provided.</Message>
  <RequestId>example-request-id</RequestId>
</Error>
```

| HTTP code and S3 error | Meaning and recovery |
| --- | --- |
| `200` | Upload or part accepted. Save the ETag. |
| `400` `AuthorizationQueryParametersError` | The signed query string was changed, often by re-encoding. Use the URL exactly as returned. |
| `400` `BadDigest` | `Content-MD5` differs from the bytes sent. Recalculate it from the actual file. |
| `403` `AccessDenied`: No AWSAccessKey was presented | The URL's query string was cut off or dropped. Paste the full URL. |
| `403` `AccessDenied`: There were headers present in the request which were not signed | The `X-Amz-*` query parameters were sent as headers. Keep them in the URL. |
| `403` `AccessDenied`: Request has expired | The URL expired. Get a new ticket or new part URLs. |
| `403` `SignatureDoesNotMatch` | The method, URL or a signed header differs from the ticket, often `Content-Type`. Copy them exactly. |
| `403` `AccessDenied` with a fresh, valid URL | The MFT upload grant is missing this prefix. Apply the MFT root stack. |
| `404` `NoSuchUpload` | The multipart upload was completed, aborted or expired. |
| `5xx`, including `503 SlowDown` | Temporary S3 problem. Retry with backoff. |

Use the XML `Code` and request ID alongside the HTTP status when investigating.

### Documentation routes

| Request | Success | Other responses |
| --- | --- | --- |
| `GET /docs` or `/docs/` | `200` HTML Swagger page | `401` text `Authentication required`, with a Basic authentication challenge |
| `GET /openapi.yaml` | `200` YAML | `401` as above; `500` text `OpenAPI document not available` if the bundled file is missing |

The docs handler returns `404` text `Not found` for other paths routed to it.

## Failures and recovery

```mermaid
flowchart TD
    A[Request or upload fails] --> B{Where did it fail?}
    B -->|API validation 400| C[Correct fields and retry request]
    B -->|Authentication or access| D[Check credential and client permissions]
    B -->|S3 PUT| E[Check URL expiry, encoding, headers and bytes]
    E --> F{Multipart?}
    F -->|Yes| G[Refresh failed part URLs and retry those parts]
    F -->|No| H[Retry same PUT if safe and valid, or request a new ticket]
    B -->|Timeout or API 5xx after side effect| I[Check outcome before creating another transfer]
    B -->|Upload succeeded but no notification| J[Inspect scanning, dispatch and notification processing]
```

### What the API validates

The handler checks client permission and configuration, required fields,
configured content types, declared size, requested expiry, and multipart request
structure and session state. Recognised validation failures return `400` before
any upload action.

### Recovery procedure

Choose the case that matches the last step you attempted:

- **The API rejected the ticket request.** Correct the fields named in the
  response and request a ticket again. File upload begins after this step.
- **A single PUT failed.** Compare the method, raw file body, headers and URL
  with the ticket. Retrying a valid URL writes to the same key. If the outcome
  is unclear, check S3 first: a new ticket creates a different key and could
  send the file through processing twice.
- **A part failed to upload.** Keep the session and the ETags for successful
  parts. Refresh the URLs you need, retry those parts, then complete the upload
  with the full list of current ETags.
- **You want to abandon a multipart upload.** Use `DELETE` while the session
  is active. For an expired or inactive session, ask an operator to check for
  outstanding parts.
- **Completion timed out or returned `5xx`.** Check the S3 object and session
  state before restarting. S3 may already have assembled the file.
- **The upload succeeded and the recipient is waiting.** Follow the original
  file through [processing and pickup](#confirm-processing-and-collection).
  Uploading it again starts a separate transfer.

## Known limitations

- **Declared size is advisory.** `sizeBytes` selects the upload type and is
  checked against the client's limit. Signed URLs accept any content length, so the
  final object size is whatever the client sends.
- **Completion trusts the client's part list.** The handler validates each listed
  entry and S3 validates each listed part. The client is responsible for
  including every part and the full byte total.
- **Field types are checked loosely.** Integer fields accept anything `int()`
  can convert, such as `"6"`, `6.9` or `true`, and the object metadata keeps the
  original value. A non-string `clientId`, `fileName` or `contentType` raises an
  unhandled exception and a `5xx`. Clients should send the types described in
  `openapi.yaml`.
- **Every ticket request is new.** Each one creates a new object key, and a new
  S3 multipart upload for files of 1 GiB or more.
- **Completion and abort are one-off operations.** A second call on a completed
  or aborted session returns `409`.
- **S3 and DynamoDB are updated separately.** S3 completion can succeed before
  the session update fails, so treat a timeout or `5xx` as an unknown outcome.
- **S3 cleans up abandoned uploads.** Session expiry leaves the S3 multipart
  upload in place; the bucket lifecycle rule removes its parts. Deleting a session
  record leaves the parts in S3.
- **Scan and delivery status come from MFT.** The API has ticket and multipart
  endpoints only. Scan results, delivery and downloads are handled by MFT.

## Confirm processing and collection

There are three separate checkpoints:

1. **Uploaded:** the single S3 PUT returned `200`, or multipart completion
   returned `200`.
2. **Processed:** MFT scanning and routing produced the clean-file outcome.
3. **Available for pickup:** the configured pickup component copied the object
   and sent its notification, and an authorised recipient can find and download
   it.

For clients with Slack notifications enabled, the message goes to the channel
set in infrastructure. It includes a pickup path and a link to the
[development Transfer web app](https://web.development.file-transfer.service.justice.gov.uk).
The link opens the home page. From there, the recipient signs in, opens their
pickup location and follows the path from the message.

Web app group membership and read grants determine who can collect the file.
The pickup bucket is private and has a seven-day retention period. Encourage
recipients to collect files promptly; S3 applies the expiry rule asynchronously.

## Tracing an upload

Start with `object.key` in the ticket response. If you already have the key,
go straight to step 2.

1. **Find the object key.** It's in the ticket response (`object.key`). For
   multipart uploads, you can also look up the session by ticket. Otherwise,
   search MFT's CloudTrail S3 data events for `PutObject` on the incoming bucket
   around the upload time, then compare each candidate's
   `x-amz-meta-transfer-ticket` with the ticket in the report.
2. **Object key to MFT.** The key stays the same in the incoming, processing and
   clean, quarantine or investigation buckets. Only the bucket changes.
3. **Key and version to `fileId`.** MFT's `FileReceived.v1` event derives
   `fileId` from the bucket, key and version ID. It's the `correlationId` on
   every later event.
4. **`fileId` to outcome.** Follow `FileScanResultRecorded.v1`, `FileRouted.v1`
   and `FileActionExecutionRequested.v1`, then the delivery component's logs.

## Support

When someone reports a problem, ask where the upload stopped and collect the
details for that step:

- **API request:** UTC time, route, HTTP status and API Gateway request ID.
  A redacted request body can help explain a validation error.
- **File or session:** transfer ticket, `clientId`, object key and, for a
  failed part, its part number.
- **S3 request:** error code and S3 request ID.

Keep passwords, tokens and full signed URLs out of support messages. Use the
request ID to find the API Gateway and Lambda logs, then check the multipart
session (if applicable) and the object or parts in S3. Once you've confirmed
the upload, follow MFT's scan and routing events. For a missing notification,
check the notifier queue, dead-letter queue and logs. A `published` entry
confirms that the notifier sent the message to SNS. Check pickup separately
if you need to confirm that the recipient collected the file.

## Making changes

When you change the API:

1. Update the handler and its unit tests.
2. Update [`openapi.yaml`](../openapi.yaml) if requests, responses or errors
   change. The docs Lambda serves the copy bundled at deploy time.
3. Update this guide, and the user guide if consumers are affected.
4. If you add configuration, add it to `application_variables.json` and
   `lambda.tf` in the API component.

Run the unit tests:

```bash
python -m unittest discover -s lambda/request-upload-ticket -p 'test_lambda_function.py'
python -m unittest discover -s lambda/request-authorizer -p 'test_lambda_function.py'
python -m unittest discover -s lambda/request-docs -p 'test_lambda_function.py'
python -m unittest discover -s scripts -p 'test_*.py'
```

Merging to `main` runs `deploy-development` when `lambda/`, `openapi.yaml` or the
workflow changes. It zips each function and updates its code using the
`integration-hub-api-file-transfer-api-app-deploy` role. Then test against
development:

- by hand, with the working example above or the [Bruno collection](../mft-upload-test/README.md)
- with the **Test Entra development authentication** workflow
- before a release, with [development acceptance](development-acceptance.md)
