
"""Versioned Django REST Framework API for chatbot integrations."""
import hashlib
import hmac
import json
import logging
import queue
import threading
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.http import StreamingHttpResponse
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from . import api_serializers
from .api_errors import api_error_response
from .services import (
    authorization_service,
    chat_memory,
    ingestion_service,
    mem0_memory,
    rag_service,
    retrieval_logger,
    token_service,
)
from .services.anonymous_session import get_chat_owner
from .services.exceptions import (
    AuthError,
    AuthorizationError,
    ChatbotError,
    ConfigError,
    InvalidRequestError,
    MemoryServiceError,
)

logger = logging.getLogger("rag.api_views")


def _error_response(exc, request):
    return api_error_response(exc, request)


def _validate_user_token(request, user_id=None, email=None, workspace_id=None, return_scope=False):
    authorization = request.headers.get("Authorization", "")
    if not authorization and not user_id:
        return (None, None) if return_scope else None
    if not settings.CHAT_JWT_SECRET:
        raise ConfigError("Account sign-in is temporarily unavailable because server authentication is not configured.")

    scheme, _, token = authorization.partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise AuthError("A valid account token is required.")
    claims = token_service.decode_chat_token(token)
    if claims.get("type") not in (None, "access"):
        raise AuthError("The account token is invalid or expired.")
    token_user_id = token_service.user_id_from_claims(claims)
    if user_id and token_user_id != str(user_id):
        raise AuthError("The account token does not match the supplied user ID.")
    token_email = claims.get("email")
    if email and token_email and email.strip().casefold() != str(token_email).strip().casefold():
        raise AuthError("The account token does not match the supplied email.")
    workspace_id = workspace_id or token_service.workspace_id_from_claims(claims)
    scope = authorization_service.resolve_scope(token_user_id, email=email or token_email,
                                                workspace_id=workspace_id)
    return (token_user_id, scope) if return_scope else token_user_id


def _set_chat_owner(request, user_id, workspace_id=None):
    request.chat_workspace_id = workspace_id
    if user_id:
        owner_hash = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
        request.session["chat_owner_id"] = f"account:{owner_hash[:56]}"
    elif str(request.session.get("chat_owner_id", "")).startswith("account:"):
        request.session["chat_owner_id"] = uuid4().hex


def _prepare_ask(request):
    """Shared AskView/AskStreamView preparation: serializer, token/scope, session, history.

    Returns a prepared dict, or a ready-made Response for the unknown-session 404.
    ChatbotError carries `_ask_data` so callers can trace the question on pre-ask failures.
    """
    serializer = api_serializers.AskRequestSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    try:
        token_user_id, resolved_scope = _validate_user_token(
            request, data.get("user_id"), data.get("email"), data.get("workspace_id") or None,
            return_scope=True)
        http_request = request._request
        _set_chat_owner(http_request, token_user_id,
                        resolved_scope.workspace_id if resolved_scope else None)
        owner_id = get_chat_owner(http_request)
        session_id = data.get("session_id")
        session = chat_memory.get_session(http_request, session_id) if session_id else None
        if session_id and session is None and chat_memory.session_exists(session_id):
            return api_error_response(NotFound(), request)

        history_state = chat_memory.get_history_state(session)
        edit_index = data.get("edit_index")
        service_edit_index = None
        passed_history = data.get("history")
        use_context = settings.CHAT_CONTEXT_ENABLED and data.get("use_context", True)
        if use_context and passed_history:
            history = []
            for turn in passed_history:
                if isinstance(turn, dict):
                    q = turn.get("question") or (turn.get("content") if turn.get("role") == "user" else None)
                    a = turn.get("answer") or (turn.get("content") if turn.get("role") in ("assistant", "bot") else None)
                    if "question" in turn and "answer" in turn:
                        history.append({"question": str(turn["question"]), "answer": str(turn["answer"])})
                    elif q:
                        history.append({"question": str(q), "answer": str(a or "")})
                    elif a and history and not history[-1].get("answer"):
                        history[-1]["answer"] = str(a)
        elif use_context:
            history = history_state["turns"]
        else:
            history = []
        if edit_index is not None:
            offset = history_state["offset"]
            if not offset <= edit_index < offset + len(history_state["turns"]):
                raise InvalidRequestError(
                    f"This turn is outside the {chat_memory.MAX_TURNS}-turn edit history. "
                    "Refresh the chat and edit a more recent turn."
                )
            service_edit_index = edit_index - offset if use_context else None
    except ChatbotError as exc:
        exc._ask_data = data
        raise
    return {
        "data": data, "token_user_id": token_user_id, "resolved_scope": resolved_scope,
        "http_request": http_request, "owner_id": owner_id, "session": session,
        "session_id": session_id, "history": history,
        "service_edit_index": service_edit_index, "edit_index": edit_index,
    }


