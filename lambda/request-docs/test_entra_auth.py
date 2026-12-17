import json
import os
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import jwt
import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric import rsa

import entra_auth
with patch("boto3.client"):
    import lambda_function as handler


TENANT = "00000000-0000-4000-8000-000000000001"
CLIENT = "00000000-0000-4000-8000-000000000002"
AUTHORITY = f"https://login.microsoftonline.com/{TENANT}"
ISSUER = f"{AUTHORITY}/v2.0"
CALLBACK = "https://docs.example.test/docs"


class EntraDocsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DOCS_ENTRA_TENANT_ID=TENANT,
                                     DOCS_ENTRA_CLIENT_ID=CLIENT, DOCS_ENTRA_REDIRECT_URI=CALLBACK,
                                     DOCS_ENTRA_SECRET_ID="test-secret"))
        self.cipher = Fernet.generate_key()
        secrets = Mock()
        secrets.get_secret_value.return_value = {"SecretString": json.dumps(
            {"cookie_key": self.cipher.decode(), "client_secret": "local-test-only"})}
        self.enterContext(patch.object(handler, "SECRETS_MANAGER", secrets))
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.enterContext(patch.object(jwt.PyJWKClient, "fetch_data", return_value={"keys": [
            {**jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True), "kid": "test-key"}
        ]}))
        entra_auth._keys.cache_clear()
        self.addCleanup(entra_auth._keys.cache_clear)
        self.claims = {}
        self.enterContext(patch.object(requests.Session, "send", side_effect=self.provider))

    def provider(self, request, **kwargs):
        response = requests.Response()
        response.status_code = 200
        if request.url == f"{ISSUER}/.well-known/openid-configuration":
            body = {"issuer": ISSUER, "authorization_endpoint": f"{AUTHORITY}/oauth2/v2.0/authorize",
                    "token_endpoint": f"{AUTHORITY}/oauth2/v2.0/token"}
        elif request.url == f"{AUTHORITY}/oauth2/v2.0/token":
            self.assertIn("code_verifier", parse_qs(request.body))
            token = jwt.encode(self.claims, self.key, algorithm="RS256", headers={"kid": "test-key"})
            body = {"token_type": "Bearer", "id_token": token, "access_token": "local-test-token",
                    "expires_in": 3600}
        else:
            self.fail(f"Unexpected provider request to {request.url}")
        response._content = json.dumps(body).encode()
        return response

    def request(self, path, cookies=(), **query):
        return handler.lambda_handler({
            "rawPath": path, "cookies": list(cookies), "queryStringParameters": query,
            "requestContext": {"domainName": "docs.example.test"},
        }, None)

    def begin(self, path="/docs"):
        response = self.request(path)
        self.assertEqual(302, response["statusCode"])
        url = urlsplit(response["headers"]["location"])
        params = parse_qs(url.query)
        self.assertEqual("login.microsoftonline.com", url.hostname)
        self.assertEqual([CALLBACK], params["redirect_uri"])
        self.assertEqual(["S256"], params["code_challenge_method"])
        self.claims = {"iss": ISSUER, "aud": CLIENT, "sub": "reader", "tid": TENANT,
                       "iat": int(time.time()), "exp": int(time.time()) + 600,
                       "nonce": params["nonce"][0], "roles": ["Internal.User"]}
        return response["cookies"][0].split(";")[0], params["state"][0]

    def test_staff_session_serves_ui_and_spec(self):
        flow, state = self.begin("/openapi.yaml")
        response = self.request("/docs", [flow], code="single-use-code", state=state)
        self.assertEqual(302, response["statusCode"])
        self.assertEqual("/openapi.yaml", response["headers"]["location"])
        session = response["cookies"][1]
        self.assertIn("Secure; HttpOnly; SameSite=Lax", session)
        for path, content in (("/docs", "SwaggerUIBundle"), ("/docs/", "SwaggerUIBundle"),
                              ("/openapi.yaml", "openapi: 3.0.3")):
            page = self.request(path, [session.split(";")[0]])
            self.assertEqual(200, page["statusCode"])
            self.assertIn(content, page["body"])
        with patch("time.time", return_value=self.claims["exp"] + 1):
            self.assertEqual(302, self.request("/openapi.yaml", [session.split(";")[0]])["statusCode"])

    def test_callback_requires_browser_flow_and_matching_state(self):
        flow, state = self.begin()
        corrupted = flow.replace("=g", "=A", 1)
        for cookies, received in (([], state), ([flow], "incorrect"), ([corrupted], state)):
            self.assertEqual(403, self.request("/docs", cookies, code="code", state=received)["statusCode"])

    def test_denied_or_incomplete_response_does_not_restart_sign_in(self):
        flow, state = self.begin()
        for query in ({"error": "access_denied"}, {"state": state}, {"code": "code"},
                      {"code": "code", "state": state, "error": "access_denied"}):
            with self.subTest(query=query):
                self.assertEqual(403, self.request("/docs", [flow], **query)["statusCode"])

    def test_gateway_alias_redirects_before_setting_host_only_cookies(self):
        response = handler.lambda_handler({"rawPath": "/docs",
                                           "requestContext": {"domainName": "gateway.example.test"}}, None)
        self.assertEqual("https://docs.example.test/docs", response["headers"]["location"])
        self.assertFalse(response["cookies"])

    def test_invalid_claims_do_not_create_session(self):
        for change in ({"roles": []}, {"roles": ["unrelated-role"]}, {"nonce": "incorrect"}, {"aud": "other-app"},
                       {"iss": "https://other.example.test"}, {"exp": int(time.time()) - 60}):
            with self.subTest(change=change):
                flow, state = self.begin()
                self.claims.update(change)
                response = self.request("/docs", [flow], code="code", state=state)
                self.assertEqual(403, response["statusCode"])
                self.assertFalse(any(c.startswith(entra_auth.SESSION) for c in response["cookies"]))

    def test_different_signing_key_does_not_create_session(self):
        flow, state = self.begin()
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertEqual(403, self.request("/docs", [flow], code="code", state=state)["statusCode"])
