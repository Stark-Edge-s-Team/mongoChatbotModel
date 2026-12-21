"""Optional SSE token streaming: llm_service.generate_stream, the line-holdback
sanitizer, the SSE event bridge, and AskStreamView gating.

All provider/DB/chat-memory access is mocked; no network, MongoDB, or Qdrant.
"""
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory

from rag import api_views
from rag.services import llm_service, rag_service, structured_query
from rag.services.exceptions import LLMError


class _Boom(Exception):
    status_code = 500


def _chunk(text, finish_reason=None):
    return SimpleNamespace(choices=[SimpleNamespace(
        delta=SimpleNamespace(content=text), message=None, finish_reason=finish_reason)])


class _FakeCompletions:
    def __init__(self, script):
        self.script = script          # list of chunks, or exception to raise mid-iteration
        self.calls = []
        self.closed = False

    def create(self, **kwargs):
        self.calls.append(kwargs)
        script = self.script
        outer = self

        class _Stream:
            def __iter__(self):
                for item in script:
                    if isinstance(item, BaseException):
                        raise item
                    yield item

            def close(self):
                outer.closed = True

        return _Stream()


def _fake_client(script):
    client = Mock()
    client.chat.completions = _FakeCompletions(script)
    return client


def _fallback_config():
    return {"provider": "groq", "model": "fallback-model", "api_key": "fb-key",
            "base_url": "https://fallback.example/", "max_tokens_param": "max_tokens",
            "temperature": "0", "reasoning_effort": "", "timeout": 30}


class GenerateStreamTests(SimpleTestCase):
    def test_yields_chunks_with_stream_flag(self):
        client = _fake_client([_chunk("Hel"), _chunk("lo"), _chunk("", "stop")])
        with patch.object(llm_service, "_get_client", return_value=client), \
                patch.object(llm_service, "_fallback_config", return_value=None):
            pieces = list(llm_service.generate_stream("q", "ctx"))
        self.assertEqual(pieces, ["Hel", "lo"])
        self.assertTrue(client.chat.completions.calls[0]["stream"])

    def test_primary_failure_before_first_chunk_uses_fallback(self):
        primary = _fake_client([_Boom("down")])
        fallback = _fake_client([_chunk("from-fallback"), _chunk("", "stop")])
        with patch.object(llm_service, "_fallback_config", return_value=_fallback_config()), \
                patch.object(llm_service, "_get_client", side_effect=[primary, fallback]):
            pieces = list(llm_service.generate_stream("q", "ctx"))
        self.assertEqual(pieces, ["from-fallback"])
        self.assertEqual(len(fallback.chat.completions.calls), 1)

    def test_failure_after_first_chunk_does_not_fallback(self):
        primary = _fake_client([_chunk("partial "), _Boom("mid-stream failure")])
        fallback = _fake_client([_chunk("should-not-run")])
        with patch.object(llm_service, "_fallback_config", return_value=_fallback_config()), \
                patch.object(llm_service, "_get_client", side_effect=[primary, fallback]) as get_client, \
                self.assertRaises(LLMError):
            list(llm_service.generate_stream("q", "ctx"))
        self.assertEqual(get_client.call_count, 1)   # fallback client never requested

    def test_empty_stream_length_finish_reason_raises(self):
        client = _fake_client([_chunk("", "length")])
        with patch.object(llm_service, "_get_client", return_value=client), \
                patch.object(llm_service, "_fallback_config", return_value=None), \
                self.assertRaises(LLMError) as cm:
            list(llm_service.generate_stream("q", "ctx"))
        self.assertIn("output tokens", cm.exception.message)


