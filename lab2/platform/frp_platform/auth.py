"""JWT verification and owner resolution (contracts/README.md, section 5).

* User token: aud = user audience, sub = owner. X-On-Behalf-Of is ignored.
* Service token: aud = internal audience, sub = "svc:<name>". X-On-Behalf-Of is honoured
  only for callers listed in ON_BEHALF_ALLOWED_CALLERS; otherwise 403 on_behalf_not_allowed.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPBearer

from .config import Settings
from .errors import ProblemError

log = logging.getLogger("frp.auth")
# Only for OpenAPI: the operation shows `security: [{"userBearer": []}]` as in the
# contract. Verification itself is done below (auto_error=False keeps our 401 bodies).
user_bearer_scheme = HTTPBearer(scheme_name="userBearer", auto_error=False,
                                description="Пользовательский JWT компонента доступа. Владелец = sub.")
WWW = {"WWW-Authenticate": "Bearer"}


@dataclass(frozen=True)
class Principal:
    sub: str
    kind: str  # "user" | "service"
    roles: frozenset[str] = field(default_factory=frozenset)


class TokenVerifier:
    def __init__(self, settings: Settings, jwk_client=None):
        self.settings = settings
        # PyJWKClient caches keys and refetches when it meets an unknown kid (for example
        # after auth restarted with a fresh key). The refetch is rate-limited by a cooldown
        # counted from the last fetch; PyJWT's default of 30 s rejected fresh tokens for up
        # to 30 s after an auth restart (smoke K3), so it is configurable and 5 s by default.
        self.jwks = jwk_client or jwt.PyJWKClient(
            settings.jwks_url, cache_keys=True, lifespan=300, timeout=2,
            cooldown_duration=settings.jwks_refresh_cooldown_s)

    def verify(self, token: str, audience: str) -> dict:
        try:
            key = self.jwks.get_signing_key_from_jwt(token).key
            return jwt.decode(token, key, algorithms=["RS256"], audience=audience,
                              issuer=self.settings.jwt_issuer,
                              options={"require": ["exp", "iat", "sub", "aud", "iss"]})
        except jwt.ExpiredSignatureError:
            raise ProblemError(401, "token_expired", "Срок действия токена истёк.", headers=WWW)
        except jwt.PyJWKClientConnectionError:
            log.error("jwks_unavailable")
            raise ProblemError(503, "not_ready", "Проверка доступа временно недоступна.")
        except (jwt.InvalidTokenError, jwt.PyJWKClientError):
            raise ProblemError(401, "token_invalid", "Нет действительного токена доступа.",
                               headers=WWW)


def bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if not header:
        raise ProblemError(401, "token_missing", "Нет действительного токена доступа.", headers=WWW)
    if scheme.lower() != "bearer" or not token.strip():
        raise ProblemError(401, "token_invalid", "Нет действительного токена доступа.", headers=WWW)
    return token.strip()


def user_principal(request: Request, _doc=Depends(user_bearer_scheme)) -> Principal:
    """Only a user token is accepted (external operations such as GET /v1/vehicles/{id})."""
    verifier: TokenVerifier = request.app.state.verifier
    claims = verifier.verify(bearer(request), verifier.settings.user_audience)
    if request.headers.get("x-on-behalf-of"):
        log.warning("on_behalf_ignored", extra={"reason": "user_token"})
    return Principal(sub=claims["sub"], kind="user", roles=frozenset(claims.get("roles", [])))


def resolve_owner(claims_kind: str, caller: str, on_behalf_of: str | None,
                  allowed: frozenset[str]) -> str | None:
    """Pure rule, unit-tested. Returns the owner sub, or None when the caller acts for itself."""
    if claims_kind == "user":
        return caller  # header ignored: a user cannot act as somebody else
    if on_behalf_of is None:
        return None
    if caller not in allowed:
        raise ProblemError(403, "on_behalf_not_allowed",
                           "Сервису не разрешено действовать от имени пользователя.")
    return on_behalf_of


def user_or_service_principal(request: Request) -> tuple[Principal, str | None]:
    """For operations open to both (POST /v1/range): returns principal and effective owner."""
    verifier: TokenVerifier = request.app.state.verifier
    token = bearer(request)
    obo = request.headers.get("x-on-behalf-of") or None
    try:
        claims = verifier.verify(token, verifier.settings.user_audience)
        principal = Principal(claims["sub"], "user", frozenset(claims.get("roles", [])))
    except ProblemError as user_err:
        if user_err.status != 401 or user_err.code == "token_expired":
            raise
        claims = verifier.verify(token, verifier.settings.internal_audience)
        principal = Principal(claims["sub"], "service")
    owner = resolve_owner(principal.kind, principal.sub, obo,
                          verifier.settings.on_behalf_allowed_callers)
    if principal.kind == "user" and obo:
        log.warning("on_behalf_ignored", extra={"reason": "user_token"})
    return principal, owner
