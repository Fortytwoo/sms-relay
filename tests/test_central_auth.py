from __future__ import annotations

import io
import json
import unittest
import urllib.parse
from email.message import Message
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.response import addinfourl

from central_auth import (
    CentralAuthInvalidGrant,
    CentralAuthRejected,
    CentralAuthUnavailable,
    CentralOAuthClient,
    validate_introspection,
    validate_token_response,
)


class FakeResponse:
    def __init__(self, payload) -> None:
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=None) -> bytes:
        data = self.payload if isinstance(self.payload, bytes) else json.dumps(self.payload).encode()
        return data[:size]


class QueueOpener:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, **_kwargs):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return FakeResponse(response)


class CentralAuthContractTests(unittest.TestCase):
    ISSUER = "https://auth.example.test"
    METADATA = {
        "issuer": ISSUER,
        "authorization_endpoint": ISSUER + "/oauth/authorize",
        "token_endpoint": ISSUER + "/oauth/token",
        "revocation_endpoint": ISSUER + "/oauth/revoke",
        "code_challenge_methods_supported": ["S256"],
    }

    def client(self, **overrides) -> CentralOAuthClient:
        config = {
            "issuer": self.ISSUER,
            "client_id": "sms-relay-web",
            "audience": "sms-relay-api",
            "scopes": ("sms-relay:access",),
            "redirect_uri": "https://relay.example.test/sms-relay/auth/callback",
            "post_logout_redirect_uri": "https://relay.example.test/sms-relay/?auto_sso=off",
            **overrides,
        }
        return CentralOAuthClient(**config)

    def test_backchannel_does_not_follow_redirects(self):
        headers = Message()
        headers["Location"] = "https://elsewhere.example.test/unexpected"
        response = addinfourl(io.BytesIO(b""), headers, self.ISSUER, 302)
        response.msg = "Found"
        with patch("urllib.request.getproxies", return_value={}), patch(
            "urllib.request.HTTPSHandler.https_open", return_value=response
        ) as send:
            with self.assertRaises(CentralAuthUnavailable):
                self.client().metadata()
            self.assertEqual(send.call_count, 1)
            self.assertTrue(response.closed)

    def test_refresh_only_discards_grant_for_definitive_error(self):
        for status in (400, 408, 429, 500, 503):
            with self.subTest(status=status):
                body = io.BytesIO(b'{"error":"invalid_grant"}')
                error = HTTPError(self.ISSUER, status, "error", {}, body)
                client = self.client(opener=QueueOpener(self.METADATA, error))
                expected = CentralAuthInvalidGrant if status == 400 else CentralAuthUnavailable
                with self.assertRaises(expected):
                    client.refresh("refresh")
                self.assertTrue(body.closed)

    def test_malformed_or_incomplete_response_is_unavailable(self):
        for response in (
            IncompleteRead(b"abc"), b"[", b"\xff", b"[" * 1200 + b"]" * 1200,
            b'{"active":false,"active":true}', b'{"active":true,"principal":NaN}',
            b'{"active":"true"}', b'{}',
            b'{"value":"' + b"x" * (1024 * 1024) + b'"}',
        ):
            with self.subTest(kind=type(response).__name__), self.assertRaises(CentralAuthUnavailable):
                self.client(opener=QueueOpener(self.METADATA, response)).introspect("access")

    def test_truncated_with_parseable_body_is_still_unavailable(self):
        response = FakeResponse({"active": True})
        response.length = 5
        client = self.client(opener=QueueOpener(self.METADATA))
        client.metadata()
        with patch.object(client, "_opener", return_value=response):
            with self.assertRaises(CentralAuthUnavailable):
                client.introspect("access")

    def test_metadata_failure_is_not_an_inactive_token(self):
        client = self.client(opener=QueueOpener({**self.METADATA, "issuer": "wrong"}))
        with self.assertRaises(CentralAuthUnavailable):
            client.introspect("access")

    def test_discovery_cache_expires_and_keeps_validated_endpoint(self):
        updated = {**self.METADATA, "token_endpoint": self.ISSUER + "/new-token"}
        opener = QueueOpener(self.METADATA, updated)
        client = self.client(opener=opener, metadata_ttl_seconds=30)
        with patch("central_auth.time.monotonic", side_effect=[10, 39, 40]):
            client.metadata()["token_endpoint"] = "https://other.example.test"
            self.assertEqual(client.metadata()["token_endpoint"], self.METADATA["token_endpoint"])
            self.assertEqual(client.metadata()["token_endpoint"], updated["token_endpoint"])
        self.assertEqual(len(opener.requests), 2)

    def test_unreadable_error_body_does_not_escape_auth_handling(self):
        body = io.BytesIO()
        error = HTTPError(self.ISSUER, 400, "error", {}, body)
        with patch.object(body, "read", side_effect=IncompleteRead(b"")):
            with self.assertRaises(CentralAuthUnavailable):
                self.client(opener=QueueOpener(self.METADATA, error)).refresh("refresh")
        self.assertTrue(body.closed)

    def test_revoke_requires_successful_response(self):
        for response in ({"error": "server_error"}, {"ok": False}, {"success": False}):
            with self.subTest(response=response), self.assertRaises(CentralAuthUnavailable):
                self.client(opener=QueueOpener(self.METADATA, response)).revoke("refresh")

    def test_malformed_metadata_endpoint_is_rejected_and_not_cached(self):
        for endpoint in (
            "https://[invalid", self.ISSUER + "/token#part", self.ISSUER + "/token\r\n",
            "https://other.example.test/token", None,
        ):
            with self.subTest(endpoint=endpoint):
                opener = QueueOpener({**self.METADATA, "introspection_endpoint": endpoint}, self.METADATA)
                client = self.client(opener=opener)
                with self.assertRaises(CentralAuthRejected):
                    client.metadata()
                self.assertEqual(client.metadata()["introspection_endpoint"], self.ISSUER + "/auth/introspect")

    def test_authorization_preserves_endpoint_query_without_duplicate_oauth_parameters(self):
        endpoint = self.ISSUER + "/authorize?tenant=test"
        client = self.client(opener=QueueOpener({**self.METADATA, "authorization_endpoint": endpoint}))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(client.authorization_url("state", "challenge")).query)
        self.assertEqual(query["tenant"], ["test"])
        self.assertEqual(query["response_type"], ["code"])
        client = self.client(opener=QueueOpener({**self.METADATA, "authorization_endpoint": endpoint + "&state=x"}))
        with self.assertRaises(CentralAuthRejected):
            client.authorization_url("state", "challenge")

    def test_invalid_client_urls_fail_at_startup(self):
        for url in ("https://:443", "https://@auth.example.test", "https://auth.example.test:bad",
                    "https://auth.example.test:65536", "https://auth.example.test/path\n"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.client(issuer=url, opener=QueueOpener())

    def test_invalid_token_fields_are_contract_rejections(self):
        token = {
            "access_token": "token", "refresh_token": "refresh", "token_type": "Bearer",
            "expires_in": 300, "scope": "sms-relay:access",
        }
        for patch_fields in (
            {"expires_in": float("nan")}, {"expires_in": float("inf")}, {"expires_in": 2**64},
            {"access_token": "bad\r\ntoken"}, {"refresh_token": " "},
            {"scope": ["sms-relay:access", {}]},
        ):
            with self.subTest(fields=patch_fields), self.assertRaises(CentralAuthRejected):
                validate_token_response({**token, **patch_fields}, {"sms-relay:access"})

    def test_malformed_principal_never_becomes_a_string_subject(self):
        for subject in (" ", True, ["unexpected"], {"id": "unexpected"}):
            with self.subTest(subject=subject), self.assertRaises(CentralAuthRejected):
                validate_introspection(
                    {"active": True, "principal": {
                        "clientId": "sms-relay-web", "scopes": ["sms-relay:access"], "unionId": subject,
                    }},
                    client_id="sms-relay-web", required_scopes={"sms-relay:access"},
                )

    def test_session_profile_must_be_flat_and_utf8_encodable(self):
        principal = {"id": 27, "clientId": "sms-relay-web", "scopes": ["sms-relay:access"]}

        def validate(**fields):
            return validate_introspection(
                {"active": True, "principal": {**principal, **fields}},
                client_id="sms-relay-web", required_scopes={"sms-relay:access"},
            )

        self.assertEqual(validate(name="\ud800")["name"], "统一认证用户")
        self.assertEqual(validate(avatar={"unexpected": "value"})["avatar"], "")
        profile = validate(name="测试用户 🎉")
        self.assertEqual(profile["subject"], "27")
        self.assertEqual(profile["name"], "测试用户 🎉")

    def test_backchannel_ip_rewrites_transport_without_changing_public_oauth_urls(self) -> None:
        metadata = {
            "issuer": "https://auth.example.test",
            "authorization_endpoint": "https://auth.example.test/oauth/authorize",
            "token_endpoint": "https://auth.example.test/oauth/token",
            "revocation_endpoint": "https://auth.example.test/oauth/revoke",
            "introspection_endpoint": "https://auth.example.test/auth/introspect",
            "code_challenge_methods_supported": ["S256"],
        }
        token = {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "sms-relay:access",
        }
        opener = QueueOpener(metadata, token)
        client = CentralOAuthClient(
            issuer="https://auth.example.test",
            client_id="sms-relay-web",
            audience="sms-relay-api",
            scopes=("sms-relay:access",),
            redirect_uri="https://relay.example.test/sms-relay/auth/callback",
            post_logout_redirect_uri="https://relay.example.test/sms-relay/?auto_sso=off",
            backchannel_ip="139.196.114.210",
            opener=opener,
        )

        authorization_url = client.authorization_url("state", "A" * 43)
        client.exchange_code("authorization-code", "pkce-verifier")

        self.assertEqual(
            urllib.parse.urlsplit(authorization_url).netloc,
            "auth.example.test",
        )
        self.assertEqual(
            opener.requests[0].full_url,
            "https://139.196.114.210/.well-known/oauth-authorization-server",
        )
        self.assertEqual(opener.requests[0].get_header("Host"), "auth.example.test")
        self.assertEqual(
            opener.requests[1].full_url,
            "https://139.196.114.210/oauth/token",
        )
        self.assertEqual(opener.requests[1].get_header("Host"), "auth.example.test")

    def test_backchannel_ip_must_be_a_literal_ip_address(self) -> None:
        with self.assertRaisesRegex(ValueError, "AUTH_BACKCHANNEL_IP"):
            CentralOAuthClient(
                issuer="https://auth.example.test",
                client_id="sms-relay-web",
                audience="sms-relay-api",
                scopes=("sms-relay:access",),
                redirect_uri="https://relay.example.test/sms-relay/auth/callback",
                post_logout_redirect_uri="https://relay.example.test/sms-relay/?auto_sso=off",
                backchannel_ip="proxy.example.test",
            )

    def test_metadata_uses_documented_same_issuer_introspection_fallback(self) -> None:
        client = self.client(opener=QueueOpener(self.METADATA))

        self.assertEqual(
            client.metadata()["introspection_endpoint"],
            "https://auth.example.test/auth/introspect",
        )

    def test_backchannel_requests_use_public_pkce_client_and_fixed_introspection(self) -> None:
        metadata = {
            "issuer": "https://auth.example.test",
            "authorization_endpoint": "https://auth.example.test/oauth/authorize",
            "token_endpoint": "https://auth.example.test/oauth/token",
            "revocation_endpoint": "https://auth.example.test/oauth/revoke",
            "introspection_endpoint": "https://auth.example.test/auth/introspect",
            "code_challenge_methods_supported": ["S256"],
        }
        token = {
            "access_token": "access-token",
            "refresh_token": "refresh-token",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": "sms-relay:access",
        }
        opener = QueueOpener(metadata, token, {"active": False}, b"")
        client = CentralOAuthClient(
            issuer="https://auth.example.test",
            client_id="sms-relay-web",
            audience="sms-relay-api",
            scopes=("sms-relay:access",),
            redirect_uri="https://relay.example.test/sms-relay/auth/callback",
            post_logout_redirect_uri="https://relay.example.test/sms-relay/?auto_sso=off",
            opener=opener,
        )

        client.exchange_code("authorization-code", "pkce-verifier")
        client.introspect("access-token")
        client.revoke("refresh-token")

        token_form = urllib.parse.parse_qs(opener.requests[1].data.decode())
        self.assertEqual(token_form["client_id"], ["sms-relay-web"])
        self.assertEqual(token_form["code_verifier"], ["pkce-verifier"])
        self.assertNotIn("client_secret", token_form)
        self.assertEqual(
            json.loads(opener.requests[2].data),
            {
                "issuer": "https://auth.example.test",
                "audience": "sms-relay-api",
            },
        )
        self.assertEqual(
            opener.requests[2].get_header("Authorization"),
            "Bearer access-token",
        )
        revoke_form = urllib.parse.parse_qs(opener.requests[3].data.decode())
        self.assertEqual(revoke_form["token_type_hint"], ["refresh_token"])
        self.assertNotIn("client_secret", revoke_form)

    def test_token_response_requires_bearer_rotating_refresh_and_exact_scope(self) -> None:
        valid = validate_token_response(
            {
                "access_token": "access",
                "refresh_token": "refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "sms-relay:access",
            },
            {"sms-relay:access"},
        )
        self.assertEqual(valid["expires_in"], 3600)
        self.assertEqual(
            validate_token_response(valid, {"sms-relay:access"})["scopes"],
            ["sms-relay:access"],
        )

        invalid_responses = [
            {"refresh_token": "refresh", "token_type": "Bearer", "expires_in": 3600},
            {
                "access_token": "access",
                "refresh_token": "refresh",
                "token_type": "mac",
                "expires_in": 3600,
                "scope": "sms-relay:access",
            },
            {
                "access_token": "access",
                "refresh_token": "refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "other:scope",
            },
        ]
        for response in invalid_responses:
            with self.subTest(response=response), self.assertRaises(CentralAuthRejected):
                validate_token_response(response, {"sms-relay:access"})

    def test_introspection_returns_stable_subject_and_rejects_wrong_contract(self) -> None:
        principal = validate_introspection(
            {
                "active": True,
                "principal": {
                    "id": "fallback-id",
                    "unionId": "union-id",
                    "openId": "ou_test",
                    "clientId": "sms-relay-web",
                    "scopes": ["sms-relay:access"],
                    "name": "测试用户",
                },
            },
            client_id="sms-relay-web",
            required_scopes={"sms-relay:access"},
        )
        self.assertEqual(principal["subject"], "union-id")
        self.assertEqual(principal["open_id"], "ou_test")

        for response in (
            {"active": False},
            {"active": True, "principal": {"clientId": "sms-relay-web", "scopes": []}},
            {
                "active": True,
                "principal": {
                    "id": "id",
                    "clientId": "wrong-client",
                    "scopes": ["sms-relay:access"],
                },
            },
        ):
            with self.subTest(response=response), self.assertRaises(CentralAuthRejected):
                validate_introspection(
                    response,
                    client_id="sms-relay-web",
                    required_scopes={"sms-relay:access"},
                )


if __name__ == "__main__":
    unittest.main()
