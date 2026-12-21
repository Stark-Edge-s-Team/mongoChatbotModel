"""Consistent, safe JSON error responses for REST and Django error paths."""
import logging
from datetime import datetime, timezone

from django.db import DatabaseError
from django.http import JsonResponse
from pymongo.errors import PyMongoError
from rest_framework.exceptions import (
    AuthenticationFailed,
    MethodNotAllowed,
    NotAuthenticated,
    NotFound,
    ParseError,
    PermissionDenied,
    Throttled,
    UnsupportedMediaType,
    ValidationError,
)
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

from .services.exceptions import ChatbotError, MongoServiceError

logger = logging.getLogger("rag.api")

_CLIENT_ERRORS = (
    AuthenticationFailed,
    MethodNotAllowed,
    NotAuthenticated,
    NotFound,
    ParseError,
    PermissionDenied,
    Throttled,
    UnsupportedMediaType,
    ValidationError,
)


def _request_id(request):
    raw_request = getattr(request, "_request", request)
    return getattr(raw_request, "request_id", None) or "unknown"


def _exception_details(exc, response):
    status_code = response.status_code if response is not None else getattr(exc, "status_code", 500)
    if isinstance(exc, ChatbotError):
        return status_code, exc.code, exc.message, None
    if isinstance(exc, (PyMongoError, DatabaseError, MongoServiceError)):
        return 503, "database_unavailable", "A data service is temporarily unavailable. Please try again shortly.", None
    if isinstance(exc, _CLIENT_ERRORS):
        if isinstance(exc, (AuthenticationFailed, NotAuthenticated)):
            auth_status = response.status_code if response is not None else 401
            return auth_status, "authentication_required", "Please sign in and try again.", None
        if isinstance(exc, PermissionDenied):
            return 403, "permission_denied", "You are not permitted to perform this action.", None
        if isinstance(exc, NotFound):
            return 404, "not_found", "The requested resource could not be found.", None
        if isinstance(exc, Throttled):
            return 429, "rate_limited", "Too many requests. Please wait a moment and try again.", None
        if isinstance(exc, ParseError):
            return 400, "invalid_json", "The request body must contain valid JSON.", None
        if isinstance(exc, UnsupportedMediaType):
            return 415, "unsupported_media_type", "Send the request using the supported JSON format.", None
        if isinstance(exc, MethodNotAllowed):
            return 405, "method_not_allowed", "This request method is not supported for this endpoint.", None
        details = response.data if response is not None else None
        return 400, "invalid_request", "Please check the request fields and try again.", details

    error_name = type(exc).__name__.casefold()
    if "timeout" in error_name or isinstance(exc, TimeoutError):
        return 504, "upstream_timeout", "A required service took too long to respond. Please try again.", None
    if any(part in error_name for part in ("connection", "connecterror", "network")):
        return 503, "upstream_unavailable", "A required service is temporarily unavailable. Please try again.", None
    if response is not None:
        status_code = response.status_code
        if status_code == 401:
            return 401, "authentication_required", "Please sign in and try again.", None
        if status_code == 403:
            return 403, "permission_denied", "You are not permitted to perform this action.", None
        if status_code == 404:
            return 404, "not_found", "The requested resource could not be found.", None
        if status_code == 429:
            return 429, "rate_limited", "Too many requests. Please wait a moment and try again.", None
        if status_code < 500:
            return status_code, "invalid_request", "Please check your request and try again.", None
    return 500, "internal_error", "An unexpected server error occurred.", None


def error_payload(exc, request, response=None):
    status_code, code, message, details = _exception_details(exc, response)
    request_id = _request_id(request)
    payload = {"error": message, "code": code, "request_id": request_id}
    if details:
        payload["details"] = details

    log_method = logger.error if status_code >= 500 else logger.warning
    log_method(
        "event=api_error component=api timestamp=%s request_id=%s error_code=%s "
        "status=%s exception_type=%s",
        datetime.now(timezone.utc).isoformat(),
        request_id,
        code,
        status_code,
        type(exc).__name__,
    )
    return payload, status_code


def api_error_response(exc, request, response=None):
    """Build the same envelope for errors raised in views and DRF's exception path."""
    payload, status_code = error_payload(exc, request, response)
    result = Response(payload, status=status_code)
    if response is not None:
        for header, value in response.items():
            if header.lower() != "content-type":
                result[header] = value
    result["X-Request-ID"] = payload["request_id"]
    return result


def exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    request = context.get("request")
    return api_error_response(exc, request, response)


def not_found(request, exception=None):
    """Return JSON for paths outside DRF too; this repository exposes an API, not HTML pages."""
    payload, status_code = error_payload(
        NotFound(), request,
    )
    response = JsonResponse(payload, status=status_code)
    response["X-Request-ID"] = payload["request_id"]
    return response


def server_error(request):
    """Return a safe JSON 500 for Django failures outside a DRF view."""
    payload, status_code = error_payload(RuntimeError("unhandled Django error"), request)
    response = JsonResponse(payload, status=status_code)
    response["X-Request-ID"] = payload["request_id"]
    return response
