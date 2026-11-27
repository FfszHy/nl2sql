import asyncio
from typing import Any

import jwt
from fastapi import Request
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import AgentError
from app.core.state import Identity


class OIDCVerifier:
    def __init__(self, settings: Settings, jwks: Any = None) -> None:
        self.settings = settings
        self.jwks = jwks or jwt.PyJWKClient(settings.oidc_jwks_url, timeout=5, lifespan=300)

    def browser_config(self) -> dict:
        settings = self.settings
        if not settings.oidc_client_id:
            return {"enabled": False}
        return {
            "enabled": True, "issuer": settings.oidc_issuer, "client_id": settings.oidc_client_id,
            "authorization_endpoint": settings.oidc_authorization_endpoint, "token_endpoint": settings.oidc_token_endpoint,
            "scope": settings.oidc_scope, "audience": settings.oidc_audience,
        }

    async def verify(self, token: str) -> Identity:
        return await asyncio.to_thread(self._verify, token)

    def _verify(self, token: str) -> Identity:
        try:
            if len(token) > 16_384 or jwt.get_unverified_header(token).get("alg") != self.settings.oidc_algorithm:
                raise jwt.InvalidTokenError()
            key = self.jwks.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                key,
                algorithms=[self.settings.oidc_algorithm],
                issuer=self.settings.oidc_issuer,
                audience=self.settings.oidc_audience,
                options={"require": ["exp", "iat", "sub", "iss", "aud"]},
                leeway=15,
            )
            roles = claims.get(self.settings.oidc_roles_claim, [])
            orgs = claims.get(self.settings.oidc_orgs_claim, [])
            if not isinstance(roles, list) or not isinstance(orgs, list):
                raise jwt.InvalidTokenError()
            return Identity(
                user_id=claims["sub"],
                roles=roles,
                allowed_org_ids=orgs,
                locale=str(claims.get("locale", "zh-CN")).replace("_", "-"),
                timezone=claims.get("zoneinfo", "UTC"),
            )
        except jwt.PyJWKClientConnectionError as error:
            raise AgentError("IDENTITY_UNAVAILABLE", "身份验证服务暂时不可用。", 503) from error
        except (jwt.PyJWTError, ValidationError) as error:
            raise AgentError("UNAUTHENTICATED", "需要有效的企业 SSO 访问令牌。", 401) from error


async def require_identity(request: Request) -> Identity:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AgentError("UNAUTHENTICATED", "需要有效的企业 SSO 访问令牌。", 401)
    return await request.app.state.agent.verifier.verify(token)
