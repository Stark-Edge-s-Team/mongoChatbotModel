"""Query Retrieval Transparency System.

Tracks, for every user query:
1. Detected user intent and routing reason.
2. MongoDB / vector collections accessed and why.
3. Actual sanitized queries and retrieval methods executed.
4. Number of documents retrieved per step and in total.
5. Execution status and retrieval / total latency in milliseconds.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import json
import logging
import re
import time
from uuid import uuid4

from bson import ObjectId

logger = logging.getLogger("rag.retrieval_trace")

_ACTIVE_TRACE: ContextVar["QueryTrace | None"] = ContextVar("rag_active_trace", default=None)
_REQUEST_ID: ContextVar[str | None] = ContextVar("rag_request_id", default=None)
_REASON_HINT: ContextVar[str | None] = ContextVar("rag_reason_hint", default=None)

_SENSITIVE_KEY_PARTS = (
    "password", "passwd", "secret", "token", "apikey", "api_key",
    "private_key", "salt", "hash", "otp", "authorization",
)

_COLLECTION_PURPOSES = {
    "users": "Resolve employee profiles, names, roles, or IDs",
    "workspaces": "Resolve company/workspace metadata and isolation",
    "workspacememberships": "Verify workspace membership and workspace-specific roles",
    "memberships": "Verify workspace membership records",
    "boards": "Query project records, statuses, and team members",
    "cards": "Query tasks, assignees, or nested loggedTime entries",
    "subtasks": "Query subtask work items",
    "subtasknanos": "Query granular subtask nano items",
    "lists": "Resolve task workflow columns/stages",
    "departments": "Query organization departments",
    "teams": "Query functional teams",
    "roles": "Query role definitions",
    "attendancedays": "Query daily attendance, punch-in/out, and work mode",
    "attendancesessions": "Query attendance session punch logs",
    "leaverequests": "Query employee leave requests, approvals, and status",
    "leavetypes": "Resolve configured leave type categories",
    "leaveaccrualbuckets": "Query employee leave quota and remaining balances",
    "leavepolicies": "Query leave policy metadata",
    "leavepolicyversions": "Query leave policy rules and credit schedules",
    "holidays": "Query company holidays",
    "milestones": "Query project deliverables and payment milestones",
    "milestoneapprovals": "Query milestone approval records",
    "salesrows": "Query sales leads, bids, and CRM pipeline records",
    "announcements": "Query company announcements and notices",
    "comments": "Query task comments",
    "attachments": "Query task attachments",
    "notifications": "Query user notifications",
}


def set_request_id(request_id: str | None):
    return _REQUEST_ID.set(request_id)


def reset_request_id(token) -> None:
    if token is not None:
        _REQUEST_ID.reset(token)


def get_request_id() -> str | None:
    return _REQUEST_ID.get()


def log_diagnostic(target_logger, level, event: str, component: str, error_code: str,
                   exc: Exception = None) -> None:
    """Emit bounded diagnostics without exception text, request content, or stack traces."""
    target_logger.log(
        level,
        "event=%s component=%s timestamp=%s request_id=%s error_code=%s exception_type=%s",
        event,
        component,
        datetime.now(timezone.utc).isoformat(),
        get_request_id() or "unknown",
        error_code,
        type(exc).__name__ if exc is not None else "unknown",
    )


def log_dependency_metric(component: str, operation: str, duration_ms: float,
                          status: str, **values) -> None:
    """Log bounded dependency/cache metrics without query text or provider errors."""
    allowed_values = {
        "provider", "model", "input_tokens", "output_tokens", "total_tokens",
        "cache_name", "hit",
    }
    fields = {
        key: value for key, value in values.items()
        if key in allowed_values and value is not None
    }
    suffix = " ".join(
        f"{key}={re.sub(r'[^A-Za-z0-9._:/-]', '_', str(value))[:80]}"
        for key, value in sorted(fields.items())
    )
    logger.log(
        logging.ERROR if status == "error" else logging.INFO,
        "event=dependency_metric component=%s operation=%s status=%s duration_ms=%.2f "
        "request_id=%s%s",
        component,
        operation,
        status,
        max(0.0, float(duration_ms)),
        get_request_id() or "unknown",
        f" {suffix}" if suffix else "",
    )


def get_active_trace() -> "QueryTrace | None":
    return _ACTIVE_TRACE.get()


@contextmanager
def reason_scope(reason: str):
    """Temporarily attach a specific 'why' reason to DB calls inside a block."""
    token = _REASON_HINT.set(reason)
    try:
        yield
    finally:
        _REASON_HINT.reset(token)


def _is_sensitive_key(key: str) -> bool:
    lowered = str(key or "").lower().replace("-", "_")
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def sanitize_query(value, depth: int = 0):
    """Convert MongoDB filters/pipelines/queries into bounded, secret-free JSON-safe data."""
    if depth >= 5:
        return "..."
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, re.Pattern):
        return f"/{value.pattern}/"
    if isinstance(value, str):
        return value if len(value) <= 240 else value[:237] + "..."
    if isinstance(value, dict):
        out = {}
        items = list(value.items())
        for k, v in items[:15]:
            sk = str(k)
            out[sk] = "[REDACTED]" if _is_sensitive_key(sk) else sanitize_query(v, depth + 1)
        if len(items) > 15:
            out["..."] = f"+{len(items) - 15} more keys"
        return out
    if isinstance(value, (list, tuple, set)):
        seq = list(value)
        trimmed = [sanitize_query(item, depth + 1) for item in seq[:10]]
        if len(seq) > 10:
            trimmed.append(f"... (+{len(seq) - 10} more)")
        return trimmed
    text = str(value)
    return text if len(text) <= 240 else text[:237] + "..."


def _infer_reason(collection: str, intent: str, method: str) -> str:
    hint = _REASON_HINT.get()
    if hint:
        return hint
    base = _COLLECTION_PURPOSES.get(str(collection or "").lower())
    if base:
        if intent and intent != "unknown":
            return f"{base} (for {intent})"
        return base
    return f"Access '{collection}' via {method}" + (f" (for {intent})" if intent and intent != "unknown" else "")


@dataclass
class QueryTrace:
    operation: str
    question: str
    trace_id: str = field(default_factory=lambda: uuid4().hex)
    request_id: str | None = field(default_factory=get_request_id)
    user_id: str | None = None
    workspace_id: str | None = None
    intent: str = "unknown"
    intent_reason: str = ""
    status: str = "in_progress"
    error_message: str | None = None
    started_at: float = field(default_factory=time.perf_counter)
    events: list = field(default_factory=list)
    _open_cursors: list = field(default_factory=list, repr=False)

    def set_intent(self, intent: str, reason: str = "") -> None:
        self.intent = intent
        if reason:
            self.intent_reason = reason

    def record_event(
        self,
        collection: str,
        method: str,
        query=None,
        documents_retrieved: int = 0,
        duration_ms: float = 0.0,
        why: str = None,
        status: str = "ok",
    ) -> None:
        self.events.append({
            "step": len(self.events) + 1,
            "collection": str(collection),
            "why": why or _infer_reason(collection, self.intent, method),
            "method": method,
            "query": sanitize_query(query) if query is not None else {},
            "documents_retrieved": int(documents_retrieved),
            "duration_ms": round(float(duration_ms), 2),
            "status": status,
        })
        if method.startswith("qdrant."):
            log_dependency_metric("qdrant", method, duration_ms, status)

    def flush_open_cursors(self) -> None:
        for cursor in list(self._open_cursors):
            try:
                cursor._finalize()
            except Exception:
                pass
        self._open_cursors.clear()

    def to_dict(self, total_time_ms: float = None) -> dict:
        self.flush_open_cursors()
        if total_time_ms is None:
            total_time_ms = (time.perf_counter() - self.started_at) * 1000
        retrieval_ms = round(sum(e["duration_ms"] for e in self.events), 2)
        total_docs = sum(e["documents_retrieved"] for e in self.events)

        collections_map = {}
        for ev in self.events:
            col = ev["collection"]
            entry = collections_map.get(col)
            if entry is None:
                collections_map[col] = {
                    "collection": col,
                    "why": ev["why"],
                    "queries": 1,
                    "documents_retrieved": ev["documents_retrieved"],
                    "duration_ms": ev["duration_ms"],
                }
            else:
                entry["queries"] += 1
                entry["documents_retrieved"] += ev["documents_retrieved"]
                entry["duration_ms"] = round(entry["duration_ms"] + ev["duration_ms"], 2)

        payload = {
            "trace_id": self.trace_id,
            "request_id": self.request_id,
            "operation": self.operation,
            "intent": self.intent,
            "intent_reason": self.intent_reason,
            "status": self.status,
            "collections_accessed": list(collections_map.values()),
            "total_documents_retrieved": total_docs,
            "retrieval_time_ms": retrieval_ms,
            "total_time_ms": round(float(total_time_ms), 2),
            "steps": self.events,
        }
        if self.error_message:
            payload["error"] = self.error_message
        payload["summary"] = format_human_trace(
            payload,
            question=self.question,
            user_id=self.user_id,
            workspace_id=self.workspace_id,
        )
        return payload


_METHOD_LABELS = {
    "mongodb.find_one": "MongoDB find one",
    "mongodb.find": "MongoDB find",
    "mongodb.count_documents": "MongoDB count",
    "mongodb.aggregate": "MongoDB aggregate",
    "mongodb.keyword_search": "Keyword text search",
    "qdrant.vector_search": "Qdrant vector search",
    "qdrant.multi_hop_expand": "Qdrant multi-hop expand",
    "rrf.fuse_and_fetch": "RRF fusion + doc fetch",
    "cache.get": "Answer cache lookup",
}

_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{24,32}$")


def _short_val(val) -> str:
    """Render a scalar or ID compactly for human reading."""
    if isinstance(val, str):
        if _HEX_ID_RE.match(val):
            return f"{val[:8]}..{val[-4:]}"
        return f'"{val}"' if len(val) <= 60 else f'"{val[:57]}..."'
    if isinstance(val, list):
        # Deduplicate while preserving order for repeated IDs in $in clauses
        seen = []
        for item in val:
            s = _short_val(item)
            if s not in seen:
                seen.append(s)
        if len(seen) == 1:
            return seen[0]
        preview = ", ".join(seen[:4])
        return f"[{preview}, +{len(seen) - 4} more]" if len(seen) > 4 else f"[{preview}]"
    if isinstance(val, dict):
        return json.dumps(val, default=str)
    return str(val)


def _format_filter_human(flt) -> str:
    """Turn a MongoDB filter dict into a plain-English predicate string."""
    if not isinstance(flt, dict) or not flt:
        return "all documents (no filter)"

    op_map = {"$gt": ">", "$gte": ">=", "$lt": "<", "$lte": "<=", "$ne": "!="}
    clauses = []
    for key, val in flt.items():
        if key == "$and" and isinstance(val, list):
            sub = [f"({_format_filter_human(item)})" for item in val if isinstance(item, dict)]
            clauses.append(" AND ".join(sub))
        elif key == "$or" and isinstance(val, list):
            sub = [f"({_format_filter_human(item)})" for item in val if isinstance(item, dict)]
            clauses.append(" OR ".join(sub))
        elif isinstance(val, dict):
            if "$in" in val and isinstance(val["$in"], list):
                items = val["$in"]
                unique = list(dict.fromkeys(str(x) for x in items))
                if len(unique) == 1:
                    clauses.append(f"{key} = {_short_val(unique[0])}")
                else:
                    clauses.append(f"{key} in {_short_val(items)}")
            elif "$nin" in val:
                clauses.append(f"{key} not in {_short_val(val['$nin'])}")
            elif "$regex" in val:
                clauses.append(f"{key} matches {_short_val(val['$regex'])}")
            elif "$exists" in val:
                clauses.append(f"{key} {'exists' if val['$exists'] else 'missing'}")
            else:
                sub_parts = []
                for op, operand in val.items():
                    if op in op_map:
                        sub_parts.append(f"{key} {op_map[op]} {_short_val(operand)}")
                    else:
                        sub_parts.append(f"{key}.{op}={_short_val(operand)}")
                clauses.extend(sub_parts)
        else:
            clauses.append(f"{key} = {_short_val(val)}")
    return ", ".join(clauses)


def _format_step_query(query) -> str:
    """Format a sanitized query dict into a concise, human-readable one-liner."""
    if not isinstance(query, dict) or not query:
        return "no parameters"
    parts = []
    if "filter" in query:
        parts.append(f"Where: {_format_filter_human(query['filter'])}")
    if "query" in query and query["query"] is not None:
        parts.append(f"Search: {_short_val(query['query'])}")
    if "key" in query and query["key"] is not None:
        parts.append(f"Cache key: {_short_val(query['key'])}")
    if "pipeline" in query and isinstance(query["pipeline"], list):
        stages = [next(iter(s.keys()), "?") for s in query["pipeline"] if isinstance(s, dict)]
        parts.append(f"Pipeline: {' -> '.join(stages)}" if stages else f"Pipeline ({len(query['pipeline'])} stages)")
    if "projection" in query and isinstance(query["projection"], dict):
        fields = [k for k, v in query["projection"].items() if v]
        if len(fields) > 4:
            parts.append(f"Fields: {len(fields)} selected ({', '.join(fields[:3])}, ...)")
        elif fields:
            parts.append(f"Fields: {', '.join(fields)}")
    for key in ("sort", "limit", "hops", "top_k", "matched_count"):
        if key in query and query[key] is not None:
            parts.append(f"{key}={_short_val(query[key])}")
    if not parts:
        return json.dumps(query, default=str)
    text = " | ".join(parts)
    return text if len(text) <= 220 else text[:217] + "..."


def _human_intent_label(intent: str) -> str:
    if not intent or intent == "unknown":
        return "Unknown"
    pretty = intent.replace("_", " ").title()
    return f"{pretty} ({intent})"


def format_human_trace(summary: dict, question: str = "", user_id: str = None,
                       workspace_id: str = None) -> str:
    """Render a QueryTrace summary as a clean, scannable multi-line report."""
    intent_str = _human_intent_label(summary.get("intent") or "unknown")
    if summary.get("intent_reason"):
        intent_str += f" — {summary['intent_reason']}"

    trace_short = _short_val(summary.get("trace_id") or "-")
    req_id = summary.get("request_id") or "-"
    user_disp = _short_val(user_id) if user_id else "-"
    ws_disp = _short_val(workspace_id) if workspace_id else "-"
    total_docs = summary.get("total_documents_retrieved", 0)
    doc_word = "doc" if total_docs == 1 else "docs"

    lines = [
        "=" * 72,
        f"[Query Retrieval Trace] trace={trace_short} | req={req_id}",
        f"  Question   : \"{question}\"" if question else f"  Operation  : {summary.get('operation', 'ask')}",
        f"  User / WS  : user={user_disp} | workspace={ws_disp}",
        f"  Intent     : {intent_str}",
        f"  Status     : {str(summary.get('status', 'unknown')).upper()}"
        f" | {total_docs} {doc_word} retrieved"
        f" | Retrieval: {summary.get('retrieval_time_ms', 0)} ms"
        f" | Total: {summary.get('total_time_ms', 0)} ms",
    ]
    if summary.get("error"):
        lines.append(f"  Error      : {summary['error']}")

    collections = summary.get("collections_accessed") or []
    if collections:
        lines.append("  Data Sources:")
        for col in collections:
            q_word = "query" if col["queries"] == 1 else "queries"
            d_word = "doc" if col["documents_retrieved"] == 1 else "docs"
            lines.append(
                f"    - {col['collection']} ({col['queries']} {q_word}, "
                f"{col['documents_retrieved']} {d_word}, {col['duration_ms']} ms) — {col['why']}"
            )
    else:
        lines.append("  Data Sources: none (answered without DB/vector lookup)")

    steps = summary.get("steps") or []
    if steps:
        lines.append(f"  Steps ({len(steps)}):")
        for step in steps:
            d_word = "doc" if step["documents_retrieved"] == 1 else "docs"
            method_label = _METHOD_LABELS.get(step["method"], step["method"])
            lines.append(
                f"    {step['step']}. [{str(step['status']).upper()}] {step['collection']} "
                f"({method_label}) -> {step['documents_retrieved']} {d_word} in {step['duration_ms']} ms"
            )
            lines.append(f"       {_format_step_query(step.get('query'))}")

    lines.append("=" * 72)
    return "\n".join(lines)


def start_trace(operation: str, question: str, user_id: str = None, workspace_id: str = None):
    trace = QueryTrace(
        operation=operation,
        question=(question or "")[:240],
        user_id=user_id,
        workspace_id=workspace_id,
    )
    token = _ACTIVE_TRACE.set(trace)
    return trace, token


def set_intent(intent: str, reason: str = "") -> None:
    trace = _ACTIVE_TRACE.get()
    if trace is not None:
        trace.set_intent(intent, reason)


def record_event(collection: str, method: str, query=None, documents_retrieved: int = 0,
                 duration_ms: float = 0.0, why: str = None, status: str = "ok") -> None:
    trace = _ACTIVE_TRACE.get()
    if trace is not None:
        trace.record_event(
            collection=collection,
            method=method,
            query=query,
            documents_retrieved=documents_retrieved,
            duration_ms=duration_ms,
            why=why,
            status=status,
        )


def finish_trace(trace: QueryTrace, token, status: str = "success", error_message: str = None) -> dict:
    trace.status = status
    if error_message:
        trace.error_message = error_message
    summary = trace.to_dict()
    try:
        level = logging.ERROR if status == "error" else logging.WARNING if status == "denied" else logging.INFO
        logger.log(
            level,
            "event=retrieval_trace component=retrieval timestamp=%s request_id=%s trace_id=%s "
            "operation=%s status=%s intent=%s collection_count=%d documents=%d duration_ms=%.2f "
            "error_code=%s",
            datetime.now(timezone.utc).isoformat(),
            trace.request_id or "unknown",
            trace.trace_id,
            trace.operation,
            status,
            trace.intent,
            len(summary["collections_accessed"]),
            summary["total_documents_retrieved"],
            summary["total_time_ms"],
            error_message or "-",
        )
    finally:
        _ACTIVE_TRACE.reset(token)
    return summary


# ------------------------------------------------------------------ MongoDB proxy
class _TracedCursor:
    """Transparent cursor wrapper that counts retrieved docs and elapsed time."""

    def __init__(self, cursor, trace: QueryTrace, collection: str, query, projection=None):
        self._cursor = cursor
        self._trace = trace
        self._collection = collection
        self._query = {"filter": query, "projection": projection} if projection is not None else {"filter": query}
        self._started = time.perf_counter()
        self._count = 0
        self._recorded = False
        trace._open_cursors.append(self)

    def _chain(self, name: str, *args, **kwargs):
        result = getattr(self._cursor, name)(*args, **kwargs)
        self._cursor = result
        self._query[name] = args[0] if len(args) == 1 else list(args)
        return self

    def sort(self, *args, **kwargs):
        return self._chain("sort", *args, **kwargs)

    def limit(self, *args, **kwargs):
        return self._chain("limit", *args, **kwargs)

    def skip(self, *args, **kwargs):
        return self._chain("skip", *args, **kwargs)

    def batch_size(self, *args, **kwargs):
        return self._chain("batch_size", *args, **kwargs)

    def max_time_ms(self, *args, **kwargs):
        return self._chain("max_time_ms", *args, **kwargs)

    def __iter__(self):
        return self

    def __next__(self):
        try:
            doc = next(self._cursor)
            self._count += 1
            return doc
        except StopIteration:
            self._finalize()
            raise
        except Exception:
            self._finalize(status="error")
            raise

    def close(self):
        try:
            close_fn = getattr(self._cursor, "close", None)
            if callable(close_fn):
                close_fn()
        finally:
            self._finalize()

    def _finalize(self, status: str = None):
        if self._recorded:
            return
        self._recorded = True
        elapsed = (time.perf_counter() - self._started) * 1000
        if status is None:
            status = "ok" if self._count > 0 else "empty"
        self._trace.record_event(
            collection=self._collection,
            method="mongodb.find",
            query=self._query,
            documents_retrieved=self._count,
            duration_ms=elapsed,
            status=status,
        )

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _TracedCollection:
    """Transparent MongoDB collection proxy that logs read operations to the active QueryTrace."""

    def __init__(self, collection, name: str, trace: QueryTrace):
        self._collection = collection
        self._name = name
        self._trace = trace

    def find(self, filter=None, projection=None, *args, **kwargs):
        cursor = self._collection.find(filter, projection, *args, **kwargs)
        return _TracedCursor(cursor, self._trace, self._name, filter or {}, projection=projection)

    def find_one(self, filter=None, projection=None, *args, **kwargs):
        started = time.perf_counter()
        try:
            doc = self._collection.find_one(filter, projection, *args, **kwargs)
            elapsed = (time.perf_counter() - started) * 1000
            q = {"filter": filter or {}}
            if projection is not None:
                q["projection"] = projection
            self._trace.record_event(
                collection=self._name,
                method="mongodb.find_one",
                query=q,
                documents_retrieved=1 if doc is not None else 0,
                duration_ms=elapsed,
                status="ok" if doc is not None else "empty",
            )
            return doc
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.find_one",
                query={"filter": filter or {}},
                documents_retrieved=0,
                duration_ms=elapsed,
                status="error",
            )
            raise

    def count_documents(self, filter=None, *args, **kwargs):
        started = time.perf_counter()
        try:
            total = self._collection.count_documents(filter or {}, *args, **kwargs)
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.count_documents",
                query={"filter": filter or {}, "matched_count": total},
                documents_retrieved=total,
                duration_ms=elapsed,
                status="ok" if total > 0 else "empty",
            )
            return total
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.count_documents",
                query={"filter": filter or {}},
                documents_retrieved=0,
                duration_ms=elapsed,
                status="error",
            )
            raise

    def aggregate(self, pipeline, *args, **kwargs):
        started = time.perf_counter()
        try:
            docs = list(self._collection.aggregate(pipeline, *args, **kwargs))
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.aggregate",
                query={"pipeline": pipeline},
                documents_retrieved=len(docs),
                duration_ms=elapsed,
                status="ok" if docs else "empty",
            )
            return iter(docs)
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.aggregate",
                query={"pipeline": pipeline},
                documents_retrieved=0,
                duration_ms=elapsed,
                status="error",
            )
            raise

    def distinct(self, key, filter=None, *args, **kwargs):
        started = time.perf_counter()
        try:
            values = self._collection.distinct(key, filter or {}, *args, **kwargs)
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.distinct",
                query={"key": key, "filter": filter or {}},
                documents_retrieved=len(values),
                duration_ms=elapsed,
                status="ok" if values else "empty",
            )
            return values
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000
            self._trace.record_event(
                collection=self._name,
                method="mongodb.distinct",
                query={"key": key, "filter": filter or {}},
                documents_retrieved=0,
                duration_ms=elapsed,
                status="error",
            )
            raise

    def __getattr__(self, name):
        return getattr(self._collection, name)


class _TracedDatabase:
    """Transparent MongoDB database proxy returning traced collections when a QueryTrace is active."""

    def __init__(self, db, trace: QueryTrace):
        self._db = db
        self._trace = trace

    def __getitem__(self, name: str):
        return _TracedCollection(self._db[name], name, self._trace)

    def get_collection(self, name: str, *args, **kwargs):
        return _TracedCollection(self._db.get_collection(name, *args, **kwargs), name, self._trace)

    def __getattr__(self, name):
        return getattr(self._db, name)


def wrap_db(db):
    """Wrap a MongoDB database handle if a QueryTrace is active; otherwise return unchanged."""
    trace = _ACTIVE_TRACE.get()
    if trace is None or isinstance(db, _TracedDatabase):
        return db
    return _TracedDatabase(db, trace)
