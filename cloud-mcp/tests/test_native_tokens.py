"""The second, opt-in trust: tokens signed by a kumiho-db runtime ("native").

A tenant whose data lives on kumiho-db gets its OAuth access token from the
runtime, not from the control plane: another issuer, another JWKS, audience
``kumiho-db``, ``ver`` 2 and a closed claim set with no ``token_use``,
``scope``, ``client_id`` or ``resource``. These tests pin three things:

* nothing changes while the native issuer is not configured;
* a native token is verified only with the native key set and a control-plane
  token only with the control plane's, in both directions;
* every claim the runtime guarantees is required, exactly.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Dict, Optional

import httpx
import jwt
import pytest
from conftest import (
    INTERNAL_KEY,
    ISSUER,
    KID,
    MCP_HEADERS,
    PUBLIC_URL,
    FakeControlPlane,
    KeyPair,
    base_claims,
    client_for,
    rpc,
    service_claims,
)
from stub_server import build_stub_server

from kumiho_cloud_mcp.app import create_app
from kumiho_cloud_mcp.settings import load_settings

pytestmark = pytest.mark.anyio

NATIVE_ISSUER = "https://db1.test"
NATIVE_JWKS_URL = "https://db1.test/.well-known/jwks.json"
NATIVE_KID = "kdb-key-1"
NATIVE_TENANT = "0b6f6c2e-1111-4222-8333-444455556666"
NATIVE_SUB = "u.7f3a9c"
NATIVE_TARGET = "db1.test:443"

BASE_ENV = {
    "KUMIHO_MCP_PUBLIC_URL": PUBLIC_URL,
    "KUMIHO_AS_ISSUER": ISSUER,
    "KUMIHO_JWKS_URL": f"{ISSUER}/.well-known/kumiho-jwks.json",
    "KUMIHO_CONTROL_PLANE_URL": ISSUER,
    "KUMIHO_CONTROL_PLANE_INTERNAL_KEY": INTERNAL_KEY,
    "KUMIHO_MCP_HOSTED": "1",
    "KUMIHO_MCP_JSON_RESPONSE": "1",
    "KUMIHO_MCP_ENABLE_SSE": "0",
    "KUMIHO_MCP_LOG_LEVEL": "CRITICAL",
    "KUMIHO_MCP_JWKS_COOLDOWN_SECONDS": "0",
}
NATIVE_ENV = {
    **BASE_ENV,
    "KUMIHO_NATIVE_ISSUER": NATIVE_ISSUER,
    "KUMIHO_NATIVE_JWKS_URL": NATIVE_JWKS_URL,
}


def native_claims(**overrides: Any) -> Dict[str, Any]:
    """Exactly what ``kumiho-db-control`` signs (issuer.rs ``Claims``)."""
    now = int(time.time())
    claims: Dict[str, Any] = {
        "iss": NATIVE_ISSUER,
        "aud": "kumiho-db",
        "sub": NATIVE_SUB,
        "tenant_id": NATIVE_TENANT,
        "roles": [],
        "ver": 2,
        "iat": now,
        "exp": now + 900,
        "type": "user",
    }
    claims.update(overrides)
    return claims


def without(claims: Dict[str, Any], name: str) -> Dict[str, Any]:
    return {key: value for key, value in claims.items() if key != name}


class FakeWorld(FakeControlPlane):
    """The control plane plus one kumiho-db runtime's public JWKS."""

    def __init__(self, keypair: KeyPair, native: KeyPair) -> None:
        super().__init__(keypair)
        self.native_published = [native]
        self.native_jwks_calls = 0
        self.native_jwks_status = 200
        self.discovery_requests: list = []

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "db1.test":
            if request.url.path != "/.well-known/jwks.json":
                return httpx.Response(404, json={"error": "unmapped"})
            self.native_jwks_calls += 1
            if self.native_jwks_status != 200:
                return httpx.Response(self.native_jwks_status, json={"error": "down"})
            return httpx.Response(200, json={"keys": [k.jwk for k in self.native_published]})
        if request.url.path.endswith("/api/discovery/tenant"):
            self.discovery_calls += 1
            body = json.loads(request.content or b"{}")
            authorization = request.headers.get("authorization", "")
            self.discovery_requests.append((body, authorization))
            token = authorization.removeprefix("Bearer ")
            if jwt.decode(token, options={"verify_signature": False}).get("ver") == 2:
                # The shape `nativeDiscovery.ts` answers with.
                return httpx.Response(
                    200,
                    json={
                        "tenant_id": NATIVE_TENANT,
                        "tenant_name": None,
                        "roles": ["owner"],
                        "region": {
                            "region_code": "test-1",
                            "server_url": "https://db1.test",
                            "grpc_authority": NATIVE_TARGET,
                            "http_url": "https://db1.test",
                        },
                    },
                )
            self.discovery_calls -= 1
        return super()._handle(request)


