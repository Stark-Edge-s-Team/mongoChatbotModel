"""Logs one line per request (method, path, status, duration). Works for sync and async views."""
import logging
from asyncio import iscoroutinefunction
from datetime import datetime, timezone
from time import perf_counter
from uuid import uuid4

from django.utils.decorators import sync_and_async_middleware
from django.urls import Resolver404, resolve

from .services import retrieval_logger

logger = logging.getLogger("rag.http")


def _safe_route(request):
    try:
        return resolve(request.path_info).route or "/"
    except Resolver404:
        return "/unmatched"


def _log(request, response, started):
    request_id = getattr(request, "request_id", None) or uuid4().hex
    response["X-Request-ID"] = request_id
    if not request.path.startswith("/static/"):
        logger.info(
            "event=http_request component=http timestamp=%s request_id=%s method=%s route=%s "
            "status=%s duration_ms=%.0f",
            datetime.now(timezone.utc).isoformat(),
            request_id,
            request.method,
            _safe_route(request),
            response.status_code,
            (perf_counter() - started) * 1000,
        )


def _log_response(request, response, started):
    if not getattr(response, "streaming", False):
        _log(request, response, started)
        return

    request_id = getattr(request, "request_id", None) or uuid4().hex
    response["X-Request-ID"] = request_id
    content = response.streaming_content
    if response.is_async:
        async def stream():
            token = retrieval_logger.set_request_id(request_id)
            try:
                async for chunk in content:
                    yield chunk
            finally:
                try:
                    _log(request, response, started)
                finally:
                    retrieval_logger.reset_request_id(token)

        response.streaming_content = stream()
    else:
        def stream():
            token = retrieval_logger.set_request_id(request_id)
            try:
                yield from content
            finally:
                try:
                    _log(request, response, started)
                finally:
                    retrieval_logger.reset_request_id(token)

        response.streaming_content = stream()


@sync_and_async_middleware
def request_log_middleware(get_response):
    if iscoroutinefunction(get_response):
        async def middleware(request):
            started = perf_counter()
            request.request_id = uuid4().hex
            req_token = retrieval_logger.set_request_id(request.request_id)
            try:
                response = await get_response(request)
                if request.method == "HEAD" and hasattr(response, "content"):
                    response.content = b""
                _log_response(request, response, started)
                return response
            finally:
                retrieval_logger.reset_request_id(req_token)
    else:
        def middleware(request):
            started = perf_counter()
            request.request_id = uuid4().hex
            req_token = retrieval_logger.set_request_id(request.request_id)
            try:
                response = get_response(request)
                if request.method == "HEAD" and hasattr(response, "content"):
                    response.content = b""
                _log_response(request, response, started)
                return response
            finally:
                retrieval_logger.reset_request_id(req_token)
    return middleware
