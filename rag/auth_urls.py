from django.contrib.auth import authenticate
from django.urls import path, re_path
from bson import ObjectId
from bson.errors import InvalidId
from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import AllowAny

from .services import authorization_service, mongo_service, token_service
from .services.exceptions import AuthError, AuthorizationError, ChatbotError


def _mongo_user_by_id(user_id):
    candidates = [str(user_id)]
    if len(str(user_id)) == 24:
        try:
            candidates.append(ObjectId(str(user_id)))
        except (InvalidId, TypeError, ValueError):
            pass
    return mongo_service.get_db()["users"].find_one({"_id": {"$in": candidates}})


def _account_from_request(request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise AuthError()
    claims = token_service.decode_chat_token(token)
    if claims.get("type") not in (None, "access"):
        raise AuthError("The account token is invalid or expired.")
    user_id = token_service.user_id_from_claims(claims)
    user = _mongo_user_by_id(user_id)
    if not user:
        raise AuthorizationError("The account could not be verified.")
    workspace_id = token_service.workspace_id_from_claims(claims)
    scope = authorization_service.resolve_scope(
        user_id, email=claims.get("email") or user.get("email"), workspace_id=workspace_id)
    return user, scope


class LoginView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        username = request.data.get("username") or request.data.get("email")
        password = request.data.get("password")
        user = authenticate(request, username=username, password=password)
        if not user:
            return Response({"success": False, "error": "Invalid credentials"}, status=401)
        email = (user.email or (username if "@" in str(username or "") else "")).strip()
        if not email:
            return Response({"success": False, "error": "The account is not linked to a company profile."},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            import re
            matches = list(mongo_service.get_db()["users"].find(
                {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}}).limit(2))
            if len(matches) != 1:
                return Response({"success": False, "error": "The account could not be uniquely matched to a company profile."},
                                status=status.HTTP_403_FORBIDDEN)
            mongo_user = matches[0]
            scope = authorization_service.resolve_scope(str(mongo_user["_id"]), email=email)
            token = token_service.issue_chat_token(mongo_user, workspace_id=scope.workspace_id)
        except ChatbotError as exc:
            return Response({"success": False, "error": exc.message}, status=exc.status_code)
        return Response({
            "success": True,
            "token": token,
            "user": {
                "id": str(mongo_user["_id"]),
                "name": mongo_user.get("name") or mongo_user.get("fullName") or email,
                "email": mongo_user.get("email") or email,
                "role": mongo_user.get("role") or "employee",
                "workspace_id": scope.workspace_id,
            },
        })


class MeView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            user, scope = _account_from_request(request)
            return Response({"success": True, "user": {
                "id": str(user["_id"]),
                "name": user.get("name") or user.get("fullName") or user.get("email", ""),
                "email": user.get("email", ""),
                "role": user.get("role", "employee"),
                "workspace_id": scope.workspace_id,
            }})
        except ChatbotError as exc:
            return Response({"success": False, "error": exc.message}, status=exc.status_code)


class RefreshView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        try:
            claims = token_service.decode_chat_token(str(request.data.get("refresh", "")))
            if claims.get("type") != "refresh":
                raise AuthError("A valid refresh token is required.")
            user_id = token_service.user_id_from_claims(claims)
            user = _mongo_user_by_id(user_id)
            if not user:
                raise AuthorizationError("The account could not be verified.")
            workspace_id = token_service.workspace_id_from_claims(claims)
            scope = authorization_service.resolve_scope(user_id, email=user.get("email"),
                                                        workspace_id=workspace_id)
            return Response({"token": token_service.issue_chat_token(
                user, token_type="access", workspace_id=scope.workspace_id)})
        except ChatbotError as exc:
            return Response({"error": exc.message}, status=exc.status_code)


urlpatterns = [
    path("login/", LoginView.as_view(), name="auth_login_path"),
    path("me/", MeView.as_view(), name="auth_me_path"),
    path("refresh/", RefreshView.as_view(), name="auth_refresh_path"),
    re_path(r"^login/?$", LoginView.as_view(), name="auth_login"),
    re_path(r"^me/?$", MeView.as_view(), name="auth_me"),
    re_path(r"^refresh/?$", RefreshView.as_view(), name="auth_refresh"),
]