@pytest.fixture(scope="session")
def native_keypair() -> KeyPair:
    return KeyPair(NATIVE_KID)


@pytest.fixture
def world(keypair, native_keypair) -> FakeWorld:
    return FakeWorld(keypair, native_keypair)


@pytest.fixture
def native_settings():
    return load_settings(NATIVE_ENV)


@pytest.fixture
def app(native_settings, fake_clients):
    return create_app(native_settings, server_factory=build_stub_server)


async def _post(http, headers: Optional[dict] = None, payload: Optional[dict] = None):
    return await http.post(
        "/mcp", json=payload or rpc("tools/list"), headers={**MCP_HEADERS, **(headers or {})}
    )


def _bearer(token: str) -> dict:
    return {"authorization": f"Bearer {token}"}


async def _status(app, world, token: str) -> httpx.Response:
    async with client_for(app, world) as http:
        return await _post(http, _bearer(token))


# ---------------------------------------------------------------------------
# off by default
# ---------------------------------------------------------------------------


def test_native_trust_is_off_unless_both_variables_are_set():
    settings = load_settings(BASE_ENV)
    assert settings.native_issuer is None
    assert settings.native_jwks_url is None
    assert settings.native_enabled is False


async def test_native_token_is_a_401_while_native_trust_is_off(
    world, native_keypair, fake_clients
):
    app = create_app(load_settings(BASE_ENV), server_factory=build_stub_server)
    assert app.state.authenticator.native is None
    response = await _status(app, world, native_keypair.sign(native_claims()))
    assert response.status_code == 401
    # The runtime's JWKS is never fetched by a deployment that did not ask for it.
    assert world.native_jwks_calls == 0
    assert fake_clients == []


@pytest.mark.parametrize(
    "extra",
    [
        {"KUMIHO_NATIVE_ISSUER": NATIVE_ISSUER},
        {"KUMIHO_NATIVE_JWKS_URL": NATIVE_JWKS_URL},
    ],
)
def test_half_configured_native_trust_refuses_to_start(extra):
    with pytest.raises(ValueError, match="KUMIHO_NATIVE_ISSUER and KUMIHO_NATIVE_JWKS_URL"):
        load_settings({**BASE_ENV, **extra})


@pytest.mark.parametrize(
    "issuer",
    [
        "http://db1.test",
        "https://user:pw@db1.test",
        "https://db1.test?x=1",
        "https://db1.test#frag",
        "db1.test",
        "https://",
    ],
)
def test_native_issuer_must_be_a_plain_https_url(issuer):
    with pytest.raises(ValueError, match="KUMIHO_NATIVE_ISSUER"):
        load_settings({**NATIVE_ENV, "KUMIHO_NATIVE_ISSUER": issuer})


@pytest.mark.parametrize(
    "url", ["http://db1.test/jwks.json", "https://u:p@db1.test/jwks.json", "jwks.json"]
)
def test_native_jwks_url_must_be_a_plain_https_url(url):
    with pytest.raises(ValueError, match="KUMIHO_NATIVE_JWKS_URL"):
        load_settings({**NATIVE_ENV, "KUMIHO_NATIVE_JWKS_URL": url})


def test_native_jwks_must_not_be_the_control_plane_key_set():
    """With one key set for both, a control-plane key could sign a 'native' token."""
    with pytest.raises(ValueError, match="must not be the control plane's JWKS"):
        load_settings({**NATIVE_ENV, "KUMIHO_NATIVE_JWKS_URL": BASE_ENV["KUMIHO_JWKS_URL"]})


