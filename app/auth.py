from __future__ import annotations

import hmac
from dataclasses import dataclass

import jwt
from fastapi import Depends, Header, HTTPException
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer

from src.config import settings

# A `fastapi.security` class (rather than a plain Header param) is what makes FastAPI
# register this as an OpenAPI security scheme - that's what puts the padlock/"Authorize"
# button on a route in Swagger. auto_error=False so we can raise our own 401s with a
# consistent detail message for every failure mode (missing/malformed/invalid/expired).
bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class AuthenticatedUser:
    user_id: str  # JWT `sub`
    organization_id: str  # JWT `organizationId`
    token: str  # raw token, forwarded to tools that call an authenticated backend
    role: str | None = None
    email: str | None = None
    is_platform_admin: bool = False


def get_current_user(credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> AuthenticatedUser:
    """Decode and validate the caller's JWT; identity (organization_id, user_id) comes
    entirely from its claims, not from the request body, so a valid token is mandatory.

    Only HS256-signed, unexpired tokens are accepted - `algorithms=["HS256"]` makes PyJWT
    reject any token whose header claims a different alg (e.g. an alg-confusion attempt).
    """
    if credentials is None:
        raise HTTPException(status_code=401, detail="Missing bearer token.")

    token = credentials.credentials.strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer token.")

    if not settings.jwt_access_secret:
        raise HTTPException(status_code=503, detail="JWT_ACCESS_SECRET is not configured on this server.")

    try:
        payload = jwt.decode(
            token,
            settings.jwt_access_secret,
            algorithms=["HS256"],
            options={"require": ["exp", "sub"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="Access token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail="Invalid access token.") from exc

    organization_id = payload.get("organizationId")
    if not organization_id:
        raise HTTPException(status_code=401, detail="Access token is missing 'organizationId'.")

    return AuthenticatedUser(
        user_id=payload["sub"],
        organization_id=organization_id,
        token=token,
        role=payload.get("role"),
        email=payload.get("email"),
        is_platform_admin=bool(payload.get("isPlatformAdmin", False)),
    )


@dataclass(frozen=True)
class AuthenticatedService:
    service_name: str = "ai-service"


# Registered as an OpenAPI API-key scheme so Swagger offers the header in "Authorize".
ai_service_secret_scheme = APIKeyHeader(name="x-ai-actions-secret", auto_error=False)


def require_service_secret(secret: str | None = Depends(ai_service_secret_scheme)) -> AuthenticatedService:
    """Main Backend -> AI Backend contract routes (analyze-source, refine, agent events).

    Only the shared service secret is accepted - never a user JWT - because these
    routes change what the AI proposes and which agents it attributes work to.
    Every failure is a 401/403, which Main Backend treats as permanent until the
    configuration is fixed (contract §11).
    """
    configured = settings.ai_actions_shared_secret
    if not configured:
        raise HTTPException(status_code=401, detail="AI_ACTIONS_SHARED_SECRET is not configured on the AI Backend.")
    if not secret:
        raise HTTPException(status_code=401, detail="Missing x-ai-actions-secret header.")
    if not hmac.compare_digest(secret.encode(), configured.encode()):
        raise HTTPException(status_code=403, detail="Invalid AI service credential.")
    return AuthenticatedService()


def require_briefing_service_secret(secret: str | None = Depends(ai_service_secret_scheme)) -> AuthenticatedService:
    """Executive briefing handoff §1/§7: a missing or invalid shared secret is a 401."""
    configured = settings.ai_actions_shared_secret
    if not configured:
        raise HTTPException(status_code=401, detail="AI_ACTIONS_SHARED_SECRET is not configured on the AI Backend.")
    if not secret or not hmac.compare_digest(secret.encode(), configured.encode()):
        raise HTTPException(status_code=401, detail="Missing or invalid x-ai-actions-secret header.")
    return AuthenticatedService()


def require_ai_service(
    x_ai_actions_secret: str | None = Header(default=None),
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> AuthenticatedService | AuthenticatedUser:
    """Authenticate trusted backend-to-AI traffic: either the AI-service shared secret
    (X-AI-Actions-Secret) or a user JWT, validated the same way as get_current_user.
    """
    configured = settings.ai_actions_shared_secret
    if x_ai_actions_secret:
        if not configured:
            raise HTTPException(status_code=503, detail="AI_ACTIONS_SHARED_SECRET is not configured on this server.")
        if not hmac.compare_digest(x_ai_actions_secret, configured):
            raise HTTPException(status_code=401, detail="Invalid AI service credential.")
        return AuthenticatedService()

    if credentials is not None and credentials.credentials.strip():
        return get_current_user(credentials)

    raise HTTPException(status_code=401, detail="Missing AI service credential or bearer token.")
