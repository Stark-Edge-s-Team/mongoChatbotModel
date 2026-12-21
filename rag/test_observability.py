from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from django.db import DatabaseError
from django.http import HttpResponse, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase

from rag import middleware
from rag.services import (
    embedding_service,
    embedding_store,
    llm_service,
    mongo_service,
    rag_service,
    retrieval_logger,
)


class RequestLogTests(SimpleTestCase):
    def test_request_log_id_matches_response_header(self):
        request = RequestFactory().get("/api/v1/health/")
        request_log = middleware.request_log_middleware(lambda req: HttpResponse("ok"))

        with patch.object(middleware.logger, "info") as log:
            response = request_log(request)

        request_id = response["X-Request-ID"]
        self.assertEqual(len(request_id), 32)
        self.assertEqual(log.call_args.args[2], request_id)
        self.assertIn("route=%s", log.call_args.args[0])

    def test_streaming_request_keeps_request_id_until_completion(self):
        observed_request_ids = []
        request = RequestFactory().get("/api/v1/health/")

        def view(req):
            def content():
                observed_request_ids.append(retrieval_logger.get_request_id())
                yield b"ok"

            return StreamingHttpResponse(content())

        request_log = middleware.request_log_middleware(view)
        with patch.object(middleware.logger, "info") as log:
            response = request_log(request)
            request_id = response["X-Request-ID"]
            self.assertEqual(b"".join(response.streaming_content), b"ok")

        self.assertEqual(observed_request_ids, [request_id])
        self.assertEqual(log.call_args.args[2], request_id)


class DependencyMetricsTests(SimpleTestCase):
    def test_query_trace_records_qdrant_latency_metric(self):
        with patch.object(retrieval_logger, "log_dependency_metric") as metric:
            trace = retrieval_logger.QueryTrace(operation="ask", question="question")
            trace.record_event(
                collection="qdrant_all", method="qdrant.vector_search",
                duration_ms=12.5, status="error",
            )

        metric.assert_called_once_with("qdrant", "qdrant.vector_search", 12.5, "error")

    def test_mongodb_command_listener_logs_operation_latency(self):
        event = SimpleNamespace(command_name="find", duration_micros=2500)

        with patch.object(retrieval_logger, "log_dependency_metric") as metric:
            mongo_service._MongoMetricsListener().succeeded(event)

        metric.assert_called_once_with("mongodb", "find", 2.5, "ok")

    def test_qdrant_client_proxy_logs_success_and_failure(self):
        client = Mock()
        client.count.return_value = SimpleNamespace(count=4)
        client.retrieve.side_effect = RuntimeError("offline")
        proxy = embedding_store._TimedQdrantClient(client)

        with patch.object(retrieval_logger, "log_dependency_metric") as metric:
            self.assertEqual(proxy.count().count, 4)
            with self.assertRaises(RuntimeError):
                proxy.retrieve()

        self.assertEqual(
            [call.args[0:2] + call.args[3:4] for call in metric.call_args_list],
            [("qdrant", "count", "ok"), ("qdrant", "retrieve", "error")],
        )

    def test_llm_completion_logs_provider_usage_and_latency(self):
        client = Mock()
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(
                message=SimpleNamespace(content="answer"),
                finish_reason="stop",
            )],
            usage=SimpleNamespace(prompt_tokens=21, completion_tokens=5, total_tokens=26),
        )
        config = {
            "model": "test-model", "max_tokens_param": "max_tokens",
            "provider": "groq", "temperature": "0", "reasoning_effort": "",
            "base_url": "https://provider.example", "timeout": 10,
        }

        with patch.object(retrieval_logger, "log_dependency_metric") as metric:
            answer = llm_service._complete_with_client(client, config, [], 100, 10)

        self.assertEqual(answer, "answer")
        metric.assert_called_once()
        self.assertEqual(metric.call_args.args[:2], ("llm", "completion"))
        self.assertGreaterEqual(metric.call_args.args[2], 0)
        self.assertEqual(metric.call_args.args[3], "ok")
        self.assertEqual(metric.call_args.kwargs["input_tokens"], 21)
        self.assertEqual(metric.call_args.kwargs["output_tokens"], 5)
        self.assertEqual(metric.call_args.kwargs["total_tokens"], 26)

    def test_embedding_cache_reports_hit_and_miss(self):
        embedding_service.clear_query_cache()
        vector = np.array([0.25, 0.75], dtype="float32")
        try:
            with patch.object(embedding_service, "embed_texts", return_value=np.array([vector])), \
                    patch.object(retrieval_logger, "log_dependency_metric") as metric:
                first = embedding_service.embed_query("cache metric test")
                second = embedding_service.embed_query("cache metric test")

            np.testing.assert_array_equal(first, vector)
            np.testing.assert_array_equal(second, vector)
            self.assertEqual([call.args[3] for call in metric.call_args_list], ["miss", "hit"])
        finally:
            embedding_service.clear_query_cache()

    def test_llm_health_check_probes_provider_without_generation(self):
        client = Mock()

        with patch.object(llm_service, "_get_client", return_value=client), \
                patch.object(retrieval_logger, "log_dependency_metric") as metric:
            result = llm_service.health_check()

        self.assertTrue(result["ready"])
        client.models.list.assert_called_once_with()
        self.assertEqual(metric.call_args.args[:2], ("llm", "health_check"))


class HealthCheckTests(TestCase):
    def test_health_checks_all_dependencies(self):
        vector_index = SimpleNamespace(ids=[1, 2], built_at="now")
        with patch("rag.services.mongo_service.ping", return_value=True), \
                patch("rag.services.embedding_store.count", return_value=2), \
                patch("rag.services.vector_index.get_index", return_value=vector_index), \
                patch.object(llm_service, "health_check", return_value={
                    "ready": True, "provider": "groq", "model": "test-model", "latency_ms": 4.0,
                }):
            health = rag_service.health()

        self.assertEqual(health["status"], "ok")
        self.assertTrue(health["mongo"])
        self.assertTrue(health["django_database"]["ready"])
        self.assertTrue(health["qdrant"]["ready"])
        self.assertTrue(health["llm"]["ready"])
        self.assertIn("embedding_queries", health["cache_metrics"])

    def test_database_failure_degrades_health(self):
        with patch.object(rag_service.connection, "ensure_connection", side_effect=DatabaseError("offline")), \
                patch("rag.services.mongo_service.ping", return_value=True), \
                patch("rag.services.embedding_store.count", return_value=1), \
                patch("rag.services.vector_index.get_index",
                      return_value=SimpleNamespace(ids=[1], built_at="now")), \
                patch.object(llm_service, "health_check", return_value={"ready": True}):
            health = rag_service.health()

        self.assertEqual(health["status"], "degraded")
        self.assertFalse(health["django_database"]["ready"])