def test_v1_audience_must_not_be_the_native_audience():
    with pytest.raises(ValueError, match="KUMIHO_MCP_AUDIENCE"):
        load_settings({**NATIVE_ENV, "KUMIHO_MCP_AUDIENCE": "kumiho-db"})


def test_native_issuer_is_matched_exactly_as_configured():
    """No trailing-slash folding: the runtime's ``iss`` is compared byte for byte."""
    settings = load_settings({**NATIVE_ENV, "KUMIHO_NATIVE_ISSUER": NATIVE_ISSUER + "/"})
    assert settings.native_issuer == NATIVE_ISSUER + "/"


def test_protected_resource_metadata_still_names_only_the_authorization_server(
    native_settings,
):
    """The runtime signs the token; it is not where a client goes to get one."""
    assert native_settings.protected_resource_metadata() == load_settings(
        BASE_ENV
    ).protected_resource_metadata()


# ---------------------------------------------------------------------------
# the accepted token
# ---------------------------------------------------------------------------


async def test_native_user_token_reaches_the_mcp_server(app, world, native_keypair, fake_clients):
    token = native_keypair.sign(native_claims())
    async with client_for(app, world) as http:
        response = await _post(http, _bearer(token))
        whoami = await _post(
            http, _bearer(token), rpc("tools/call", {"name": "whoami", "arguments": {}})
        )
    assert response.status_code == 200
    assert response.json()["result"]["tools"][0]["name"] == "whoami"
    # The kumiho-db client: the caller's own token, the token's own tenant, the
    # endpoint native discovery answered (authority with a port).
    assert len(fake_clients) == 1
    assert fake_clients[0].token == token
    assert fake_clients[0].metadata == [("x-tenant-id", NATIVE_TENANT)]
    assert fake_clients[0].target == NATIVE_TARGET
    # Discovery was asked with the same token and the tenant id as the hint.
    assert world.discovery_requests == [({"tenant_hint": NATIVE_TENANT}, f"Bearer {token}")]
    # Verified with the runtime's keys alone.
    assert world.native_jwks_calls == 1
    assert world.jwks_calls == 0
    assert world.introspect_calls == 0
    seen = json.loads(whoami.json()["result"]["content"][0]["text"])
    assert seen["ctx_tenant"] == NATIVE_TENANT
    assert seen["ctx_user"] == NATIVE_SUB
    assert seen["redis_token_matches_ctx"] is True


async def test_native_principal_mapping(native_settings, world, native_keypair):
    from kumiho_cloud_mcp.auth import Authenticator

    claims = native_claims()
    token = native_keypair.sign(claims)
    authenticator = Authenticator(native_settings)
    async with httpx.AsyncClient(transport=world.transport()) as stub:
        authenticator.attach(stub)
        principal = await authenticator.authenticate(_bearer(token))
    assert principal.kind == "native"
    assert principal.tenant_id == NATIVE_TENANT
    assert principal.user_id == NATIVE_SUB
    assert principal.token == token
    assert principal.expires_at == float(claims["exp"])
    # The runtime's token names no scope; see the module docstring of native_auth.
    assert principal.scopes == ["memory"]
    assert principal.client_id is None
    assert principal.token_id is None
    assert principal.tenant_slug is None
    assert principal.region_code is None
    assert principal.claims == claims


async def test_native_service_principal_is_kept_apart_from_users(
    native_settings, world, native_keypair
):
    """kumiho-db principals are (kind, id): the same id may exist as both kinds."""
    from kumiho_cloud_mcp.auth import Authenticator

    token = native_keypair.sign(native_claims(type="service_token", sub="svc.1"))
    authenticator = Authenticator(native_settings)
    async with httpx.AsyncClient(transport=world.transport()) as stub:
        authenticator.attach(stub)
        principal = await authenticator.authenticate(_bearer(token))
    assert principal.kind == "native"
    assert principal.user_id == "service:svc.1"
    # Never the control plane's API-key path: nothing to introspect.
    assert world.introspect_calls == 0


async def test_absent_type_means_user(app, world, native_keypair):
    """`type` is optional to the runtime's own verifier (claims.rs)."""
    response = await _status(app, world, native_keypair.sign(without(native_claims(), "type")))
    assert response.status_code == 200


