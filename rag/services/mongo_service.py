"""
MongoDB access: one shared client, dynamic collection discovery, batched reads.
Credentials come from settings (.env) and never appear in logs or error messages.
"""
import logging
import threading

from bson import ObjectId
from django.conf import settings
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from pymongo.monitoring import CommandListener

from . import retrieval_logger
from .exceptions import ConfigError, MongoServiceError

logger = logging.getLogger(__name__)
_client = None
_lock = threading.Lock()
_read_only_client = None
_read_only_lock = threading.Lock()


class _MongoMetricsListener(CommandListener):
    """Record server-command duration and result without logging command contents."""

    def started(self, event):
        pass

    def succeeded(self, event):
        retrieval_logger.log_dependency_metric(
            "mongodb", event.command_name, event.duration_micros / 1000, "ok",
        )

    def failed(self, event):
        retrieval_logger.log_dependency_metric(
            "mongodb", event.command_name, event.duration_micros / 1000, "error",
        )


_mongo_metrics_listener = _MongoMetricsListener()


# Server-controlled denylist: these collections must NEVER be indexed or exposed
# through chatbot retrieval, even when they exist in MongoDB or were indexed by an
# older version. Enforced in code (unioned with settings) so no environment
# configuration can re-enable them. Keep this list central — every enforcement
# point (ingestion, planner/catalog, vector + keyword retrieval, expansion)
# consults is_blocked_collection()/blocked_collections() from here.
ALWAYS_BLOCKED_COLLECTIONS = frozenset({
    "activities",
    "rag_chat_sessions",
    "chatservicenonces",
    "_migrations",
    "superadminauditlogs",
    "trackingdevices",
    "slackworkspaces",
    "workspaceintegrationmappings",
    "permissionoverrides",
    "accessoverrides",
    "salesuserpreferences",
})


def blocked_collections() -> set:
    configured = {
        str(name).strip().lower()
        for name in getattr(settings, "BLOCKED_COLLECTIONS", [])
        if str(name).strip()
    }
    return configured | ALWAYS_BLOCKED_COLLECTIONS


def is_blocked_collection(name) -> bool:
    return str(name or "").strip().lower() in blocked_collections()


def _require(name: str) -> str:
    value = (getattr(settings, name, "") or "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}. Add it to your .env file.")
    return value


def _get_client() -> MongoClient:
    global _client
    if _client is not None:
        return _client
    uri = _require("MONGO_URI")
    with _lock:
        if _client is None:
            try:
                client = MongoClient(
                    uri,
                    serverSelectionTimeoutMS=5000,
                    appname="mongo-rag-pro",
                    event_listeners=[_mongo_metrics_listener],
                )
                client.admin.command("ping")
            except PyMongoError as exc:
                retrieval_logger.log_diagnostic(logger, logging.ERROR, "service_failure", "mongodb",
                                                "database_unavailable", exc)
                raise MongoServiceError() from exc
            _client = client
    return _client


def get_db():
    """The source database holding your data."""
    return retrieval_logger.wrap_db(_get_client()[_require("MONGO_DATABASE")])


def get_read_only_db():
    """Return the optional LLM query database using its dedicated read-only credential."""
    global _read_only_client
    if not getattr(settings, "LLM_MONGO_QUERY_ENABLED", False):
        raise ConfigError("The LLM Mongo query path is disabled.")
    uri = _require("MONGO_READ_ONLY_URI")
    if uri == (getattr(settings, "MONGO_URI", "") or "").strip():
        raise ConfigError("MONGO_READ_ONLY_URI must use a separate read-only MongoDB credential.")
    if _read_only_client is None:
        with _read_only_lock:
            if _read_only_client is None:
                try:
                    client = MongoClient(
                        uri,
                        serverSelectionTimeoutMS=5000,
                        appname="mongo-rag-read-only",
                        event_listeners=[_mongo_metrics_listener],
                    )
                    client.admin.command("ping")
                except PyMongoError as exc:
                    retrieval_logger.log_diagnostic(logger, logging.ERROR, "service_failure", "mongodb",
                                                    "database_unavailable", exc)
                    raise MongoServiceError("Could not connect with the read-only MongoDB credential.") from exc
                _read_only_client = client
    return retrieval_logger.wrap_db(_read_only_client[_require("MONGO_DATABASE")])


def traced_db():
    """Return the active database wrapped with query-retrieval tracing (even when get_db is mocked)."""
    return retrieval_logger.wrap_db(get_db())


def get_embeddings_collection():
    """Legacy helper: collection where fallback embeddings or test embeddings are stored."""
    db_name = (getattr(settings, "EMBEDDINGS_DATABASE", "") or "").strip() or _require("MONGO_DATABASE")
    coll_name = getattr(settings, "EMBEDDINGS_COLLECTION", "rag_embeddings")
    return _get_client()[db_name][coll_name]


def ping() -> bool:
    try:
        _get_client().admin.command("ping")
        return True
    except (PyMongoError, ConfigError, MongoServiceError):
        return False


def list_collections() -> list:
    """Discover collections automatically (skips system.*, our embeddings collection, exclusions)."""
    try:
        names = get_db().list_collection_names()
    except PyMongoError as exc:
        raise MongoServiceError() from exc
    skip = {name.strip().lower() for name in settings.EXCLUDE_COLLECTIONS}
    skip |= blocked_collections()
    # Do not accidentally ingest legacy embedding documents left by the previous backend.
    skip.add("rag_embeddings")
    return sorted(n for n in names if not n.startswith("system.") and n.lower() not in skip)


def iter_batches(collection: str, batch_size: int, limit: int = 0):
    """Yield lists of documents (batch_size at a time) so memory stays flat on big collections."""
    try:
        cursor = get_db()[collection].find({}).batch_size(batch_size)
        if limit and limit > 0:
            cursor = cursor.limit(limit)
        batch = []
        for doc in cursor:
            batch.append(doc)
            if len(batch) >= batch_size:
                yield batch
                batch = []
        if batch:
            yield batch
    except PyMongoError as exc:
        raise MongoServiceError(f"Failed while reading collection '{collection}'.") from exc


def get_document(collection: str, document_id: str):
    """Fetch an original document using the id saved in the embedding metadata."""
    candidates = [document_id]
    if len(document_id) == 24:
        try:
            candidates.append(ObjectId(document_id))
        except Exception:
            pass
    if document_id.lstrip("-").isdigit():
        candidates.append(int(document_id))
    try:
        return get_db()[collection].find_one({"_id": {"$in": candidates}})
    except PyMongoError as exc:
        raise MongoServiceError() from exc
