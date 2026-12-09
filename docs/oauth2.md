# Entra authentication

This page explains how the upload API authenticates callers, where the
configuration lives and how to test it. Consumer-facing guidance on getting a token is in the [File Transfer API user guide](https://user-guide.integration-hub.service.justice.gov.uk/file-transfer-service/user-guide/uploading-files-with-the-file-transfer-api.html).

The upload routes accept only Entra ID application tokens, obtained with the OAuth2 client-credentials flow. The documentation routes (`/docs` and `/openapi.yaml`) use separate Basic authentication and are not covered here.

## How a request is authenticated

```mermaid
sequenceDiagram
    participant C as Consumer application
    participant E as Entra ID
    participant G as API Gateway
    participant L as Upload Lambda
    C->>E: client ID + credential, scope=<API URI>/.default
    E-->>C: v2 access token
    C->>G: request with Authorization: Bearer <token>
    G->>G: JWT authorizer checks signature, issuer, audience, expiry
    G->>L: request + validated claims
    L->>L: checks claims, role and application-to-clientId mapping
```

**First, API Gateway checks the token.** Its JWT authorizer verifies the
signature, issuer, audience and expiry. If the token is missing, invalid or
expired, API Gateway returns `401`. The request never reaches the upload handler.

**Then, the upload handler checks what the application can do.** The handler's
[`_authorizer_context`](../lambda/request-upload-ticket/lambda_function.py)
reads the token claims from `requestContext.authorizer.jwt.claims`:

| What the handler checks | What it expects |
| --- | --- |
| Who issued the token? | `iss` is `https://login.microsoftonline.com/<ENTRA_TENANT_ID>/v2.0` and `tid` matches `ENTRA_TENANT_ID`. |
| Is the token for this API? | `aud` matches `ENTRA_API_AUDIENCE` and the token version (`ver`) is `2.0`. |
| Is the application acting on its own behalf? | `idtyp` is `app` and there is no `scp` claim. Delegated user tokens aren't accepted. |
| Can this application upload files? | `roles` includes `FileTransfer.Upload` and the application's Entra ID (`azp`) is a key in `ENTRA_APPLICATION_CLIENTS`. |

If any check fails, the handler returns `403` before routing the request.
Each operation then checks the transfer `clientId` from the request or multipart
session. If it isn't on the application's list, the operation also returns `403`.

The handler trusts the claims API Gateway passes to it; it doesn't decode the
request header itself. Keep Lambda invoke permissions restricted and don't add
a function URL. Direct calls wouldn't go through API Gateway's token checks.

## Entra registrations

IDAM manages two single-tenant app registrations in the DEVL internal tenant.
Make changes in
[`staff-identity-idam-entra-infra`](https://github.com/ministryofjustice/staff-identity-idam-entra-infra/tree/main/terraform/envs/devl/justice-digital-integration-hub).
Don't edit the registrations in the Entra portal.

| Registration | Role | Client ID |
| --- | --- | --- |
| Integration Hub File Transfer API - Development | The API. Defines the `FileTransfer.Upload` application role. Its client ID is the token audience | `e42002c9-c785-4d89-ba44-a280596f6fbd` |
| Integration Hub Products POC Consumer - Development | Test consumer, assigned `FileTransfer.Upload`. Has a GitHub Actions federated credential for the smoke test | `0ded1120-7c5c-46ab-b0bb-1811a107f191` |

Keep these settings on the API registration so applications can get tokens
that the API accepts:

| Setting | Why the API depends on it |
| --- | --- |
| Single-tenant | Only DEVL applications can get tokens; the handler checks `iss` and `tid` |
| v2 access tokens (`requestedAccessTokenVersion: 2`) | The authorizer issuer and the `ver` check expect v2 |
| Optional `idtyp` access-token claim | The handler requires `idtyp` = `app` |
| `FileTransfer.Upload` role, for applications only, with assignment required | Only assigned applications can get a token; the handler checks `roles` |
| Application ID URI `api://<tenant-id>/integration-hub-file-transfer-api` | Consumers request `<URI>/.default` as their scope |

To give a new consumer the upload role, add an `azuread_app_role_assignment`
to `permissions.tf` in the IDAM repository. Then map the application to the
transfer `clientId` values it can use, as shown below.

## API configuration

Each environment has an `entra` section in the API component's
[`application_variables.json`](https://github.com/ministryofjustice/modernisation-platform-environments/blob/main/terraform/environments/integration-hub-api/file-transfer-api/application_variables.json):

```json
"entra": {
  "tenant_id": "0bb413d7-160d-4839-868a-f3d46537f6af",
  "api_audience": "e42002c9-c785-4d89-ba44-a280596f6fbd",
  "application_clients": {
    "0ded1120-7c5c-46ab-b0bb-1811a107f191": ["products-poc"]
  }
}
```

| Value | Used by |
| --- | --- |
| `tenant_id` | JWT authorizer issuer, and the `ENTRA_TENANT_ID` Lambda variable |
| `api_audience` | JWT authorizer audience, and `ENTRA_API_AUDIENCE` |
| `application_clients` | `ENTRA_APPLICATION_CLIENTS`: consumer application ID to the `clientId` values it may use |

In this example, the test consumer can upload only for `products-poc`. Its
Entra application ID identifies the caller; `products-poc` is the transfer
`clientId` it can use.

Terraform checks in `entra.tf` stop a deployment if the IDs are missing
or not GUIDs, if a mapping uses a wildcard, or if a mapped `clientId` isn't
configured in `transfer_clients`.

Once you deploy a mapping change, it applies to the next request. Removing an
application from Entra is different: tokens it already holds stay valid until
they expire, usually after about an hour.

## Getting a token for testing

For local testing, use the development test consumer with the settings below.
You'll find its client secret in the team's vault. Ask a team member if you
need access.

| Setting | Development value |
| --- | --- |
| Token endpoint | `https://login.microsoftonline.com/0bb413d7-160d-4839-868a-f3d46537f6af/oauth2/v2.0/token` |
| Client ID | `0ded1120-7c5c-46ab-b0bb-1811a107f191` |
| Scope | `api://0bb413d7-160d-4839-868a-f3d46537f6af/integration-hub-file-transfer-api/.default` |

Send a POST request to the token endpoint. Put `grant_type=client_credentials`,
`client_id`, `client_secret` and `scope` in the form-encoded request body, not
in the URL. The [File Transfer API user guide](https://user-guide.integration-hub.service.justice.gov.uk/file-transfer-service/user-guide/uploading-files-with-the-file-transfer-api.html)
has curl and Postman examples and explains common Entra errors.

## Troubleshooting a 401 or 403

| Response | Where it came from | Check |
| --- | --- | --- |
| `401` | API Gateway authorizer | Check that you sent `Authorization: Bearer <token>`. Make sure the token hasn't expired and that its tenant and audience match the API. |
| `403` "Application is not authorised for file transfer" | Handler claim checks | Compare the token claims with the checks above, especially `idtyp`, `roles` and `azp`. Check that the application has a mapping. |
| `403` "Not authorised to access clientId" | Handler mapping check | Look up the application in `application_clients`. Does its list include the transfer `clientId` for this request? |
| `403` "Client is disabled" | Client record | Check the client's `enabled` setting in `transfer_clients`. |

If you need to inspect a test token, decode it locally. Never paste a real token
into a website.

## Testing authentication

* **Unit tests** in [`test_lambda_function.py`](../lambda/request-upload-ticket/test_lambda_function.py)
  cover the tenant, audience, application-type, role and mapping checks. They
  don't test API Gateway's signature validation.
* **GitHub:** open the **Actions** tab and run **Test Entra development
  authentication** from `main`. The workflow uses the consumer's federated
  credential, so you don't need a client secret. It checks that the API rejects
  missing and invalid tokens, then uploads a small file. Set `upload_only` to
  `true` if you just want to test the upload.
* **Locally:** set `ENTRA_ACCESS_TOKEN` and run
  `python3 scripts/acceptance-security.py`. Cases that need extra test tokens
  (expired, wrong tenant, missing role and so on) are reported as incomplete.
  See [development acceptance](development-acceptance.md).
* **By hand:** see the [Bruno guide](../mft-upload-test/README.md).

## References

* [Microsoft client credentials flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow)
* [Microsoft access token claims](https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference)
* [API Gateway JWT authorizers](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-jwt-authorizer.html)