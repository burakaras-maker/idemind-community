# SPDX-License-Identifier: MPL-2.0
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""OAuth resource-server verification. The configured identity provider owns login/PKCE."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx
import jwt
from mcp.server.auth.provider import AccessToken

from .account import run_blocking

SCOPES = ["design:read", "design:write", "design:memory"]


def https_url(value: str, name: str) -> str:
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"{name} must be an absolute HTTPS URL without credentials, query or fragment")
    return value


def tenant_for(issuer: str, subject: str) -> str:
    """Account isolation is based on verified identity, never a tool argument or email."""
    return hashlib.sha256(json.dumps([issuer, subject], separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class AuthConfig:
    issuer: str
    audience: str
    jwks_url: str

    def __post_init__(self):
        for name in ("issuer", "audience", "jwks_url"):
            https_url(getattr(self, name), name)


@dataclass(frozen=True)
class VerifiedCredentialContext:
    """Request-local evidence emitted only after the configured verifier succeeds."""
    verifier: object = field(repr=False)
    token: str = field(repr=False)
    tenant_id: str
    scopes: frozenset[str]
    issued_at: float
    expires_at: float
    issuer: str
    resource: str


class MCPAccessVerifier:
    """MCP admission is distinct from account-web identity verification."""

    def __init__(self, account_verifier, hold_check):
        self.account_verifier = account_verifier
        self.hold_check = hold_check

    async def verify_token(self, token):
        verified = await self.account_verifier.verify_token(token)
        if verified is None or await run_blocking(self.hold_check, verified.subject):
            return None
        return verified


class JWTVerifier:
    """RS256 only, pinned issuer/audience/JWKS; bounded cache and no token-directed fetches."""

    def __init__(self, config: AuthConfig, *, transport=None, revocation_check=None):
        self.config = config
        self.transport = transport
        self.revocation_check = revocation_check
        self._keys: dict = {}
        self._expires = 0.0
        self._last_fetch = 0.0
        self._lock = asyncio.Lock()

    async def _key(self, kid: str):
        async with self._lock:
            now = time.monotonic()
            if now < self._expires and kid in self._keys:
                return self._keys[kid]
            # Unknown kids cannot force unlimited outbound requests. Rotation is retried after 30s.
            if now - self._last_fetch < 30:
                return None
            self._last_fetch = now
            async with httpx.AsyncClient(timeout=5, follow_redirects=False, transport=self.transport,
                                         trust_env=False) as client:
                async with client.stream("GET", self.config.jwks_url) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > 131072:
                            return None
            document = json.loads(body)
            if not isinstance(document, dict):
                return None
            entries = document.get("keys", [])
            if not isinstance(entries, list) or len(entries) > 32:
                return None
            keys = {}
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("kty") != "RSA" or entry.get("use", "sig") != "sig":
                    continue
                key_ops = entry.get("key_ops", ["verify"])
                if not isinstance(key_ops, list) or entry.get("alg", "RS256") != "RS256" or "verify" not in key_ops:
                    continue
                entry_kid = entry.get("kid")
                if not isinstance(entry_kid, str) or not entry_kid or entry_kid in keys:
                    return None
                keys[entry_kid] = jwt.PyJWK.from_dict(entry, algorithm="RS256").key
            self._keys, self._expires = keys, now + 300
            return keys.get(kid)

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await self.verify_token_context(token)
        return verified[0] if verified is not None else None

    async def verify_token_context(self, token: str):
        if not isinstance(token, str) or len(token) > 16384:
            return None
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            if header.get("alg") != "RS256" or not isinstance(kid, str) or not 1 <= len(kid) <= 200:
                return None
            key = await self._key(kid)
            if key is None:
                return None
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.config.audience,
                                issuer=self.config.issuer,
                                options={"require": ["exp", "iat", "iss", "aud", "sub"]})
            subject = claims["sub"]
            if not isinstance(subject, str) or not 1 <= len(subject) <= 512:
                return None
            if (isinstance(claims["iat"], bool) or isinstance(claims["exp"], bool)
                    or not isinstance(claims["iat"], (int, float)) or not isinstance(claims["exp"], (int, float))
                    or claims["exp"] <= claims["iat"] or claims["exp"] - claims["iat"] > 3600):
                return None
            tenant_id = tenant_for(self.config.issuer, subject)
            if self.revocation_check and await run_blocking(self.revocation_check, tenant_id, claims["iat"]):
                return None
            raw_scope = claims.get("scope", "")
            if not isinstance(raw_scope, str):
                return None
            scopes = [scope for scope in raw_scope.split() if scope in SCOPES]
            if "design:read" not in scopes:
                return None
            # client_id is not used for tenancy: distinct people can use the same OAuth client.
            access = AccessToken(token=token, client_id=str(claims.get("client_id", claims.get("azp", ""))),
                                 subject=tenant_id, scopes=scopes,
                                 expires_at=int(claims["exp"]), resource=self.config.audience)
            context = VerifiedCredentialContext(self, token, tenant_id, frozenset(scopes),
                float(claims["iat"]), float(claims["exp"]), self.config.issuer, self.config.audience)
            return access, context
        except (jwt.PyJWTError, httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError):
            return None


def project_verified_identity(context, verifier):
    """Review-only projection of an already-verified request-local identity.

    This internal helper is not a tool/route. Never accept its arguments from
    model/HTTP payloads, token decoding, a session cache or database records.
    It does not reverify a token, grant access or attest a selected database.
    Any future caller must obtain context from this request's existing trusted
    verify_token_context result after normal admission/hold checks succeed.
    """
    refused = {"ok": False, "error": {"code": "identity_context_unavailable"}}
    # Exact production verifier/context types only; no custom/local substitutes.
    if (type(verifier) is not JWTVerifier or
            type(context) is not VerifiedCredentialContext or
            type(verifier.config) is not AuthConfig or context.verifier is not verifier):
        return refused
    if (context.issuer != verifier.config.issuer or
            context.resource != verifier.config.audience or
            type(context.scopes) is not frozenset or "design:read" not in context.scopes or
            type(context.tenant_id) is not str or len(context.tenant_id) != 64 or
            any(c not in "0123456789abcdef" for c in context.tenant_id)):
        return refused
    # Obtain the projection time here; no caller-supplied clock or JWT claim dump.
    now = time.time()
    times = (now, context.issued_at, context.expires_at)
    if (any(type(value) not in (int, float) or
            not (-float("inf") < value < float("inf")) for value in times) or
            not context.issued_at <= now < context.expires_at or
            not 0 < context.expires_at - context.issued_at <= 3600):
        return refused
    return {"ok": True, "data": {
        "schema_version": 1,
        "tenant_id": context.tenant_id,
        "source": "verified_request_credential_context_v1",
        "observed_at_unix_seconds": int(now),
        "credential_expires_at_unix_seconds": int(context.expires_at),
        "backend_binding": "not_attested",
        "authorizes_execution": False,
    }}
