"""Verification of tokens signed by a kumiho-db runtime (the "native" trust).

A tenant whose data lives on kumiho-db does not get a control-plane JWT from
the OAuth token endpoint. The control plane asks the tenant's runtime to sign
one (``issueCoreAccessToken``), and the runtime signs a closed, short-lived
identity token (``kumiho-db-control`` ``issuer.rs``)::

    header  {"alg": "ES256", "kid": <runtime kid>, "typ": "JWT"}
    claims  {"iss": <runtime issuer>, "aud": "kumiho-db", "ver": 2,
             "sub": <native principal id>, "tenant_id": <tenant>,
             "roles": [], "iat": <s>, "exp": <s, at most iat + 900>,
             "type": "user" | "service_token"}

This module is a second, separate trust for exactly that token. It is off
unless ``KUMIHO_NATIVE_ISSUER`` and ``KUMIHO_NATIVE_JWKS_URL`` are both set, it
has its own key cache, and nothing it verifies is ever looked up in the control
plane's key set (or the reverse). The rules are the runtime's own verifier's
(``kumiho-db-app`` ``auth/claims.rs``), so a token accepted here is one the
runtime will also accept when the request is forwarded to it, and no other.

What the token does **not** carry, and what that means here
-----------------------------------------------------------
There is no ``scope``, ``client_id``, ``resource`` or ``token_use`` claim, and
the audience is the data plane (``kumiho-db``), not this server. So, unlike a
control-plane ``mcp_access`` token:

* this server cannot tell a token granted to an MCP connector from any other
  token the runtime signed for the same principal and tenant (a CLI or SDK
  login, an exchanged API key), and
* it cannot enforce the scope the user consented to: the principal is given
  the ``memory`` scope because the runtime authorizes every call by the
  principal's own membership, the same way a dashboard API key is.

Both are properties of the token, not of this check, and can only be closed by
the runtime signing an audience or resource this server can require. What is
enforced here is everything the token does state, exactly: issuer, key set,
algorithm, audience, version, the closed claim set (a token carrying any claim
the runtime does not issue is refused), a lifetime of at most 900 seconds, and
``Authorization: Bearer`` as the only way to present it.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import time
from typing import Any, Dict, Optional

import httpx
import jwt

from .auth import AuthError, JwksCache, Principal
from .settings import NATIVE_AUDIENCE, REQUIRED_SCOPE, Settings

logger = logging.getLogger("kumiho.cloud_mcp.native_auth")

NATIVE_VERSION = 2
#: The runtime never signs for longer (``issuer.rs``: ``ttl_seconds`` in 1..=900).
MAX_LIFETIME_SECONDS = 900
#: How far ahead of this clock ``iat`` and ``nbf`` may be (``claims.rs``,
#: ``IAT_FUTURE_SKEW_SECONDS``). ``exp`` has no allowance.
FUTURE_SKEW_SECONDS = 30
MAX_TOKEN_BYTES = 16_384
MAX_OPTIONAL_TEXT_BYTES = 1024
MAX_ROLES = 16
MAX_ROLE_BYTES = 64

_ALGORITHM = "ES256"
_HEADER_FIELDS = frozenset({"alg", "kid", "typ"})
_REQUIRED_CLAIMS = ("iss", "aud", "ver", "sub", "tenant_id", "roles", "iat", "exp")
_OPTIONAL_TEXT_CLAIMS = ("jti", "tenant_slug", "tenant_tier", "email", "name")
_OPTIONAL_UNSIGNED_CLAIMS = ("nbf", "policy_version", "policy_epoch")
#: ``claims.rs`` denies unknown fields; so does this verifier.
_ALLOWED_CLAIMS = frozenset(
    _REQUIRED_CLAIMS + _OPTIONAL_TEXT_CLAIMS + _OPTIONAL_UNSIGNED_CLAIMS + ("type",)
)
#: The engine id rule (``keys::valid_id``).
_ENGINE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_KID = re.compile(r"[\x21-\x7e]{1,128}")
_COMPACT_JWS = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
#: An approval is recorded under an ``op.`` id; a token never is one.
_OPERATOR_PREFIX = "op."


def _invalid(description: str) -> AuthError:
    return AuthError("invalid_token", description, token_present=True)


def _unsigned(value: Any) -> bool:
    """A JSON non-negative integer: not a bool, a float or a numeric string."""
    return type(value) is int and value >= 0


def _unverified_payload(token: str) -> Optional[Dict[str, Any]]:
    """The claims as written, for *routing only*. Nothing here is trusted."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    try:
        raw = base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))
        payload = json.loads(raw)
    except (ValueError, binascii.Error, UnicodeDecodeError, RecursionError):
        return None
    return payload if isinstance(payload, dict) else None