async def test_optional_runtime_claims_are_accepted(app, world, native_keypair):
    now = int(time.time())
    token = native_keypair.sign(
        native_claims(nbf=now, jti="j-1", email="a@example.test", policy_version=3, policy_epoch=1)
    )
    assert (await _status(app, world, token)).status_code == 200


async def test_native_key_rotation_is_picked_up(app, world, native_keypair):
    rotated = KeyPair("kdb-key-2")
    async with client_for(app, world) as http:
        warm = await _post(http, _bearer(native_keypair.sign(native_claims())))
        world.native_published.append(rotated)
        fresh = await _post(http, _bearer(rotated.sign(native_claims())))
    assert (warm.status_code, fresh.status_code) == (200, 200)
    assert world.native_jwks_calls == 2
    assert world.jwks_calls == 0


# ---------------------------------------------------------------------------
# the two trusts never mix
# ---------------------------------------------------------------------------


async def test_native_claims_signed_by_a_control_plane_key_are_rejected(
    app, world, keypair, fake_clients
):
    """The control plane's key is not a native key, whatever the claims say."""
    response = await _status(app, world, keypair.sign(native_claims()))
    assert response.status_code == 401
    assert world.jwks_calls == 0  # the v1 key set was not even consulted
    assert fake_clients == []


async def test_native_claims_under_a_control_plane_kid_and_native_key_set(
    app, world, keypair, native_keypair
):
    """Same kid published by both issuers: the key still comes from the issuer's own set."""
    twin = KeyPair(KID)  # the runtime publishes a key under the control plane's kid
    world.native_published.append(twin)
    async with client_for(app, world) as http:
        by_cp = await _post(http, _bearer(keypair.sign(native_claims())))
        by_runtime = await _post(http, _bearer(twin.sign(native_claims())))
    assert by_cp.status_code == 401
    assert by_runtime.status_code == 200


async def test_v1_claims_signed_by_a_native_key_are_rejected(
    app, world, native_keypair, fake_clients
):
    response = await _status(app, world, native_keypair.sign(base_claims()))
    assert response.status_code == 401
    assert world.native_jwks_calls == 0  # issuer is the control plane: its keys only
    assert fake_clients == []


async def test_v1_shaped_token_from_the_native_issuer_is_rejected(app, world, native_keypair):
    """A runtime key cannot mint an `mcp_access` or API-key token for this server."""
    async with client_for(app, world) as http:
        for claims in (
            base_claims(iss=NATIVE_ISSUER),
            service_claims(iss=NATIVE_ISSUER),
            base_claims(iss=NATIVE_ISSUER, aud="kumiho-db", ver=2),
        ):
            response = await _post(http, _bearer(native_keypair.sign(claims)))
            assert response.status_code == 401, claims
    assert world.introspect_calls == 0
    assert world.jwks_calls == 0


async def test_v1_tokens_keep_working_next_to_native_trust(app, world, keypair, fake_clients):
    async with client_for(app, world) as http:
        oauth = await _post(http, _bearer(keypair.sign(base_claims())))
        api_key = await _post(http, {"x-api-key": keypair.sign(service_claims())})
    assert (oauth.status_code, api_key.status_code) == (200, 200)
    assert world.native_jwks_calls == 0
    assert world.introspect_calls == 1
    assert [client.tenant_id for client in fake_clients] == ["tenant-aaaa", "tenant-bbbb"]


async def test_native_tenant_api_key_stays_on_the_introspected_path(
    native_settings, world, keypair
):
    """A dashboard API key is a control-plane JWT whoever hosts the tenant's data."""
    from kumiho_cloud_mcp.auth import Authenticator

    world.introspection["svc-token-1"] = {
        "active": True,
        "tenant_id": NATIVE_TENANT,
        "expires_at": None,
    }
    token = keypair.sign(service_claims(tenant_id=NATIVE_TENANT, sub=NATIVE_TENANT))
    authenticator = Authenticator(native_settings)
    async with httpx.AsyncClient(transport=world.transport()) as stub:
        authenticator.attach(stub)
        principal = await authenticator.authenticate({"x-api-key": token})
    assert principal.kind == "service"
    assert principal.tenant_id == NATIVE_TENANT
    assert principal.user_id == "service:svc-token-1"
    assert world.introspect_calls == 1
    assert world.native_jwks_calls == 0


