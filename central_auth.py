from __future__ import annotations

import ipaddress
import json
import threading
import time
from http.client import HTTPException
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import SplitResult, parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_MAX_RESPONSE_BYTES = 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    """Only the validated issuer endpoints may handle backchannel requests."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class CentralAuthError(RuntimeError):
    """Base error that never contains credentials or OAuth material."""


class CentralAuthUnavailable(CentralAuthError):
    """The authorization server could not make a reliable decision."""


class CentralAuthRejected(CentralAuthError):
    """The authorization server response violates the client contract."""

    def __init__(self, reason: str, *, error_code: str = ""):
        super().__init__(reason)
        self.error_code = error_code


class CentralAuthInvalidGrant(CentralAuthRejected):
    def __init__(self) -> None:
        super().__init__("invalid_grant", error_code="invalid_grant")


def _visible_ascii(value: Any) -> bool:
    return (
        isinstance(value, str) and bool(value) and value.isascii()
        and value.isprintable() and " " not in value
    )


def _string_set(value: Any) -> set[str]:
    if isinstance(value, str):
        value = value.split()
    if isinstance(value, list) and all(_visible_ascii(item) for item in value):
        return set(value)
    return set()


def _https_url(value: str) -> SplitResult:
    # urlsplit would silently drop tabs and line breaks from an invalid URL.
    if not _visible_ascii(value) or "#" in value or "\\" in value:
        raise ValueError("invalid HTTPS URL")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.netloc.endswith(":")
        or parsed.port == 0
    ):
        raise ValueError("invalid HTTPS URL")
    return parsed


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate JSON key")
    return result


def _invalid_json_number(_value: str) -> None:
    raise ValueError("non-finite JSON number")


def _read_response(response: Any, limit: int) -> bytes:
    raw = response.read(limit + 1)
    # HTTPResponse.read(n) may return short data without raising IncompleteRead.
    remaining = getattr(response, "length", None)
    if len(raw) > limit or (isinstance(remaining, int) and remaining > 0):
        raise CentralAuthUnavailable("authorization_server_invalid_response")
    return raw


def _response_object(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_json_number
        )
    except (ValueError, RecursionError):
        raise CentralAuthUnavailable("authorization_server_invalid_response") from None
    if not isinstance(parsed, dict):
        raise CentralAuthUnavailable("authorization_server_invalid_response")
    return parsed


def validate_token_response(
    response: Any,
    required_scopes: set[str],
) -> dict[str, Any]:
    if not isinstance(response, dict):
        raise CentralAuthRejected("invalid_token_response")
    access_token = response.get("access_token")
    refresh_token = response.get("refresh_token")
    token_type = response.get("token_type")
    expires_in = response.get("expires_in")
    if not _visible_ascii(access_token):
        raise CentralAuthRejected("missing_access_token")
    if not _visible_ascii(refresh_token):
        raise CentralAuthRejected("missing_refresh_token")
    if not isinstance(token_type, str) or token_type.lower() != "bearer":
        raise CentralAuthRejected("invalid_token_type")
    if isinstance(expires_in, bool) or not isinstance(expires_in, (int, float)):
        raise CentralAuthRejected("invalid_token_expiry")
    # Leave room for the current Unix timestamp in SQLite's signed INTEGER.
    if not 1 <= expires_in < 2**62:
        raise CentralAuthRejected("invalid_token_expiry")
    expires_in = int(expires_in)
    scope_value = response.get("scope") if "scope" in response else response.get("scopes")
    granted_scopes = _string_set(scope_value)
    if not required_scopes.issubset(granted_scopes):
        raise CentralAuthRejected("missing_required_scope")
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "scopes": sorted(granted_scopes),
    }


def validate_introspection(
    response: Any,
    *,
    client_id: str,
    required_scopes: set[str],
) -> dict[str, Any]:
    if not isinstance(response, dict) or response.get("active") is not True:
        raise CentralAuthRejected("inactive_token")
    principal = response.get("principal")
    if not isinstance(principal, dict):
        raise CentralAuthRejected("invalid_principal")
    if principal.get("clientId") != client_id:
        raise CentralAuthRejected("wrong_client")
    scopes = _string_set(principal.get("scopes"))
    if not required_scopes.issubset(scopes):
        raise CentralAuthRejected("missing_required_scope")
    subject = principal.get("unionId") or principal.get("id")
    if type(subject) is int and subject > 0:
        subject = str(subject)
    if not isinstance(subject, str) or not subject.strip() or not subject.isprintable():
        raise CentralAuthRejected("missing_stable_subject")
    def profile_text(key: str, default: str = "") -> str:
        # Optional fields may be absent, structured, or contain escaped UTF-16
        # surrogates that cannot be stored as SQLite TEXT.
        value = principal.get(key)
        if key.endswith("Id") and type(value) is int:
            return str(value)
        if not isinstance(value, str) or not value:
            return default
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return default
        return value

    return {
        "subject": subject,
        "principal_id": profile_text("principalId"),
        "union_id": profile_text("unionId"),
        "open_id": profile_text("openId"),
        "name": profile_text("name", "统一认证用户")[:128],
        "avatar": profile_text("avatar")[:2048],
        "scopes": sorted(scopes),
    }


class CentralOAuthClient:
    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        audience: str,
        scopes: tuple[str, ...],
        redirect_uri: str,
        post_logout_redirect_uri: str,
        backchannel_ip: str = "",
        timeout: float = 10.0,
        metadata_ttl_seconds: int = 300,
        opener: Callable[..., Any] | None = None,
    ):
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self.audience = audience
        self.scopes = tuple(dict.fromkeys(scopes))
        self.redirect_uri = redirect_uri
        self.post_logout_redirect_uri = post_logout_redirect_uri
        self.backchannel_ip = backchannel_ip.strip()
        self.timeout = timeout
        self.metadata_ttl_seconds = max(metadata_ttl_seconds, 1)
        self._opener = opener if opener is not None else build_opener(_NoRedirect).open
        self._metadata: dict[str, Any] | None = None
        self._metadata_expires_at = 0.0
        self._metadata_lock = threading.Lock()
        self._validate_configuration()

    def _validate_configuration(self) -> None:
        try:
            _https_url(self.issuer)
        except ValueError:
            raise ValueError("AUTH_ISSUER must be an HTTPS URL") from None
        if "?" in self.issuer:
            raise ValueError("AUTH_ISSUER must be an HTTPS URL")
        if (
            not self.client_id.strip() or not self.audience.strip()
            or not self.scopes or not all(_visible_ascii(scope) for scope in self.scopes)
        ):
            raise ValueError("central OAuth client configuration is incomplete")
        if self.backchannel_ip:
            try:
                self.backchannel_ip = str(ipaddress.ip_address(self.backchannel_ip))
            except ValueError as exc:
                raise ValueError(
                    "AUTH_BACKCHANNEL_IP must be a literal IP address"
                ) from exc
        for name, value in (
            ("AUTH_REDIRECT_URI", self.redirect_uri),
            ("AUTH_POST_LOGOUT_REDIRECT_URI", self.post_logout_redirect_uri),
        ):
            try:
                _https_url(value)
            except ValueError:
                raise ValueError(f"{name} must be an HTTPS URL without a fragment") from None
            if name == "AUTH_REDIRECT_URI" and "?" in value:
                raise ValueError("AUTH_REDIRECT_URI must not contain a query")

    def _request(
        self,
        url: str,
        *,
        method: str = "GET",
        form: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        expect_json: bool = True,
    ) -> dict[str, Any]:
        transport_url, transport_host = self._transport_url(url)
        request_headers = {
            "Accept": "application/json",
            "User-Agent": "sms-relay-central-oauth/1.0",
            **(headers or {}),
        }
        if transport_host:
            request_headers["Host"] = transport_host
        body = None
        if form is not None:
            body = urlencode(form).encode("ascii")
            request_headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = Request(
            transport_url,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            with self._opener(request, timeout=self.timeout) as response:
                raw = _read_response(response, _MAX_RESPONSE_BYTES)
        except HTTPError as exc:
            try:
                with exc:
                    # A transient failure never proves a grant has been revoked.
                    if not 400 <= exc.code < 500 or exc.code in {408, 429}:
                        raise CentralAuthUnavailable("authorization_server_unavailable") from None
                    if exc.code == 400 and form is not None:
                        error = _response_object(_read_response(exc, 4096)).get("error")
                        if error == "invalid_grant":
                            raise CentralAuthInvalidGrant() from None
            except (HTTPException, OSError, ValueError):
                raise CentralAuthUnavailable("authorization_server_unavailable") from None
            raise CentralAuthRejected("authorization_server_rejected_request") from None
        except (HTTPException, OSError, ValueError):
            raise CentralAuthUnavailable("authorization_server_unavailable") from None
        if not expect_json and not raw:
            return {}
        parsed = _response_object(raw)
        if parsed.get("error") or parsed.get("ok") is False or parsed.get("success") is False:
            raise CentralAuthUnavailable("authorization_server_invalid_response")
        return parsed

    def _transport_url(self, url: str) -> tuple[str, str]:
        if not self.backchannel_ip:
            return url, ""
        issuer = urlsplit(self.issuer)
        endpoint = urlsplit(url)
        if endpoint.scheme != issuer.scheme or endpoint.netloc != issuer.netloc:
            raise CentralAuthRejected("invalid_backchannel_endpoint")
        address = self.backchannel_ip
        if ":" in address:
            address = f"[{address}]"
        if issuer.port and issuer.port != 443:
            address = f"{address}:{issuer.port}"
        return (
            urlunsplit(
                (
                    endpoint.scheme,
                    address,
                    endpoint.path,
                    endpoint.query,
                    "",
                )
            ),
            issuer.netloc,
        )

    def metadata(self) -> dict[str, Any]:
        with self._metadata_lock:
            now = time.monotonic()
            if self._metadata is not None and now < self._metadata_expires_at:
                return dict(self._metadata)
            metadata = self._request(
                self.issuer + "/.well-known/oauth-authorization-server"
            )
            if metadata.get("issuer") != self.issuer:
                raise CentralAuthRejected("metadata_issuer_mismatch")
            required = (
                "authorization_endpoint",
                "token_endpoint",
                "revocation_endpoint",
            )
            metadata.setdefault(
                "introspection_endpoint", self.issuer + "/auth/introspect"
            )
            issuer_origin = urlsplit(self.issuer)[:2]
            for name in (*required, "introspection_endpoint"):
                try:
                    parsed = _https_url(metadata.get(name, ""))
                except ValueError:
                    raise CentralAuthRejected("invalid_metadata_endpoint") from None
                if parsed[:2] != issuer_origin:
                    raise CentralAuthRejected("invalid_metadata_endpoint")
            methods = metadata.get("code_challenge_methods_supported")
            if not isinstance(methods, list) or "S256" not in methods:
                raise CentralAuthRejected("pkce_s256_not_supported")
            self._metadata = metadata
            self._metadata_expires_at = now + self.metadata_ttl_seconds
            return dict(metadata)

    def authorization_url(self, state: str, code_challenge: str) -> str:
        endpoint = urlsplit(self.metadata()["authorization_endpoint"])
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        if params.keys() & parse_qs(endpoint.query, keep_blank_values=True).keys():
            raise CentralAuthRejected("duplicate_authorization_parameter")
        query = "&".join(filter(None, (endpoint.query, urlencode(params))))
        return endpoint._replace(query=query).geturl()

    def exchange_code(self, code: str, verifier: str) -> dict[str, Any]:
        response = self._request(
            str(self.metadata()["token_endpoint"]),
            method="POST",
            form={
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "code": code,
                "code_verifier": verifier,
            },
        )
        return validate_token_response(response, set(self.scopes))

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        response = self._request(
            str(self.metadata()["token_endpoint"]),
            method="POST",
            form={
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "refresh_token": refresh_token,
            },
        )
        return validate_token_response(response, set(self.scopes))

    def introspect(self, access_token: str) -> dict[str, Any]:
        try:
            endpoint = self.metadata()["introspection_endpoint"]
        except CentralAuthRejected:
            # Discovery failures say nothing about an existing session.
            raise CentralAuthUnavailable("authorization_server_invalid_metadata") from None
        response = self._request(
            endpoint,
            method="POST",
            payload={"issuer": self.issuer, "audience": self.audience},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if not isinstance(response.get("active"), bool):
            raise CentralAuthUnavailable("authorization_server_invalid_response")
        return response

    def revoke(self, refresh_token: str) -> None:
        self._request(
            str(self.metadata()["revocation_endpoint"]),
            method="POST",
            form={
                "client_id": self.client_id,
                "token": refresh_token,
                "token_type_hint": "refresh_token",
            },
            expect_json=False,
        )