class NativeTokenVerifier:
    """Authenticates tokens of one kumiho-db issuer against that issuer's keys."""

    def __init__(
        self,
        settings: Settings,
        *,
        issuer: Optional[str] = None,
        jwks_url: Optional[str] = None,
    ) -> None:
        """The first trust of ``settings``, or the one named by ``issuer`` and
        ``jwks_url`` (both, for the optional second runtime)."""
        if not settings.native_enabled:
            raise ValueError("kumiho-db token trust is not configured")
        if (issuer is None) != (jwks_url is None):
            raise ValueError("a kumiho-db issuer and its key set are given together")
        self.issuer: str = issuer or settings.native_issuer or ""
        #: When both issuers are one URL, the issuer alone selects nothing.
        self._shares_issuer_url = self.issuer == settings.issuer
        self.jwks = JwksCache(
            jwks_url or settings.native_jwks_url or "",
            ttl=settings.jwks_cache_seconds,
            cooldown=settings.jwks_refresh_cooldown_seconds,
            timeout=settings.http_timeout_seconds,
            label="kumiho-db",
        )

    def attach(self, client: httpx.AsyncClient) -> None:
        self.jwks.attach(client)

    # -- selection -------------------------------------------------------
    def claims_token(self, token: str) -> bool:
        """Whether ``token`` must be judged by this trust and by no other.

        Decided by the token's issuer, compared exactly. This reads unverified
        claims, which is safe because it only picks *which* verifier runs: each
        verifier then demands a signature from its own key set and its own
        audience, so naming the other issuer can only get a token refused.

        If the runtimes sign under the control plane's issuer URL, the issuer
        selects nothing, and the audience the two formats can never share
        (``kumiho-db`` exactly, here; :func:`settings._native_trust` forbids it
        as the control-plane audience) decides instead.
        """
        payload = _unverified_payload(token)
        if payload is None or payload.get("iss") != self.issuer:
            return False
        if self._shares_issuer_url:
            return payload.get("aud") == NATIVE_AUDIENCE
        return True

    # -- verification ----------------------------------------------------
    async def authenticate(self, token: str, source: str) -> Principal:
        if source != "bearer":
            # x-api-key is the dashboard API-key header. An API key is a
            # control-plane JWT and takes the introspected path.
            raise _invalid("a kumiho-db token must be presented as a Bearer token")
        claims = await self._verify(token)
        return self._principal(token, claims)

    async def _verify(self, token: str) -> Dict[str, Any]:
        if len(token.encode()) > MAX_TOKEN_BYTES or not _COMPACT_JWS.fullmatch(token):
            raise _invalid("not a JWT")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise _invalid("not a JWT") from exc

        kid = header.get("kid")
        if (
            header.get("alg") != _ALGORITHM
            or not isinstance(kid, str)
            or not _KID.fullmatch(kid)
            or header.get("typ", "JWT") != "JWT"
            or not set(header) <= _HEADER_FIELDS
        ):
            raise _invalid("unsupported token header")

        # Always by kid, always from this issuer's own set: no single-key guess.
        key = await self.jwks.get_key(kid)
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=[_ALGORITHM],
                audience=NATIVE_AUDIENCE,
                issuer=self.issuer,
                # iat and nbf get the runtime's bounded skew below; PyJWT's own
                # leeway would also soften exp, which must stay exact.
                options={
                    "require": ["exp", "iss", "aud", "iat", "sub"],
                    "verify_iat": False,
                    "verify_nbf": False,
                },
            )
        except jwt.ExpiredSignatureError as exc:
            raise _invalid("token expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise _invalid("wrong audience") from exc
        except jwt.InvalidIssuerError as exc:
            raise _invalid("wrong issuer") from exc
        except jwt.PyJWTError as exc:
            raise _invalid("signature verification failed") from exc

        self._check_claims(claims)
        return claims

    def _check_claims(self, claims: Dict[str, Any]) -> None:
        unknown = sorted(set(claims) - _ALLOWED_CLAIMS)
        if unknown:
            raise _invalid("token carries a claim a kumiho-db runtime does not issue")
        if any(name not in claims for name in _REQUIRED_CLAIMS):
            raise _invalid("token is missing a required claim")
        # PyJWT accepts a list audience that merely contains the value, and
        # compares numbers loosely. The runtime's types are exact.
        if claims["iss"] != self.issuer or claims["aud"] != NATIVE_AUDIENCE:
            raise _invalid("wrong issuer or audience")
        if type(claims["ver"]) is not int or claims["ver"] != NATIVE_VERSION:
            raise _invalid("unsupported token version")

        for name in ("sub", "tenant_id"):
            value = claims[name]
            if not isinstance(value, str) or not _ENGINE_ID.fullmatch(value):
                raise _invalid(f"token has an invalid {name}")
        if claims["sub"].startswith(_OPERATOR_PREFIX):
            raise _invalid("token has an invalid sub")

        roles = claims["roles"]
        if (
            not isinstance(roles, list)
            or len(roles) > MAX_ROLES
            or any(
                not isinstance(role, str) or not role or len(role.encode()) > MAX_ROLE_BYTES
                for role in roles
            )
        ):
            raise _invalid("token has invalid roles")

        iat, exp = claims["iat"], claims["exp"]
        if not _unsigned(iat) or not _unsigned(exp):
            raise _invalid("token has invalid timestamps")
        now = int(time.time())
        if (
            exp <= now
            or exp <= iat
            or exp - iat > MAX_LIFETIME_SECONDS
            or iat > now + FUTURE_SKEW_SECONDS
        ):
            raise _invalid("token lifetime is not acceptable")
        nbf = claims.get("nbf")
        if nbf is not None and (
            not _unsigned(nbf) or nbf > now + FUTURE_SKEW_SECONDS or nbf > exp
        ):
            raise _invalid("token lifetime is not acceptable")

        for name in _OPTIONAL_TEXT_CLAIMS:
            value = claims.get(name)
            if value is not None and (
                not isinstance(value, str) or len(value.encode()) > MAX_OPTIONAL_TEXT_BYTES
            ):
                raise _invalid(f"token has an invalid {name}")
        for name in ("policy_version", "policy_epoch"):
            value = claims.get(name)
            if value is not None and not _unsigned(value):
                raise _invalid(f"token has an invalid {name}")
        if claims.get("type") not in (None, "user", "service_token"):
            raise _invalid("unsupported principal type")

    def _principal(self, token: str, claims: Dict[str, Any]) -> Principal:
        subject = claims["sub"]
        # A kumiho-db principal is (kind, id): the same id may exist as a user
        # and as a service. Keep them apart the way the API-key path does.
        service = claims.get("type") == "service_token"
        return Principal(
            tenant_id=claims["tenant_id"],
            user_id=f"service:{subject}" if service else subject,
            token=token,
            kind="native",
            token_id=claims.get("jti"),
            # The token names no client, and its tenant id is the routing hint:
            # a slug or region carried in a token is not authority for either.
            client_id=None,
            tenant_slug=None,
            region_code=None,
            expires_at=float(claims["exp"]),
            # See the module docstring: the token states no scope.
            scopes=[REQUIRED_SCOPE],
            claims=claims,
        )


__all__ = ["NativeTokenVerifier", "MAX_LIFETIME_SECONDS", "FUTURE_SKEW_SECONDS"]
