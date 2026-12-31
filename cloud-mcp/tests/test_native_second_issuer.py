"""An optional SECOND kumiho-db issuer (2026-12-31: two runtimes, two key sets).

``KUMIHO_NATIVE_ISSUER_2`` / ``KUMIHO_NATIVE_JWKS_URL_2`` add one more runtime
whose tokens are accepted. These tests pin:

* it is off by default, and nothing about the first trust changes;
* the verifier is chosen by the token's exact issuer, and each issuer's tokens
  are verified only with that issuer's own key set, in both directions;
* a half, duplicate or orphan configuration refuses to start.
"""

from __future__ import annotations

import httpx
import pytest
from conftest import KeyPair, base_claims, client_for
from stub_server import build_stub_server
from test_native_tokens import (
    BASE_ENV,
    NATIVE_ENV,
    NATIVE_ISSUER,
    NATIVE_JWKS_URL,
    FakeWorld,
    _bearer,
    _post,
    native_claims,
)

from kumiho_cloud_mcp.app import create_app
from kumiho_cloud_mcp.auth import Principal
from kumiho_cloud_mcp.clients import DiscoveryRouter, RoutingError
from kumiho_cloud_mcp.settings import load_settings

pytestmark = pytest.mark.anyio

SECOND_ISSUER = "https://db2.test"
SECOND_JWKS_URL = "https://db2.test:8443/.well-known/jwks.json"
SECOND_ENV = {
    **NATIVE_ENV,
    "KUMIHO_NATIVE_ISSUER_2": SECOND_ISSUER,
    "KUMIHO_NATIVE_JWKS_URL_2": SECOND_JWKS_URL,
}


class TwoRuntimes(FakeWorld):
    """The control plane, the first runtime's JWKS and a second runtime's."""

    def __init__(self, keypair: KeyPair, native: KeyPair, second: KeyPair) -> None:
        super().__init__(keypair, native)
        self.second_published = [second]
        self.second_jwks_calls = 0

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "db2.test":
            if request.url.path != "/.well-known/jwks.json":
                return httpx.Response(404, json={"error": "unmapped"})
            self.second_jwks_calls += 1
            return httpx.Response(200, json={"keys": [k.jwk for k in self.second_published]})
        return super()._handle(request)


@pytest.fixture(scope="session")
def native_keypair() -> KeyPair:
    return KeyPair("kdb-key-1")


@pytest.fixture(scope="session")
def second_keypair() -> KeyPair:
    return KeyPair("kdb2-key-1")


@pytest.fixture
def world(keypair, native_keypair, second_keypair) -> TwoRuntimes:
    return TwoRuntimes(keypair, native_keypair, second_keypair)


@pytest.fixture
def app(fake_clients):
    return create_app(load_settings(SECOND_ENV), server_factory=build_stub_server)


async def _statuses(app, world, *tokens: str) -> list:
    """One client for the whole test: an app's session manager runs once."""
    async with client_for(app, world) as http:
        return [(await _post(http, _bearer(token))).status_code for token in tokens]


# -- configuration -----------------------------------------------------------


def test_second_issuer_is_off_by_default():
    settings = load_settings(NATIVE_ENV)
    assert settings.native_issuer_2 is None
    assert settings.native_jwks_url_2 is None
    assert settings.native_second_enabled is False
    both = load_settings(SECOND_ENV)
    assert (both.native_issuer, both.native_jwks_url) == (NATIVE_ISSUER, NATIVE_JWKS_URL)
    assert (both.native_issuer_2, both.native_jwks_url_2) == (SECOND_ISSUER, SECOND_JWKS_URL)
    assert both.native_second_enabled is True


@pytest.mark.parametrize(
    "extra",
    [{"KUMIHO_NATIVE_ISSUER_2": SECOND_ISSUER}, {"KUMIHO_NATIVE_JWKS_URL_2": SECOND_JWKS_URL}],
)
def test_half_configured_second_issuer_refuses_to_start(extra):
    with pytest.raises(ValueError, match="KUMIHO_NATIVE_ISSUER_2 and KUMIHO_NATIVE_JWKS_URL_2"):
        load_settings({**NATIVE_ENV, **extra})


def test_second_issuer_needs_the_first():
    with pytest.raises(ValueError, match="KUMIHO_NATIVE_ISSUER_2 needs KUMIHO_NATIVE_ISSUER"):
        load_settings(
            {
                **BASE_ENV,
                "KUMIHO_NATIVE_ISSUER_2": SECOND_ISSUER,
                "KUMIHO_NATIVE_JWKS_URL_2": SECOND_JWKS_URL,
            }
        )