def _ask_kwargs(prepared):
    data = prepared["data"]
    return {
        "top_k": data.get("top_k"),
        "collections": data.get("collections") or None,
        "hops": data.get("hops"),
        "edit_index": prepared["service_edit_index"],
        "user_id": prepared["token_user_id"] or prepared["owner_id"],
        "email": data.get("email") or None,
        "history": prepared["history"],
        "workspace_id": prepared["resolved_scope"].workspace_id if prepared["resolved_scope"] else None,
        "resolved_scope": prepared["resolved_scope"],
    }


def _save_exchange(prepared, result):
    return chat_memory.save_exchange(
        prepared["http_request"], prepared["session"], prepared["data"]["question"], result["answer"],
        sources=result.get("sources", []), session_id=prepared["session_id"],
        edit_index=prepared["edit_index"],
        workspace_id=prepared["resolved_scope"].workspace_id if prepared["resolved_scope"] else None)


def _trace_pre_ask_error(exc, request, data):
    trace, token = retrieval_logger.start_trace(
        operation="ask",
        question=str(data.get("question") or ""),
        user_id=str(data.get("user_id") or "") or None,
        workspace_id=str(data.get("workspace_id") or "") or None,
    )
    status_label = "denied" if isinstance(exc, (AuthError, AuthorizationError)) else "error"
    retrieval_logger.set_intent(
        "auth_rejected" if status_label == "denied" else "request_error",
        "Rejected in AskView before retrieval",
    )
    retrieval_logger.finish_trace(trace, token, status=status_label, error_message=exc.code)


def _normal_ask_response(request):
    """The existing non-streaming /ask/ flow, shared by AskView and disabled AskStreamView."""
    data, ask_invoked = {}, False
    try:
        prepared = _prepare_ask(request)
        if isinstance(prepared, Response):
            return prepared
        data = prepared["data"]
        ask_invoked = True
        result = rag_service.ask(data["question"], **_ask_kwargs(prepared))
        session = _save_exchange(prepared, result)
        return Response({
            **result,
            "sources": result.get("sources", []),
            "session_id": str(session.pk),
        })
    except ChatbotError as exc:
        if not ask_invoked:
            _trace_pre_ask_error(exc, request, getattr(exc, "_ask_data", data))
        return _error_response(exc, request)


