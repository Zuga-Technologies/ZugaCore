"""A host clock a few seconds slow must not refuse every fresh access token.

2026-11-12: after a routine deploy the zugabot.ai host ran ~14 s behind the
SuperTokens core. The SDK decodes access tokens with no leeway, so each new
token's `iat` looked like the future ("The token is not yet valid (iat)"),
every signed-in call 401'd, and sign-in looped back to /login for everyone.

These drive the SDK's real access-token check (get_info_from_access_token)
with a real RS256 token stamped in the future, swapping only the key lookup.
"""
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt import PyJWK

from supertokens_python.recipe.session import access_token
from supertokens_python.recipe.session.exceptions import TryRefreshTokenError
from supertokens_python.recipe.session.jwt import parse_jwt_without_signature_verification

from core.auth import supertokens_init

KID = "d-test"


@pytest.fixture
def signer(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = PyJWK.from_dict({**jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True),
                                  "kid": KID, "alg": "RS256"})
    monkeypatch.setattr(access_token, "get_latest_keys", lambda config, kid=None: [public_jwk])
    # Each test starts from the SDK's own, unpatched `jwt`.
    monkeypatch.setattr(access_token, "jwt", jwt)

    def make(iat_offset_s: float, ttl_s: int = 3600) -> str:
        now = int(time.time() + iat_offset_s)
        payload = {
            "sub": "st-user-1", "rsub": "st-user-1", "tId": "public",
            "sessionHandle": "handle-1", "refreshTokenHash1": "rth", "parentRefreshTokenHash1": None,
            "antiCsrfToken": None, "iat": now, "exp": now + ttl_s,
        }
        return jwt.encode(payload, key, algorithm="RS256", headers={"kid": KID, "version": "5"})

    return make


def _check(token: str):
    return access_token.get_info_from_access_token(
        None, parse_jwt_without_signature_verification(token), False
    )


def test_unpatched_sdk_refuses_a_token_from_14s_in_the_future(signer):
    # The bug, pinned: if this ever passes, the SDK grew its own leeway.
    with pytest.raises(TryRefreshTokenError, match="not yet valid"):
        _check(signer(14))


def test_leeway_accepts_a_token_from_14s_in_the_future(signer):
    supertokens_init.allow_clock_skew()
    assert _check(signer(14))["userId"] == "st-user-1"


def test_leeway_still_refuses_an_expired_token(signer):
    supertokens_init.allow_clock_skew()
    with pytest.raises(TryRefreshTokenError):
        _check(signer(-7200, ttl_s=3600))  # expired an hour ago, far past the leeway


def test_leeway_still_refuses_a_token_from_far_in_the_future(signer):
    supertokens_init.allow_clock_skew()
    with pytest.raises(TryRefreshTokenError, match="not yet valid"):
        _check(signer(supertokens_init.CLOCK_SKEW_LEEWAY_S + 120))


def test_allow_clock_skew_is_idempotent(signer):
    supertokens_init.allow_clock_skew()
    first = access_token.jwt
    supertokens_init.allow_clock_skew()
    assert access_token.jwt is first


def test_init_supertokens_installs_the_leeway():
    src = supertokens_init.init_supertokens.__code__.co_names
    assert "allow_clock_skew" in src
