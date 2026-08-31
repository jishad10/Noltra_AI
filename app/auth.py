from __future__ import annotations

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from src.config import settings

# A `fastapi.security` class (rather than a plain Header param) is what makes FastAPI
# register this as an OpenAPI security scheme - that's what puts the padlock/"Authorize"
# button on a route in Swagger. auto_error=False keeps the token optional: most chat/agent
# traffic needs none, only tools that call an authenticated backend (src/tools/meta.py) do.
bearer_scheme = HTTPBearer(
    auto_error=False,
    description="Only required for tool calls that need it (currently: meta.* tools).",
)


def get_access_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme)) -> str | None:
    """Validate the caller's JWT, if one was sent, and pass it through for tool calls.

    When a token IS present it must be HS256-signed with JWT_ACCESS_SECRET and unexpired,
    or the request is rejected outright - `algorithms=["HS256"]` makes PyJWT reject any
    token whose header claims a different alg (e.g. an alg-confusion attempt).
    """
    if credentials is None:
        return None

    token = credentials.credentials.strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing bearer token.")

    if not settings.jwt_access_secret:
        raise HTTPException(status_code=503, detail="JWT_ACCESS_SECRET is not configured on this server.")

    try:
        jwt.decode(
            token,
            settings.jwt_access_secret,
            algorithms=["HS256"],
            options={"require": ["exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status_code=401, detail="Access token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail="Invalid access token.") from exc

    return token