def _sse_event(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _stream_ask_events(prepared, request):
    """Run ask() in a worker thread and relay sink tokens to the SSE client as they arrive.

    Events: `token` {text}, `ping` comments while waiting, `error` {error, code,
    status_code}, finally `done` {<full ask result>, sources, session_id, streaming}.
    The `done` answer is authoritative (fully sanitized); streamed previews are
    line-scrubbed but may differ slightly (e.g. ID-to-name resolution).
    """
    pieces = queue.Queue()
    cancelled = threading.Event()
    outcome = {}

    def sink(piece):
        if cancelled.is_set():
            raise rag_service._StreamCancelled()
        pieces.put(piece)

    def run():
        try:
            outcome["result"] = rag_service.ask(
                prepared["data"]["question"], stream_sink=sink, **_ask_kwargs(prepared))
        except BaseException as exc:   # reported to the client as an SSE error event below
            outcome["error"] = exc
        finally:
            pieces.put(None)
            connection.close()         # this thread's Django DB connection

    worker = threading.Thread(target=run, daemon=True, name="ask-stream")
    worker.start()
    try:
        while True:
            try:
                piece = pieces.get(timeout=15)
            except queue.Empty:
                yield ": ping\n\n"
                continue
            if piece is None:
                break
            yield _sse_event("token", {"text": piece})
    except GeneratorExit:
        cancelled.set()                # next sink call aborts generation in the worker
        raise
    cancelled.set()
    worker.join()

    error = outcome.get("error")
    if error is not None:
        if isinstance(error, rag_service._StreamCancelled):
            return
        if isinstance(error, ChatbotError):
            yield _sse_event("error", {"error": error.message, "code": error.code,
                                       "status_code": error.status_code})
        else:
            logger.exception("event=ask_stream_failed component=rag_service")
            yield _sse_event("error", {"error": "An unexpected server error occurred.",
                                       "code": "internal_error", "status_code": 500})
        return

    result = outcome["result"]
    try:
        session_id = str(_save_exchange(prepared, result).pk)
    except Exception:
        logger.exception("event=ask_stream_session_save_failed component=chat_memory")
        session_id = None
    yield _sse_event("done", {**result, "sources": result.get("sources", []),
                              "session_id": session_id, "streaming": True})


class AskView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        return _normal_ask_response(request)


class _EventStreamRenderer:
    """Negotiation-only renderer so `Accept: text/event-stream` does not 406.

    Actual streaming responses are Django StreamingHttpResponse objects that DRF
    passes through unrendered; this renderer is never asked to render them.
    """
    media_type = "text/event-stream"
    format = "sse"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return b""

    def get_initial_content_type(self):
        return self.media_type


class AskStreamView(APIView):
    """SSE twin of AskView: token events while the answer generates, then a final done event.

    Gated per request by rag_service.streaming_enabled() (CHATBOT_STREAMING_ENABLED):
    when disabled this endpoint returns exactly the normal JSON response.
    Auth/scope/history preparation happens before the stream starts, so pre-stream
    failures use the normal JSON error envelope; failures mid-stream arrive as an
    SSE `error` event (HTTP status is already 200 by then).
    """
    permission_classes = [AllowAny]
    renderer_classes = [JSONRenderer, _EventStreamRenderer]

    def finalize_response(self, request, response, *args, **kwargs):
        # JSON fallback responses (streaming disabled / pre-stream errors) must
        # render as JSON even when the client negotiated text/event-stream.
        if isinstance(response, Response) and getattr(request, "accepted_media_type", None) == "text/event-stream":
            request.accepted_renderer = JSONRenderer()
            request.accepted_media_type = "application/json"
        return super().finalize_response(request, response, *args, **kwargs)

    def post(self, request):
        if not rag_service.streaming_enabled():
            return _normal_ask_response(request)
        try:
            prepared = _prepare_ask(request)
        except ChatbotError as exc:
            _trace_pre_ask_error(exc, request, getattr(exc, "_ask_data", {}))
            return _error_response(exc, request)
        if isinstance(prepared, Response):
            return prepared
        response = StreamingHttpResponse(_stream_ask_events(prepared, request),
                                         content_type="text/event-stream")
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class MemoryDeleteView(APIView):
    permission_classes = [AllowAny]

    def delete(self, request):
        serializer = api_serializers.MemoryDeleteRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            token_user_id, scope = _validate_user_token(
                request, data.get("user_id"), data.get("email"), data["workspace_id"], return_scope=True)
            if not token_user_id:
                raise AuthError("A valid account token is required.")
            if not settings.MEM0_ENABLED or not settings.MEM0_API_KEY:
                raise MemoryServiceError("Memory features are currently unavailable.")
            if not mem0_memory.delete_all(scope.chat_owner_id, scope.workspace_id):
                raise MemoryServiceError("Memory could not be deleted right now. Please try again.")
            return Response({"deleted": True})
        except ChatbotError as exc:
            return _error_response(exc, request)


class SearchView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = api_serializers.SearchRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            token_user_id, resolved_scope = _validate_user_token(
                request, data.get("user_id"), data.get("email"), data.get("workspace_id") or None,
                return_scope=True)
            _set_chat_owner(request._request, token_user_id,
                            resolved_scope.workspace_id if resolved_scope else None)
            result = rag_service.search(
                data["query"],
                top_k=data.get("top_k"),
                collections=data.get("collections") or None,
                hybrid=data.get("hybrid"),
                expand=data["expand"],
                hops=data.get("hops"),
                user_id=token_user_id or get_chat_owner(request._request),
                email=data.get("email") or None,
                workspace_id=resolved_scope.workspace_id if resolved_scope else None,
                resolved_scope=resolved_scope,
            )
            return Response(result)
        except ChatbotError as exc:
            return _error_response(exc, request)


class HealthView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            health = rag_service.health()
            status_code = status.HTTP_200_OK if health.get("status") == "ok" else status.HTTP_503_SERVICE_UNAVAILABLE
            return Response(health, status=status_code)
        except ChatbotError as exc:
            return _error_response(exc, request)


class ChatListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            user_id, scope = _validate_user_token(request, return_scope=True)
            _set_chat_owner(request._request, user_id, scope.workspace_id if scope else None)
            return Response(chat_memory.list_sessions(request._request, request.query_params.get("page", 1)))
        except ChatbotError as exc:
            return _error_response(exc, request)


class ChatDetailView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, session_id):
        try:
            user_id, scope = _validate_user_token(request, return_scope=True)
            _set_chat_owner(request._request, user_id, scope.workspace_id if scope else None)
            session = chat_memory.get_session(request._request, session_id)
            if session is None:
                return api_error_response(NotFound(), request)
            return Response({
                "session_id": str(session.pk),
                "title": session.title,
                "turns": chat_memory.get_history(session),
                "offset": max(session.messages.filter(role="user").count() - chat_memory.MAX_TURNS, 0),
                "messages": chat_memory.get_messages(session),
            })
        except ChatbotError as exc:
            return _error_response(exc, request)


