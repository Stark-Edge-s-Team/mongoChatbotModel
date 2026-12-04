"""Consistent JSON error envelope for REST API failures."""
import logging

from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger("rag.api")


def exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    if response is None:
        request = context.get("request")
        request_id = getattr(getattr(request, "_request", request), "request_id", "unknown")
        logger.error("Unhandled API exception type=%s request_id=%s", type(exc).__name__, request_id)
        return Response({"error": "An unexpected server error occurred.", "request_id": request_id}, status=500)
    if response is not None and isinstance(response.data, dict) and "detail" in response.data:
        response.data = {"error": str(response.data["detail"])}
    return response
