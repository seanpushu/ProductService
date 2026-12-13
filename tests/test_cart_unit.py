"""Cart pieces that need no Redis: line ids, token checks, design checks, error shapes."""

import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from app.auth import AccessTokenVerifier, Identity, JwksCache, TokenInvalid, bearer_token, current_identity
from app.cart.designs import NOT_FOUND, OWNED, UNAUTHENTICATED, UNAVAILABLE, DesignChecker
from app.cart.store import CartStore, Line, get_cart_store, user_key
from app.main import app

ISSUER = "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_test"
CLIENT_ID = "test-client"


# -- line ids --------------------------------------------------------------------------


def test_line_id_round_trip():
    p, d = uuid.uuid4(), uuid.uuid4()
    assert Line.parse(str(p)) == Line(p, None)
    assert Line.parse(f"{p}.{d}") == Line(p, d)
    assert Line(p, d).line_id == f"{p}.{d}"


@pytest.mark.parametrize(
    "bad",
    ["", "x", "1.2.3", str(uuid.uuid4()).upper(), f"{uuid.uuid4()}.", f"{uuid.uuid4()}..{uuid.uuid4()}",
     uuid.uuid4().hex],
)
def test_line_id_rejects_non_canonical(bad):
    with pytest.raises(ValueError):
        Line.parse(bad)


def test_user_key_is_stable_and_opaque():
    a = user_key(ISSUER, "sub-1")
    assert a == user_key(ISSUER, "sub-1") and len(a) == 32
    assert a != user_key(ISSUER, "sub-2")
    assert "sub-1" not in a


# -- access tokens ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
    jwk.update({"kid": "k1", "use": "sig", "alg": "RS256"})
    return key, {"keys": [jwk]}


def _token(key, **overrides):
    now = int(time.time())
    claims = {"iss": ISSUER, "sub": "user-1", "token_use": "access", "client_id": CLIENT_ID,
              "iat": now, "exp": now + 600, "username": "u1"}
    claims.update(overrides)
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "k1"})


def _verifier(jwks):
    return AccessTokenVerifier(issuer=ISSUER, client_id=CLIENT_ID, jwks=JwksCache("unused", fetch=lambda _: jwks))


def test_valid_access_token(keypair):
    key, jwks = keypair
    identity = _verifier(jwks).verify(_token(key))
    assert identity == Identity(issuer=ISSUER, sub="user-1", username="u1")


@pytest.mark.parametrize(
    "overrides",
    [{"token_use": "id"}, {"client_id": "someone-else"}, {"exp": int(time.time()) - 3600},
     {"iss": "https://evil.example.com"}],
)
def test_rejected_tokens(keypair, overrides):
    key, jwks = keypair
    with pytest.raises(TokenInvalid):
        _verifier(jwks).verify(_token(key, **overrides))


def test_token_signed_by_another_key(keypair):
    _, jwks = keypair
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(TokenInvalid):
        _verifier(jwks).verify(_token(other))


# -- design ownership via DesignService ------------------------------------------------


@pytest.mark.parametrize(
    "status, verdict",
    [(200, OWNED), (404, NOT_FOUND), (403, NOT_FOUND), (401, UNAUTHENTICATED), (500, UNAVAILABLE), (502, UNAVAILABLE)],
)
def test_design_checker_maps_status(status, verdict):
    seen = {}

    def fetch(url, headers, timeout):
        seen.update(url=url, headers=headers)
        return status

    design_id = uuid.uuid4()
    checker = DesignChecker("https://api.example.test/", fetch=fetch)
    assert checker.check(design_id, "tok") == verdict
    assert seen["url"] == f"https://api.example.test/design/designs/{design_id}"
    assert seen["headers"]["Authorization"] == "Bearer tok"


def test_design_checker_unreachable_or_unconfigured():
    def boom(url, headers, timeout):
        raise OSError("timed out")

    assert DesignChecker("https://api.example.test", fetch=boom).check(uuid.uuid4(), "t") == UNAVAILABLE
    assert DesignChecker("").check(uuid.uuid4(), "t") == UNAVAILABLE


# -- HTTP behaviour without Redis --------------------------------------------------------


@pytest.fixture()
def client():
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_cart_requires_a_token(client):
    for method, path in [("get", "/cart"), ("post", "/cart/items"), ("delete", "/cart")]:
        r = getattr(client, method)(path)
        assert r.status_code == 401, (method, path, r.text)
        assert r.json()["code"] == "UNAUTHENTICATED"
        assert r.headers["www-authenticate"] == "Bearer"


def test_cart_without_redis_is_503_not_500(client):
    def fake_identity(token: str = Depends(bearer_token)):
        return Identity(issuer=ISSUER, sub=token)

    app.dependency_overrides[current_identity] = fake_identity
    app.dependency_overrides[get_cart_store] = lambda: CartStore(None)
    r = client.delete("/cart", headers={"Authorization": "Bearer user-a"})
    assert r.status_code == 503
    assert r.json()["code"] == "CART_UNAVAILABLE"
    assert r.headers["retry-after"] == "5"


def test_cors_preflight_allows_bearer_patch(client):
    r = client.options(
        "/cart/items/x",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert r.status_code == 200
    assert "PATCH" in r.headers["access-control-allow-methods"]
    assert "authorization" in r.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in r.headers


def test_cart_backend_switch(monkeypatch):
    """CART_BACKEND=postgres serves the relational baseline; anything else the Redis store (SDE-02)."""
    import app.cart.store as store_module

    for backend, expected in (("postgres", store_module.PostgresCartStore), ("redis", store_module.CartStore), ("", store_module.CartStore)):
        monkeypatch.setattr(store_module, "_store", None)
        monkeypatch.setenv("CART_BACKEND", backend)
        assert type(store_module.get_cart_store()) is expected
    monkeypatch.setattr(store_module, "_store", None)


def test_loadtest_app_refuses_a_real_database(monkeypatch):
    import importlib
    import sys

    import pytest

    sys.modules.pop("scripts.loadtest_app", None)
    monkeypatch.delenv("LOADTEST_MODE", raising=False)
    with pytest.raises(RuntimeError):
        importlib.import_module("scripts.loadtest_app")
    monkeypatch.setenv("LOADTEST_MODE", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@host:5432/productservice")
    sys.modules.pop("scripts.loadtest_app", None)
    with pytest.raises(RuntimeError):
        importlib.import_module("scripts.loadtest_app")
