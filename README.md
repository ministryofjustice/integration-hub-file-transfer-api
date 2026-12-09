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
| `lambda/request-docs/` | Serves Swagger UI and `openapi.yaml` |
| `lambda/request-authorizer/` | Retired authorizer, kept for safe deployment ordering. It denies every request |
| `openapi.yaml` | API contract, bundled with the docs Lambda at deploy time |
| `docs/` | Developer documentation |
| `mft-upload-test/` | Bruno collection for manual testing |
| `scripts/` | Smoke, acceptance and multipart test scripts, and their unit tests |
| `.github/workflows/` | Unit tests, deployment, and development smoke and acceptance tests |

## Run the tests

The Lambda code runs on Python 3.12 and needs `boto3`.

```bash
python -m unittest discover -s lambda/request-upload-ticket -p 'test_lambda_function.py'
python -m unittest discover -s lambda/request-authorizer -p 'test_lambda_function.py'
python -m unittest discover -s lambda/request-docs -p 'test_lambda_function.py'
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

1. zips each Lambda function, adding `openapi.yaml` to the docs function
2. assumes `integration-hub-api-file-transfer-api-app-deploy` in account
   `732169940576`, through the `integration-hub-api-file-transfer-api-development`
   GitHub environment
3. updates the code of the upload, docs and authorizer functions

The deploy role can update only these three functions. Its OIDC subject is:

```text
repo:ministryofjustice/integration-hub-file-transfer-api:environment:integration-hub-api-file-transfer-api-development
```

After deploying, test with the
**Test Entra development authentication** workflow. Before a release, run
[development acceptance](docs/development-acceptance.md).

## Documentation password

Swagger UI and `/openapi.yaml` use Basic authentication. The credentials are in
the Secrets Manager secret
`integration-hub-api-file-transfer-api-development-docs-basic-auth`, as JSON
with `username` and `password`.

Terraform creates the secret with a placeholder password and then ignores
changes to its value. To set or rotate the password, update the secret
directly in Secrets Manager.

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
7. Set the documentation password.
8. Test single and multipart uploads, and confirm MFT processes them.