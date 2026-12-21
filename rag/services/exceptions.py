"""Custom errors. Each has a safe user-facing message and an HTTP status code."""


class ChatbotError(Exception):
    status_code = 500
    code = "internal_error"
    default_message = "Something went wrong."

    def __init__(self, message=None):
        self.message = message or self.default_message
        super().__init__(self.message)


class ConfigError(ChatbotError):
    status_code = 503
    code = "configuration_error"
    default_message = "The server is missing required configuration."


class MongoServiceError(ChatbotError):
    status_code = 503
    code = "database_unavailable"
    default_message = "Could not reach MongoDB. Check MONGO_URI and that the server is running."


class NetworkConnectionError(ChatbotError):
    status_code = 503
    code = "network_unavailable"
    default_message = "No internet connection. Please check your network connection and try again."


class EmptyDatabaseError(ChatbotError):
    status_code = 404
    code = "no_documents"
    default_message = "The database has no documents to index."


class VectorStoreError(ChatbotError):
    status_code = 503
    code = "vector_store_unavailable"
    default_message = "The search index is unavailable. Run: python manage.py ingest"


class EmbeddingError(ChatbotError):
    status_code = 503
    code = "embedding_unavailable"
    default_message = "Could not generate embeddings."


class IngestionError(ChatbotError):
    status_code = 400
    code = "ingestion_failed"
    default_message = "Ingestion failed."


class IngestionBusyError(ChatbotError):
    status_code = 409
    code = "ingestion_busy"
    default_message = "An ingestion job is already running."


class AuthError(ChatbotError):
    status_code = 401
    code = "authentication_required"
    default_message = "Missing or invalid token."


class AuthorizationError(ChatbotError):
    status_code = 403
    code = "permission_denied"
    default_message = "Your account is not authorized to access this information."


class LLMError(ChatbotError):
    status_code = 502
    code = "llm_unavailable"
    default_message = "The language model is unavailable right now. Please try again shortly."


class LLMRateLimitError(LLMError):
    status_code = 503
    code = "llm_rate_limited"


class LLMTimeoutError(LLMError):
    status_code = 504
    code = "llm_timeout"


class LLMConnectionError(LLMError):
    status_code = 503
    code = "llm_connection_failed"


class MemoryServiceError(ChatbotError):
    status_code = 503
    code = "memory_service_unavailable"
    default_message = "Memory features are temporarily unavailable. Please try again."


class InvalidRequestError(ChatbotError):
    status_code = 400
    code = "invalid_request"
    default_message = "Invalid request."
