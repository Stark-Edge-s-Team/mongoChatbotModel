"""Rate limits keyed to verified chat JWT identities and anonymous client IPs."""
import hashlib

from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

from .services import token_service
from .services.exceptions import AuthError


def _token_user_id(request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.casefold() != "bearer" or not token:
        return None
    try:
        claims = token_service.decode_chat_token(token)
        if claims.get("type") not in (None, "access"):
            return None
        return token_service.user_id_from_claims(claims)
    except AuthError:
        return None


class ChatAnonRateThrottle(AnonRateThrottle):
    """Apply the anonymous IP bucket only when the request has no valid chat token."""

    def get_cache_key(self, request, view):
        if _token_user_id(request):
            return None
        return super().get_cache_key(request, view)


class ChatUserRateThrottle(UserRateThrottle):
    """Use the signed chat identity because Django's request.user is intentionally unset."""

    def get_cache_key(self, request, view):
        user_id = _token_user_id(request)
        if not user_id:
            return None
        ident = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
        return self.cache_format % {"scope": self.scope, "ident": ident}