class StreamSanitizerTests(SimpleTestCase):
    def test_credential_line_and_hex_id_never_emitted(self):
        out = []
        sanitizer = rag_service._StreamSanitizer(out.append)
        sanitizer.feed("Hello\npass")
        self.assertEqual(out, ["Hello\n"])                       # partial line held back
        sanitizer.feed("word: secret123\nid 68f0d3a8445a827910e3956d done\nTail")
        sanitizer.finish()
        preview = "".join(out)
        self.assertNotIn("secret123", preview)
        self.assertNotIn("68f0d3a8445a827910e3956d", preview)
        self.assertIn("[credentials redacted]", preview)
        self.assertTrue(preview.endswith("Tail"))

    def test_long_single_line_answer_streams_before_finish(self):
        # Regression: single-paragraph answers (no newlines) previously emitted
        # nothing until end-of-stream, so the UI showed no gradual tokens.
        text = ("Shubham has completed eleven tasks this month and the team appreciates "
                "the consistent effort on the releases deadlines and reviews ")
        out = []
        sanitizer = rag_service._StreamSanitizer(out.append)
        for i in range(0, len(text), 12):
            sanitizer.feed(text[i:i + 12])
        self.assertTrue(out, "expected gradual emissions before finish()")
        self.assertTrue("".join(out) != text)   # tail still held back
        sanitizer.finish()
        self.assertEqual("".join(out), text)

    def test_long_line_hex_id_and_credential_value_never_emitted(self):
        text = ("word " * 40) + "id 68f0d3a8445a827910e3956d " + ("more " * 40) \
            + "password: secretvalue123 " + ("tail " * 20)
        out = []
        sanitizer = rag_service._StreamSanitizer(out.append)
        for i in range(0, len(text), 17):
            sanitizer.feed(text[i:i + 17])
        sanitizer.finish()
        preview = "".join(out)
        self.assertNotIn("68f0d3a8445a827910e3956d", preview)
        self.assertNotIn("secretvalue123", preview)

    def test_hex_id_split_across_chunks_held_until_line_complete(self):
        out = []
        sanitizer = rag_service._StreamSanitizer(out.append)
        sanitizer.feed("user 68f0")
        self.assertEqual(out, [])
        sanitizer.feed("d3a8445a827910e3956d end\n")
        self.assertNotIn("68f0", "".join(out))


class ExactAnswerStreamingTests(SimpleTestCase):
    def _exact(self):
        return structured_query.ExactResult(
            collection="users", total=1, records=[], conditions="all",
            complete=True, source="planner", operation="list", context="ctx")

    def test_error_after_partial_stream_propagates_instead_of_degraded(self):
        def flaky(*args, **kwargs):
            yield "partial line\n"
            raise LLMError("provider died")

        with patch.object(llm_service, "generate_stream", flaky), \
                self.assertRaises(LLMError):
            rag_service._exact_answer("q", self._exact(), stream_sink=lambda piece: None)

    def test_error_before_any_token_keeps_degraded_fallback(self):
        def down(*args, **kwargs):
            raise LLMError("provider down")
            yield                                      # pragma: no cover - makes it a generator

        emitted = []
        with patch.object(llm_service, "generate_stream", down):
            result = rag_service._exact_answer("q", self._exact(), stream_sink=emitted.append)
        self.assertTrue(result["degraded"])
        self.assertEqual(emitted, [])


def _prepared():
    return {"data": {"question": "hi"}, "token_user_id": None, "resolved_scope": None,
            "http_request": Mock(), "owner_id": "guest:anon", "session": None,
            "session_id": None, "history": [], "service_edit_index": None, "edit_index": None}


