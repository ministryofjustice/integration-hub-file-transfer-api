# Integration Hub File Transfer API

This repository contains the application code for the Integration Hub File
Transfer API. The API lets approved applications upload files to the Managed
File Transfer (MFT) service: it authorises each upload and returns signed S3
URLs, and the application sends the file directly to MFT's incoming bucket.

The repository holds:

- the Lambda functions behind the API
- the OpenAPI contract
- a Bruno collection and scripts for testing in development
- the workflows that test and deploy the Lambda code

## Documentation

| Guide | Use it to |
| --- | --- |
| [Developer guide](docs/api-guide.md) | Understand how the API works, call it, and support consumers |
| [Entra authentication](docs/oauth2.md) | Understand the Entra setup and get a token for testing |
| [Development acceptance](docs/development-acceptance.md) | Run the security and multipart recovery checks before a release |
| [Bruno collection](mft-upload-test/README.md) | Send requests by hand in development |
| [OpenAPI contract](openapi.yaml) | See the full request and response definitions |
| [User guide](https://user-guide.integration-hub.service.justice.gov.uk/file-transfer-service/user-guide/uploading-files-with-the-file-transfer-api.html) | Guidance for consumers connecting to the API |

In development, the API is at
`https://api.development.file-transfer.service.justice.gov.uk`, with
[Swagger UI](https://api.development.file-transfer.service.justice.gov.uk/docs)
at `/docs`.

## How it fits together

| Component | Repository | Responsible for |
| --- | --- | --- |
| Application code | This repository | Lambda functions, OpenAPI contract, test tooling, code deployment |
| API infrastructure | [`integration-hub-api/file-transfer-api`](https://github.com/ministryofjustice/modernisation-platform-environments/tree/main/terraform/environments/integration-hub-api/file-transfer-api) in `modernisation-platform-environments` | API Gateway, Lambda functions, DynamoDB tables, alarms, custom domain, deploy role |
| MFT | [`integration-hub-file-transfer`](https://github.com/ministryofjustice/modernisation-platform-environments/tree/main/terraform/environments/integration-hub-file-transfer) in the same repository | Incoming bucket, upload grants for the API, scanning and delivery |
| Entra registrations | [`staff-identity-idam-entra-infra`](https://github.com/ministryofjustice/staff-identity-idam-entra-infra/tree/main/terraform/envs/devl/justice-digital-integration-hub) | The API and test consumer app registrations |

Terraform creates the Lambda functions with placeholder code. This repository
deploys the application code, and Terraform leaves it in place.

## Repository layout

| Path | Contents |
| --- | --- |
| `lambda/request-upload-ticket/` | The upload handler for all four upload routes |
| `lambda/request-docs/` | Serves the [Swagger page](lambda/request-docs/swagger.html) and `openapi.yaml` |
| `lambda/request-authorizer/` | Retired authorizer, kept for safe deployment ordering. It denies every request |
| `openapi.yaml` | API contract, bundled with the docs Lambda at deploy time |
| `docs/` | Developer documentation |
| `mft-upload-test/` | Bruno collection for manual testing |
| `scripts/` | Smoke, acceptance and multipart test scripts, and their unit tests |
| `.github/workflows/` | Unit tests, deployment, and development smoke and acceptance tests |

## Preview Swagger locally

From the repository root, serve just the page and the API specification:

```bash
preview_dir=$(mktemp -d)
ln -s "$PWD/lambda/request-docs/swagger.html" "$preview_dir/index.html"
ln -s "$PWD/openapi.yaml" "$preview_dir/openapi.yaml"
python3 -m http.server 8000 --bind 127.0.0.1 --directory "$preview_dir"
```

Open [the local preview](http://127.0.0.1:8000/) and refresh after saving edits.
Swagger UI loads its assets from a CDN. This preview does not run Entra sign-in
or the upload API; no credentials are needed. Press `Ctrl+C` to stop the server.
To clean up, run `rm "$preview_dir/index.html" "$preview_dir/openapi.yaml" && rmdir "$preview_dir"`
in the same terminal. This removes the preview links, not the source files.

## Run the tests

The Lambda code runs on Python 3.12 and needs `boto3`.

```bash
python -m unittest discover -s lambda/request-upload-ticket -p 'test_lambda_function.py'
python -m unittest discover -s lambda/request-authorizer -p 'test_lambda_function.py'
python -m pip install --require-hashes -r lambda/request-docs/requirements.txt
python -m unittest discover -s lambda/request-docs
python -m unittest discover -s scripts -p 'test_*.py'
```

The `python-unit-tests` workflow runs the same tests on pull requests.

To try the API in development, follow the
[command-line example](docs/api-guide.md#working-command-line-example) or use
the [Bruno collection](mft-upload-test/README.md).

## Deploy

Merging to `main` runs `deploy-development` when `lambda/`, `openapi.yaml` or the
workflow changes. You can also run it from the **Actions** tab.

The workflow:

1. runs the Lambda unit tests on Python 3.12
2. assumes `integration-hub-api-file-transfer-api-app-deploy` in account
   `732169940576`, through the `integration-hub-api-file-transfer-api-development`
   GitHub environment
3. zips each Lambda function, bundling `openapi.yaml` and the Linux Python dependencies with the docs function
4. updates the code of the upload, docs and authorizer functions

The deploy role can update only these three functions. Its OIDC subject is:

```text
repo:ministryofjustice/integration-hub-file-transfer-api:environment:integration-hub-api-file-transfer-api-development
```

After deploying, test **upload authentication** with the
**Test Entra development authentication** workflow. It does not test browser
sign-in to Swagger; use the [staff sign-in checks](#documentation-sign-in) for that.
Before a release, run
[development acceptance](docs/development-acceptance.md).

## Documentation sign-in

The DEVL docs app is registered as a single-tenant **Web** app in Staff Identity.
Its redirect URI is `https://api.development.file-transfer.service.justice.gov.uk/docs`
(no trailing slash). Assignment is required: `MoJO - Users - All` is assigned the
`Internal.User` role that the docs Lambda checks. This role grants no upload permissions.

Complete the AWS configuration **before merging to `main`**: the development
workflow deploys the Entra-only docs Lambda automatically.

1. The existing `GET /docs` route handles both normal visits and the sign-in response; no separate callback route is needed. In the [API infrastructure component](https://github.com/ministryofjustice/modernisation-platform-environments/tree/main/terraform/environments/integration-hub-api/file-transfer-api), route `GET /docs/` to the same HTTP API v2 integration as `GET /docs` and `GET /openapi.yaml`. Confirm the Lambda invocation permission covers the routes and its timeout allows the outbound Microsoft discovery, token and signing-key requests. Keep callback query parameters and cookies out of access logs.
2. Configure `DOCS_ENTRA_TENANT_ID`, `DOCS_ENTRA_CLIENT_ID`, `DOCS_ENTRA_REDIRECT_URI` (the registered HTTPS URI), and `DOCS_ENTRA_SECRET_ID` on the docs Lambda. The latter references an environment-specific Secrets Manager JSON secret with `client_secret` (Entra credential) and `cookie_key` (independently generated Fernet key: 32 random bytes, URL-safe base64 encoded). Provision the values through the approved secrets process, outside Terraform state. Permit the Lambda role to read this secret and decrypt with its KMS key if required. To rotate the client credential, provision the replacement in Entra and update the secret before retiring the old credential. Rotating the cookie key invalidates all docs sessions.

After deployment, check that an assigned reader can open the UI and raw YAML,
an unassigned reader cannot, and a staff session alone cannot call upload endpoints.
Verify **Try it out** separately with an authorised application token. Once verified,
retire the previous documentation password secret, its environment variable and its
IAM read grant in the infrastructure repository.

Both docs resources require the browser session. The host-only cookie expires after at most 30 minutes or at ID-token expiry, whichever is earlier. Query-string callbacks use a five-minute, encrypted browser transaction cookie, not an upload credential. If sign-in is denied, check group/role assignment, the exact web redirect URI, and that cookies are enabled. Do not share callback URLs, cookies or token values.

## First-time setup

The development environment is already set up. For a new environment, apply in
this order:

1. Register the component in Modernisation Platform and wait for its backend
   and workspace.
2. Apply MFT (`integration-hub-file-transfer`), which grants the API upload
   access to the incoming bucket.
3. Apply the API component (`integration-hub-api/file-transfer-api`).
4. Create the GitHub environment for deployment, restricted to `main`.
5. Add a deployment workflow for the new environment.
   `deploy-development` targets the development environment and AWS account
   only. Copy it and change the GitHub environment, account ID and deploy role,
   then run it to replace the placeholder Lambda code.
6. Set up the Entra registrations and client mappings, as described in
   [Entra authentication](docs/oauth2.md).
7. Configure [documentation sign-in](#documentation-sign-in) for the environment.
8. Test single and multipart uploads, and confirm MFT processes them.