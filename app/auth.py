"""Cognito access-token verification (same rules as DesignService/UserService).

The cart needs to know who is calling.  The browser sends the Cognito access token
it already holds (Authorization: Bearer ...).  We check the RS256 signature against
the user pool's JWKS, plus issuer, expiry, token_use=access and the app client.
The issuer and key URL come from configuration, never from the request.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

import jwt
from fastapi import Depends, Request
from jwt.algorithms import RSAAlgorithm



LEEWAY_SECONDS = 30
_REFRESH_COOLDOWN = 60.0


class TokenInvalid(Exception):
    """Credential is missing, malformed, expired or not ours."""


class KeysUnavailable(Exception):
    """Signing keys could not be obtained and none are cached."""


def http_fetch_jwks(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read())


class JwksCache:
    def __init__(
        self,
        url: str,
        fetch: Callable[[str], dict] = http_fetch_jwks,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._url = url
        self._fetch = fetch
        self._clock = clock
        self._keys: dict[str, object] = {}
        self._last_refresh = float("-inf")
        self._lock = threading.Lock()

    def _refresh(self) -> None:
        data = self._fetch(self._url)
        keys = {}
        for jwk in data.get("keys", []):
            if (
                jwk.get("kty") == "RSA"
                and jwk.get("kid")
                and jwk.get("use", "sig") == "sig"
            ):
                keys[jwk["kid"]] = RSAAlgorithm.from_jwk(json.dumps(jwk))
        self._keys = keys
        self._last_refresh = self._clock()

    def get(self, kid: str):
        key = self._keys.get(kid)
        if key is not None:
            return key
        with self._lock:
            key = self._keys.get(kid)
            if key is not None:
                return key
            if self._clock() - self._last_refresh < _REFRESH_COOLDOWN and self._keys:
                raise TokenInvalid("unknown signing key")
            try:
                self._refresh()
            except Exception:
                if not self._keys:
                    raise KeysUnavailable() from None
                raise TokenInvalid("unknown signing key") from None
        key = self._keys.get(kid)
        if key is None:
            raise TokenInvalid("unknown signing key")
        return key


@dataclass(frozen=True)
class Identity:
    issuer: str
    sub: str
    username: str = ""


class AccessTokenVerifier:
    def __init__(self, *, issuer: str, client_id: str, jwks: JwksCache):
        self._issuer = issuer
        self._client_id = client_id
        self._jwks = jwks

    def verify(self, token: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise TokenInvalid("malformed token") from None
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise TokenInvalid("unexpected token header")
        key = self._jwks.get(header["kid"])
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=["RS256"],
                issuer=self._issuer,
                leeway=LEEWAY_SECONDS,
                options={
                    "require": [
                        "exp",
                        "iat",
                        "iss",
                        "sub",
                        "token_use",
                        "client_id",
                    ],
                    "verify_aud": False,
                },
            )
        except jwt.PyJWTError:
            raise TokenInvalid("token rejected") from None
        if claims.get("token_use") != "access":
            raise TokenInvalid("not an access token")
        if claims.get("client_id") != self._client_id:
            raise TokenInvalid("token issued for another client")
        return Identity(
            issuer=self._issuer,
            sub=claims["sub"],
            username=claims.get("username", ""),
        )


class UnconfiguredVerifier:
    def verify(self, token: str) -> Identity:
        raise KeysUnavailable()


def cognito_issuer_from_env() -> str:
    pool = os.getenv("COGNITO_USER_POOL_ID", "").strip()
    region = os.getenv("COGNITO_REGION", "").strip() or (pool.split("_", 1)[0] if "_" in pool else "")
    if not pool or not region:
        return ""
    return f"https://cognito-idp.{region}.amazonaws.com/{pool}"


def build_verifier_from_env() -> AccessTokenVerifier | UnconfiguredVerifier:
    issuer = cognito_issuer_from_env()
    client_id = os.getenv("COGNITO_APP_CLIENT_ID", "").strip()
    if not issuer or not client_id:
        return UnconfiguredVerifier()
    return AccessTokenVerifier(issuer=issuer, client_id=client_id, jwks=JwksCache(f"{issuer}/.well-known/jwks.json"))


_verifier: AccessTokenVerifier | UnconfiguredVerifier | None = None
_verifier_lock = threading.Lock()


def get_verifier() -> AccessTokenVerifier | UnconfiguredVerifier:
    """FastAPI dependency: one verifier (and JWKS cache) per process."""
    global _verifier
    if _verifier is None:
        with _verifier_lock:
            if _verifier is None:
                _verifier = build_verifier_from_env()
    return _verifier


def bearer_token(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        raise TokenInvalid("missing bearer token")
    return value.strip()


def current_identity(
    token: str = Depends(bearer_token),
    verifier: AccessTokenVerifier | UnconfiguredVerifier = Depends(get_verifier),
) -> Identity:
    return verifier.verify(token)