@pytest.mark.parametrize(
    "override, message",
    [
        ({"KUMIHO_NATIVE_ISSUER_2": NATIVE_ISSUER}, "must differ from KUMIHO_NATIVE_ISSUER"),
        ({"KUMIHO_NATIVE_ISSUER_2": BASE_ENV["KUMIHO_AS_ISSUER"]}, "must not be the control plane's issuer"),
        ({"KUMIHO_NATIVE_JWKS_URL_2": NATIVE_JWKS_URL}, "must differ from KUMIHO_NATIVE_JWKS_URL"),
        ({"KUMIHO_NATIVE_JWKS_URL_2": NATIVE_JWKS_URL + "/"}, "must differ from KUMIHO_NATIVE_JWKS_URL"),
        ({"KUMIHO_NATIVE_JWKS_URL_2": BASE_ENV["KUMIHO_JWKS_URL"]}, "must not be the control plane's JWKS"),
        ({"KUMIHO_NATIVE_ISSUER_2": "http://db2.test"}, "KUMIHO_NATIVE_ISSUER_2"),
        ({"KUMIHO_NATIVE_JWKS_URL_2": "https://u:p@db2.test/jwks.json"}, "KUMIHO_NATIVE_JWKS_URL_2"),
    ],
)
def test_second_issuer_must_be_its_own_plain_https_trust(override, message):
    with pytest.raises(ValueError, match=message):
        load_settings({**SECOND_ENV, **override})


def test_first_trust_alone_builds_one_verifier(fake_clients):
    app = create_app(load_settings(NATIVE_ENV), server_factory=build_stub_server)
    assert [v.issuer for v in app.state.authenticator.natives] == [NATIVE_ISSUER]
    assert app.state.authenticator.native is app.state.authenticator.natives[0]


# -- selection and separation ------------------------------------------------


async def test_each_issuer_is_verified_with_its_own_key_set(
    app, world, native_keypair, second_keypair, fake_clients
):
    assert [v.issuer for v in app.state.authenticator.natives] == [NATIVE_ISSUER, SECOND_ISSUER]
    async with client_for(app, world) as http:
        second = await _post(http, _bearer(second_keypair.sign(native_claims(iss=SECOND_ISSUER))))
        assert second.status_code == 200
        # Only the second runtime's key set was fetched for the second issuer's token.
        assert (world.native_jwks_calls, world.second_jwks_calls) == (0, 1)
        first = await _post(http, _bearer(native_keypair.sign(native_claims())))
        assert first.status_code == 200
        assert (world.native_jwks_calls, world.second_jwks_calls) == (1, 1)
    assert world.jwks_calls == 0


async def test_a_key_of_one_runtime_never_signs_for_the_other(
    app, world, native_keypair, second_keypair, fake_clients
):
    # The first runtime's key under the second issuer's name, and the reverse.
    assert await _statuses(
        app,
        world,
        native_keypair.sign(native_claims(iss=SECOND_ISSUER)),
        second_keypair.sign(native_claims()),
    ) == [401, 401]
    assert fake_clients == []


async def test_second_issuer_token_is_a_401_while_only_the_first_is_configured(
    world, second_keypair, fake_clients
):
    app = create_app(load_settings(NATIVE_ENV), server_factory=build_stub_server)
    token = second_keypair.sign(native_claims(iss=SECOND_ISSUER))
    assert await _statuses(app, world, token) == [401]
    assert world.second_jwks_calls == 0
    assert fake_clients == []


async def test_issuer_is_matched_exactly(app, world, second_keypair):
    tokens = [
        second_keypair.sign(native_claims(iss=issuer))
        for issuer in (SECOND_ISSUER + "/", SECOND_ISSUER.upper(), "https://db2.test:443")
    ]
    assert await _statuses(app, world, *tokens) == [401, 401, 401]


async def test_control_plane_tokens_keep_working_next_to_two_runtimes(app, world, keypair):
    assert await _statuses(app, world, keypair.sign(base_claims())) == [200]
    assert (world.native_jwks_calls, world.second_jwks_calls) == (0, 0)


# -- routing cache -----------------------------------------------------------


async def test_a_route_cached_for_one_issuer_is_not_used_for_the_other():
    """A warm route must not let another runtime's token skip the control plane's issuer check."""
    asked = []

    def discovery(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers["authorization"])
        if asked[-1] == "Bearer first-token":
            return httpx.Response(200, json={"region": {"grpc_authority": "db1.test:443"}})
        return httpx.Response(403, json={"error": "issuer_does_not_serve_tenant"})

    def principal(token: str, issuer: str) -> Principal:
        return Principal(
            tenant_id="tenant-a", user_id="u", token=token, kind="native", claims={"iss": issuer}
        )

    router = DiscoveryRouter(load_settings(SECOND_ENV))
    async with httpx.AsyncClient(transport=httpx.MockTransport(discovery)) as http:
        router.attach(http)
        assert await router.resolve(principal("first-token", NATIVE_ISSUER)) == "db1.test:443"
        assert await router.resolve(principal("first-token", NATIVE_ISSUER)) == "db1.test:443"
        assert len(asked) == 1
        with pytest.raises(RoutingError):
            await router.resolve(principal("second-token", SECOND_ISSUER))
    assert len(asked) == 2
