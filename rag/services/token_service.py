"""Single source of truth for chat JWT issuance and validation.

Every chat token (from FlowTask sign-in / upstream issuer) is an HS256 token
signed with ``settings.CHAT_JWT_SECRET``. Validates signature, expiry, and
optional issuer (``iss``) and audience (``aud``) claims.
"""
from datetime import datetime, timedelta, timezone

import jwt
from django.conf import settings

from .exceptions import AuthError


def _secret() -> str:
    secret = (getattr(settings, "CHAT_JWT_SECRET", "") or "").strip()
    if not secret:
        raise AuthError("Account-scoped chat requires JWT_SECRET to be configured.")
    return secret


def decode_chat_token(token: str) -> dict:
    """Decode and verify a chat token, or raise AuthError."""
    require_claims = ["exp"] if getattr(settings, "CHAT_JWT_REQUIRE_EXP", True) else []
    kwargs = {
        "algorithms": [getattr(settings, "CHAT_JWT_ALGORITHM", "HS256")],
        "options": {"require": require_claims},
    }
    issuer = (getattr(settings, "CHAT_JWT_ISSUER", "") or "").strip()
    if issuer:
        kwargs["issuer"] = issuer
    audience = (getattr(settings, "CHAT_JWT_AUDIENCE", "") or "").strip()
    if audience:
        kwargs["audience"] = audience
    try:
        claims = jwt.decode(token, _secret(), **kwargs)
    except jwt.InvalidTokenError as exc:
        raise AuthError("The account token is invalid or expired.") from exc
    if not isinstance(claims, dict):
        raise AuthError("The account token is invalid or expired.")
    return claims


def user_id_from_claims(claims: dict) -> str:
    user_id = claims.get("id") or claims.get("_id") or claims.get("sub")
    if not user_id:
        raise AuthError("The account token does not contain a user ID.")
    return str(user_id)


def workspace_id_from_claims(claims: dict) -> str | None:
    ws = None
    for key in ("workspace_id", "workspaceId", "workspace", "activeWorkspaceId",
                "activeWorkspace", "lastActiveWorkspace", "defaultWorkspaceId"):
        ws = claims.get(key)
        if ws:
            break
    if isinstance(ws, dict):
        ws = ws.get("_id") or ws.get("id")
    if isinstance(ws, str) and ws.strip():
        return ws.strip()
    return None


def issue_chat_token(mongo_user: dict, ttl_seconds: int = None, token_type: str = "access",
                     workspace_id: str = None) -> str:
    """Issue a chat token whose subject is the Mongo user's ``_id``."""
    secret = _secret()
    now = datetime.now(timezone.utc)
    if ttl_seconds is None:
        ttl_seconds = (getattr(settings, "CHAT_JWT_TTL_SECONDS", 43200) if token_type == "access"
                       else getattr(settings, "CHAT_JWT_REFRESH_TTL_SECONDS", 604800))
    claims = {
        "id": str(mongo_user["_id"]),
        "email": mongo_user.get("email") or "",
        "role": mongo_user.get("role") or "",
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=int(ttl_seconds))).timestamp()),
    }
    if workspace_id:
        claims["workspace_id"] = str(workspace_id)
    issuer = (getattr(settings, "CHAT_JWT_ISSUER", "") or "").strip()
    if issuer:
        claims["iss"] = issuer
    audience = (getattr(settings, "CHAT_JWT_AUDIENCE", "") or "").strip()
    if audience:
        claims["aud"] = audience
    return jwt.encode(claims, secret, algorithm=getattr(settings, "CHAT_JWT_ALGORITHM", "HS256"))