class ChatRenameView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, session_id):
        serializer = api_serializers.RenameChatSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        title = serializer.validated_data["title"]
        try:
            user_id, scope = _validate_user_token(request, return_scope=True)
            _set_chat_owner(request._request, user_id, scope.workspace_id if scope else None)
            if not chat_memory.rename_session(request._request, session_id, title):
                return api_error_response(NotFound(), request)
            return Response({"success": True, "title": title})
        except ChatbotError as exc:
            return _error_response(exc, request)


class ChatDeleteView(APIView):
    permission_classes = [AllowAny]

    def delete(self, request, session_id):
        try:
            user_id, scope = _validate_user_token(request, return_scope=True)
            _set_chat_owner(request._request, user_id, scope.workspace_id if scope else None)
            chat_memory.delete_session(request._request, session_id)
            return Response({"success": True})
        except ChatbotError as exc:
            return _error_response(exc, request)

    def post(self, request, session_id):
        return self.delete(request, session_id)


class IngestView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def _authorize(self, request):
        token = settings.INGEST_TOKEN
        if not token:
            raise AuthError("Ingestion over HTTP is disabled. Configure the server-side ingest token.")
        supplied = request.headers.get("Authorization", "")
        expected = f"Bearer {token}"
        if not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
            raise AuthError()

    def get(self, request):
        try:
            self._authorize(request)
            return Response(ingestion_service.job_status())
        except ChatbotError as exc:
            return _error_response(exc, request)

    def post(self, request):
        try:
            self._authorize(request)
            serializer = api_serializers.IngestRequestSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            data = serializer.validated_data
            job = ingestion_service.start_job(
                collections=data.get("collections") or None,
                full=data["full"],
                max_docs=data.get("max_docs", 0),
            )
            return Response(job, status=status.HTTP_202_ACCEPTED)
        except ChatbotError as exc:
            return _error_response(exc, request)


