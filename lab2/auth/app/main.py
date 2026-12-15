"""Access component (outside the six business services).

Issues RS256 JWTs. Users come from AUTH_TEST_USERS (local test accounts, no registration),
service clients from AUTH_SERVICE_CLIENTS. The signing key is generated in memory at start:
restarting auth invalidates issued tokens, services refetch JWKS on an unknown kid.

External (through the gateway): POST /v1/auth/token
Internal only: GET /.well-known/jwks.json, GET /internal/v1/auth/verify (nginx auth_request),
               POST /internal/v1/auth/service-token
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
import uuid

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request, Response
from pydantic import BaseModel, ConfigDict, Field

from frp_platform.app import create_app
from frp_platform.auth import TokenVerifier, user_principal
from frp_platform.config import Settings
from frp_platform.errors import ProblemError, problem_responses

ISSUER = os.environ.get("JWT_ISSUER", "frp-auth")
USER_AUD = os.environ.get("JWT_USER_AUDIENCE", "frp-api")
INTERNAL_AUD = os.environ.get("JWT_INTERNAL_AUDIENCE", "frp-internal")
USER_TTL = int(os.environ.get("AUTH_USER_TOKEN_TTL_S", "900"))
SERVICE_TTL = int(os.environ.get("AUTH_SERVICE_TOKEN_TTL_S", "300"))
SUB_NAMESPACE = uuid.UUID("6f1c2b7e-4c1a-4f5e-9a51-0b3c8d2e7a10")

_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KID = secrets.token_hex(8)
PUBLIC_JWK = {**jwt.algorithms.RSAAlgorithm.to_jwk(_key.public_key(), as_dict=True),
              "kid": KID, "use": "sig", "alg": "RS256"}


class _LocalJwks:
    """Verifier for our own tokens without an HTTP round trip to ourselves."""

    def get_signing_key_from_jwt(self, token):
        if jwt.get_unverified_header(token).get("kid") != KID:
            raise jwt.InvalidTokenError("unknown kid")
        return type("K", (), {"key": _key.public_key()})()


def _hash(secret: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", secret.encode(), salt, 100_000)


def _load(var: str) -> dict[str, tuple[bytes, bytes]]:
    """name:secret,name:secret → {name: (salt, hash)}; plaintext is not kept."""
    out = {}
    for item in os.environ.get(var, "").split(","):
        if ":" in item:
            name, secret = item.rsplit(":", 1)
            salt = secrets.token_bytes(16)
            out[name.strip()] = (salt, _hash(secret.strip(), salt))
    return out


USERS = _load("AUTH_TEST_USERS")
CLIENTS = _load("AUTH_SERVICE_CLIENTS")
ADMINS = {n.strip() for n in os.environ.get("AUTH_ADMIN_USERS", "").split(",") if n.strip()}
_DUMMY_SALT = secrets.token_bytes(16)

settings = Settings(service_name="auth", port=8000, jwks_url="local", jwt_issuer=ISSUER,
                    user_audience=USER_AUD, internal_audience=INTERNAL_AUD,
                    log_level=os.environ.get("LOG_LEVEL", "INFO"))
app = create_app(settings, title="auth · выдача и проверка токенов (вне шестёрки)",
                 verifier=TokenVerifier(settings, jwk_client=_LocalJwks()))
log = logging.getLogger("auth")


def _check(store: dict, name: str, secret: str) -> bool:
    salt, digest = store.get(name, (_DUMMY_SALT, b""))
    ok = hmac.compare_digest(_hash(secret, salt), digest)  # same cost for unknown names
    return ok and name in store


def _issue(sub: str, aud: str, ttl: int, roles: list[str]) -> str:
    now = int(time.time())
    return jwt.encode({"iss": ISSUER, "sub": sub, "aud": aud, "iat": now, "exp": now + ttl,
                       "jti": str(uuid.uuid4()), "roles": roles},
                      _key, algorithm="RS256", headers={"kid": KID})


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ClientLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_id: str = Field(min_length=1, max_length=64)
    client_secret: str = Field(min_length=1, max_length=256)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    expires_in: int


@app.post("/v1/auth/token", response_model=TokenOut, tags=["auth"],
          summary="Вход тестового пользователя (регистрации нет)",
          responses=problem_responses(400, 401, 422))
def login(body: Login) -> TokenOut:
    if not _check(USERS, body.username, body.password):
        log.warning("login_failed")  # no username: it can be personal data
        raise ProblemError(401, "token_invalid", "Неверное имя пользователя или пароль.",
                           headers={"WWW-Authenticate": "Bearer"})
    # Opaque, stable subject: the username itself never leaves auth.
    sub = str(uuid.uuid5(SUB_NAMESPACE, body.username))
    roles = ["admin"] if body.username in ADMINS else []
    log.info("login_ok", extra={"caller": "user"})
    return TokenOut(access_token=_issue(sub, USER_AUD, USER_TTL, roles), expires_in=USER_TTL)


@app.post("/internal/v1/auth/service-token", response_model=TokenOut, tags=["internal"],
          responses=problem_responses(400, 401, 422))
def service_token(body: ClientLogin) -> TokenOut:
    if not body.client_id.startswith("svc:") or not _check(CLIENTS, body.client_id,
                                                           body.client_secret):
        log.warning("service_login_failed")
        raise ProblemError(401, "token_invalid", "Неверные данные сервиса.")
    log.info("service_token_issued", extra={"caller": body.client_id})
    return TokenOut(access_token=_issue(body.client_id, INTERNAL_AUD, SERVICE_TTL, []),
                    expires_in=SERVICE_TTL)


@app.get("/.well-known/jwks.json", tags=["internal"])
def jwks():
    return {"keys": [PUBLIC_JWK]}


@app.get("/internal/v1/auth/verify", tags=["internal"], status_code=204,
         summary="Для nginx auth_request: только пользовательский токен",
         responses={401: {"description": "Токен не принят; причина в заголовке X-Auth-Error "
                                         "(token_missing | token_invalid | token_expired), "
                                         "тела нет."}})
def verify(request: Request) -> Response:
    # nginx cannot read a subrequest body, so the reason travels in X-Auth-Error.
    try:
        user_principal(request)
    except ProblemError as exc:
        if exc.status != 401:
            raise
        log.info("verify_denied", extra={"code": exc.code})
        return Response(status_code=401, headers={"X-Auth-Error": exc.code})
    return Response(status_code=204)