async def test_a_control_plane_token_claiming_native_shape_is_refused_on_the_v1_path(
    app, world, keypair
):
    """Belt and braces: `ver` 2 never passes as a control-plane token here."""
    response = await _status(app, world, keypair.sign(base_claims(ver=2)))
    assert response.status_code == 401


async def test_native_jwks_outage_fails_closed(app, world, native_keypair, fake_clients):
    world.native_jwks_status = 503
    response = await _status(app, world, native_keypair.sign(native_claims()))
    assert response.status_code == 401
    assert world.jwks_calls == 0  # no fallback to the other issuer's keys
    assert fake_clients == []


async def test_native_token_is_bearer_only(app, world, native_keypair):
    """`x-api-key` is the dashboard API-key header; a native token is not one."""
    async with client_for(app, world) as http:
        response = await _post(http, {"x-api-key": native_keypair.sign(native_claims())})
    assert response.status_code == 401


# ---------------------------------------------------------------------------
# shared issuer URL (a production control plane and its runtimes may share one)
# ---------------------------------------------------------------------------


@pytest.fixture
def shared_app(fake_clients):
    settings = load_settings({**NATIVE_ENV, "KUMIHO_NATIVE_ISSUER": ISSUER})
    return create_app(settings, server_factory=build_stub_server)


async def test_shared_issuer_keeps_the_key_sets_apart(
    shared_app, world, keypair, native_keypair
):
    native = native_claims(iss=ISSUER)
    async with client_for(shared_app, world) as http:
        ok_native = await _post(http, _bearer(native_keypair.sign(native)))
        ok_v1 = await _post(http, _bearer(keypair.sign(base_claims())))
        cross_native = await _post(http, _bearer(keypair.sign(native)))
        cross_v1 = await _post(http, _bearer(native_keypair.sign(base_claims())))
    assert (ok_native.status_code, ok_v1.status_code) == (200, 200)
    assert (cross_native.status_code, cross_v1.status_code) == (401, 401)


# ---------------------------------------------------------------------------
# every guaranteed claim, exactly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["iss", "aud", "sub", "tenant_id", "roles", "ver", "iat", "exp"]
)
async def test_missing_required_claim_is_rejected(app, world, native_keypair, name):
    # Without `iss` nothing selects the native key set at all: still a 401.
    claims = without(native_claims(), name)
    response = await _status(app, world, native_keypair.sign(claims))
    assert response.status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "kumiho-server"},
        {"aud": ["kumiho-db"]},
        {"aud": ["kumiho-db", "kumiho-server"]},
        {"ver": 1},
        {"ver": 3},
        {"ver": "2"},
        {"ver": 2.0},
        {"ver": True},
        {"type": "agent"},
        {"type": "mcp_access"},
        {"type": 7},
        {"sub": ""},
        {"sub": "has space"},
        {"sub": "x" * 129},
        {"sub": "op.kid.someone"},
        {"sub": 12},
        {"tenant_id": ""},
        {"tenant_id": "a/b"},
        {"tenant_id": 5},
        {"roles": "owner"},
        {"roles": [""]},
        {"roles": [1]},
        {"roles": ["r"] * 17},
        {"roles": ["x" * 65]},
        {"jti": "j" * 1025},
        {"email": 5},
        {"policy_version": -1},
        {"policy_epoch": "1"},
        {"iat": "now"},
        {"iat": 1.5},
    ],
    ids=lambda value: json.dumps(value)[:40],
)
async def test_malformed_claim_is_rejected(app, world, native_keypair, overrides):
    response = await _status(app, world, native_keypair.sign(native_claims(**overrides)))
    assert response.status_code == 401


@pytest.mark.parametrize(
    "name,value",
    [
        ("scope", "memory"),
        ("resource", PUBLIC_URL),
        ("token_use", "mcp_access"),
        ("client_id", "dcr_test"),
        ("token_id", "svc-token-1"),
        ("region_code", "us-east-1"),
        ("anything_else", 1),
    ],
)
async def test_claim_outside_the_runtime_contract_is_rejected(
    app, world, native_keypair, name, value
):
    """The runtime's verifier denies unknown fields; so does this one."""
    response = await _status(app, world, native_keypair.sign(native_claims(**{name: value})))
    assert response.status_code == 401
    assert world.introspect_calls == 0