class StreamEventsTests(SimpleTestCase):
    def test_token_then_done_events_with_saved_session(self):
        def fake_ask(question, stream_sink=None, **kwargs):
            self.assertIsNotNone(stream_sink)
            stream_sink("Hello\n")
            stream_sink("World\n")
            return {"question": question, "answer": "Hello\nWorld", "sources": [], "timings_ms": {}}

        with patch.object(rag_service, "ask", fake_ask), \
                patch.object(api_views.chat_memory, "save_exchange", return_value=Mock(pk=42)):
            events = list(api_views._stream_ask_events(_prepared(), Mock()))
        self.assertTrue(events[0].startswith("event: token"))
        self.assertIn("Hello", events[0])
        self.assertTrue(events[-1].startswith("event: done"))
        self.assertIn('"session_id": "42"', events[-1])
        self.assertIn('"streaming": true', events[-1])

    def test_chatbot_error_becomes_error_event(self):
        def fake_ask(question, stream_sink=None, **kwargs):
            stream_sink("part\n")
            raise LLMError("provider down")

        with patch.object(rag_service, "ask", fake_ask):
            events = list(api_views._stream_ask_events(_prepared(), Mock()))
        self.assertTrue(events[-1].startswith("event: error"))
        self.assertIn("llm_unavailable", events[-1])
        self.assertFalse(any(e.startswith("event: done") for e in events))

    def test_client_cancellation_produces_no_error_or_done(self):
        def fake_ask(question, stream_sink=None, **kwargs):
            stream_sink("part\n")
            raise rag_service._StreamCancelled()

        with patch.object(rag_service, "ask", fake_ask):
            events = list(api_views._stream_ask_events(_prepared(), Mock()))
        self.assertEqual(len(events), 1)
        self.assertTrue(events[0].startswith("event: token"))

    def test_ask_wrapper_forwards_stream_sink(self):
        seen = {}

        def fake_impl(*args, **kwargs):
            seen.update(kwargs)
            return {"answer": "ok", "sources": []}

        with patch.object(rag_service, "_ask_impl", fake_impl):
            result = rag_service.ask("q", stream_sink=lambda piece: None)
        self.assertEqual(result["answer"], "ok")
        self.assertIsNotNone(seen.get("stream_sink"))


class AskStreamViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def test_disabled_streaming_falls_back_to_normal_json(self):
        request = self.factory.post("/api/v1/ask/stream/", {"question": "hi"}, format="json")
        with override_settings(CHATBOT_STREAMING_ENABLED=False), \
                patch.object(api_views, "_normal_ask_response",
                             return_value=api_views.Response({"answer": "normal"})) as normal:
            response = api_views.AskStreamView.as_view()(request)
        normal.assert_called_once()
        self.assertEqual(response.data, {"answer": "normal"})

    def test_enabled_streaming_returns_sse(self):
        request = self.factory.post("/api/v1/ask/stream/", {"question": "hi"}, format="json")

        def fake_events(prepared, req):
            yield 'event: token\ndata: {"text": "hi"}\n\n'
            yield 'event: done\ndata: {"answer": "hi"}\n\n'

        with override_settings(CHATBOT_STREAMING_ENABLED=True), \
                patch.object(api_views, "_prepare_ask", return_value=_prepared()), \
                patch.object(api_views, "_stream_ask_events", fake_events):
            response = api_views.AskStreamView.as_view()(request)
        self.assertEqual(response["Content-Type"], "text/event-stream")
        body = b"".join(response.streaming_content).decode("utf-8")
        self.assertIn("event: token", body)
        self.assertIn("event: done", body)

    def test_accept_event_stream_does_not_406(self):
        # Real SSE clients send Accept: text/event-stream; DRF negotiation must accept it.
        request = self.factory.post("/api/v1/ask/stream/", {"question": "hi"}, format="json",
                                    HTTP_ACCEPT="text/event-stream")

        def fake_events(prepared, req):
            yield 'event: done\ndata: {"answer": "hi"}\n\n'

        with override_settings(CHATBOT_STREAMING_ENABLED=True), \
                patch.object(api_views, "_prepare_ask", return_value=_prepared()), \
                patch.object(api_views, "_stream_ask_events", fake_events):
            response = api_views.AskStreamView.as_view()(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/event-stream")

    def test_flag_is_read_at_request_time(self):
        with override_settings(CHATBOT_STREAMING_ENABLED=True):
            self.assertTrue(rag_service.streaming_enabled())
        with override_settings(CHATBOT_STREAMING_ENABLED=False):
            self.assertFalse(rag_service.streaming_enabled())