async def test_lifetime_rules(app, world, native_keypair):
    now = int(time.time())
    cases = {
        "expired": native_claims(iat=now - 900, exp=now - 1),
        "longer than 900 s": native_claims(iat=now, exp=now + 901),
        "exp not after iat": native_claims(iat=now + 5, exp=now + 5),
        "issued in the future": native_claims(iat=now + 120, exp=now + 600),
        "nbf in the future": native_claims(nbf=now + 120),
        "nbf after exp": native_claims(nbf=now + 1000),
        "exp is a string": native_claims(exp=str(now + 600)),
    }
    async with client_for(app, world) as http:
        for label, claims in cases.items():
            response = await _post(http, _bearer(native_keypair.sign(claims)))
            assert response.status_code == 401, label
        # A runtime clock a little ahead of ours is tolerated, as the runtime itself does.
        skewed = await _post(
            http, _bearer(native_keypair.sign(native_claims(iat=now + 10, exp=now + 600)))
        )
    assert skewed.status_code == 200


# ---------------------------------------------------------------------------
# header and key selection
# ---------------------------------------------------------------------------


def _signed_with_header(keypair: KeyPair, claims: dict, headers: Optional[dict]) -> str:
    return jwt.encode(claims, keypair.private, algorithm="ES256", headers=headers)


async def test_kid_is_required_even_with_a_single_published_key(app, world, native_keypair):
    """The v1 path guesses the only key for a kid-less token; the native path never does."""
    assert len(world.native_published) == 1
    token = _signed_with_header(native_keypair, native_claims(), None)
    assert "kid" not in jwt.get_unverified_header(token)
    assert (await _status(app, world, token)).status_code == 401


@pytest.mark.parametrize(
    "headers",
    [
        {"kid": NATIVE_KID, "typ": "at+jwt"},
        {"kid": NATIVE_KID, "jku": "https://evil.example/jwks.json"},
        {"kid": NATIVE_KID, "x5u": "https://evil.example/cert"},
        {"kid": "k" * 129},
        {"kid": "has space"},
    ],
)
async def test_header_outside_the_runtime_contract_is_rejected(
    app, world, native_keypair, headers
):
    token = _signed_with_header(native_keypair, native_claims(), headers)
    assert (await _status(app, world, token)).status_code == 401


async def test_unknown_native_kid_is_rejected(app, world, native_keypair):
    token = native_keypair.sign(native_claims(), kid="kdb-key-999")
    response = await _status(app, world, token)
    assert response.status_code == 401
    assert world.jwks_calls == 0


async def test_wrong_private_key_under_a_published_native_kid(app, world):
    impostor = KeyPair(NATIVE_KID)
    assert (await _status(app, world, impostor.sign(native_claims()))).status_code == 401


async def test_non_es256_native_token_is_refused(app, world):
    token = jwt.encode(
        native_claims(), "s" * 40, algorithm="HS256", headers={"kid": NATIVE_KID}
    )
    assert (await _status(app, world, token)).status_code == 401


async def test_unsigned_native_token_is_refused(app, world):
    def part(value: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    token = f"{part({'alg': 'none', 'kid': NATIVE_KID})}.{part(native_claims())}."
    assert (await _status(app, world, token)).status_code == 401


async def test_oversized_native_token_is_refused_before_any_key_lookup(
    app, world, native_keypair
):
    token = native_keypair.sign(native_claims(name="n" * 1000, email="e" * 1000)) + "A" * 16_384
    assert (await _status(app, world, token)).status_code == 401
    assert world.native_jwks_calls == 0


async def test_deeply_nested_unsigned_payload_is_a_401_not_a_500(app, world):
    """The payload is parsed for routing before any signature check, so an
    anonymous caller controls its nesting."""

    def segment(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    token = ".".join((segment(b'{"alg":"ES256"}'), segment(b"[" * 5000), segment(b"x")))
    assert (await _status(app, world, token)).status_code == 401
    assert world.native_jwks_calls == 0
