"""Validated, read-only execution for LLM-generated MongoDB plans."""
import json
import logging
import math
import re
import threading
import time
from datetime import date, datetime

from bson import ObjectId
from bson.decimal128 import Decimal128
from django.conf import settings
from pymongo.errors import PyMongoError

from . import document_converter, llm_service, mongo_service, retrieval_logger
from .exceptions import ChatbotError, ConfigError, LLMError, MongoServiceError

logger = logging.getLogger(__name__)

_FILTER_OPS = {"$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin", "$exists"}
_GROUP_OPS = {"$sum", "$avg", "$min", "$max"}
_PIPELINE_STAGES = {"$match", "$lookup", "$project", "$group", "$sort", "$unwind", "$skip", "$limit", "$count"}
_MAX_FILTER_NODES = 30
_MAX_PIPELINE_STAGES = 8
_MAX_IN_VALUES = 50
_MAX_LOOKUPS = 3
_MAX_OUTPUT_FIELDS = 20
_SAFE_ALIAS = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ][0-9:.+-]+Z?)?$")
_SCHEMA_CATALOG = None
_SCHEMA_BUILT_AT = 0.0
_SCHEMA_LOCK = threading.Lock()


class AmbiguousReference(Exception):
    def __init__(self, value, names):
        self.value = value
        self.names = names


def reset_for_tests():
    global _SCHEMA_CATALOG, _SCHEMA_BUILT_AT
    with _SCHEMA_LOCK:
        _SCHEMA_CATALOG = None
        _SCHEMA_BUILT_AT = 0.0


def _excluded_field(name):
    lowered = str(name).lower()
    excluded = {str(item).strip().lower() for item in getattr(settings, "EXCLUDE_FIELDS", [])}
    return document_converter.is_sensitive(name) or lowered in excluded


def _collection_fields(info):
    fields = set(info.get("valid") or info.get("fields") or ())
    fields.update(info.get("fields") or ())
    return {
        field for field in fields
        if isinstance(field, str) and field and not field.startswith("$")
        and not _excluded_field(field)
        and not any(_excluded_field(part) for part in field.split("."))
    }


def schema_text(catalog):
    """Render only validated, non-sensitive schema paths for the LLM planner."""
    excluded = {str(name).strip().lower() for name in getattr(settings, "EXCLUDE_COLLECTIONS", [])}
    lines = []
    for collection in sorted(catalog):
        if mongo_service.is_blocked_collection(collection) or collection.lower() in excluded:
            continue
        info = catalog[collection]
        fields = _collection_fields(info)
        if not fields:
            continue
        lines.append(f"- {collection}:")
        for field in sorted(fields)[:40]:
            meta = (info.get("fields") or {}).get(field, {})
            target = meta.get("ref")
            types = sorted(meta.get("types") or [])
            type_text = ", ".join(types) if types else "unknown"
            suffix = f"; reference to {target}" if target else ""
            lines.append(f"  - {field} ({type_text}{suffix})")
    return "\n".join(lines)


def _valid_field(field, valid_fields, lookups):
    if not isinstance(field, str) or not field or field.startswith("$"):
        return False
    parts = field.split(".")
    if field in lookups:
        return True
    if parts[0] in lookups:
        nested = ".".join(parts[1:])
        return bool(nested) and nested in lookups[parts[0]]
    return field in valid_fields


def _validate_filter(value, valid_fields, lookups, field_meta=None, depth=0, count=None):
    count = count or [0]
    field_meta = field_meta or {}
    if depth > 5 or not isinstance(value, dict) or not value:
        return False
    for key, condition in value.items():
        count[0] += 1
        if count[0] > _MAX_FILTER_NODES:
            return False
        if key in ("$and", "$or"):
            if not isinstance(condition, list) or not 1 <= len(condition) <= 8:
                return False
            if not all(_validate_filter(item, valid_fields, lookups, field_meta, depth + 1, count) for item in condition):
                return False
            continue
        if not isinstance(key, str) or key.startswith("$") or not _valid_field(key, valid_fields, lookups):
            return False
        if isinstance(condition, dict):
            if not condition or any(op not in _FILTER_OPS for op in condition):
                return False
            if field_meta.get(key, {}).get("ref") and (
                len(condition) != 1 or next(iter(condition)) not in {"$eq", "$ne", "$in", "$nin"}
            ):
                return False
            for op, operand in condition.items():
                if op in ("$in", "$nin"):
                    if not isinstance(operand, list) or not 1 <= len(operand) <= _MAX_IN_VALUES:
                        return False
                    if not all(_valid_scalar(item) for item in operand):
                        return False
                elif op == "$exists":
                    if not isinstance(operand, bool):
                        return False
                elif not _valid_scalar(operand):
                    return False
        elif not _valid_scalar(condition):
            return False
    return True


def _valid_scalar(value):
    return value is None or isinstance(value, (str, bool, int, float)) and (
        not isinstance(value, str) or len(value) <= 300
    ) and (not isinstance(value, float) or math.isfinite(value))


def _validate_expression(value, valid_fields, lookups):
    if isinstance(value, str) and value.startswith("$"):
        return _valid_field(value[1:], valid_fields, lookups)
    if _valid_scalar(value):
        return True
    return False


def validate_plan(plan, catalog, max_rows=None):
    """Validate and bound a planner response before any MongoDB operation."""
    if not isinstance(plan, dict):
        return None
    operation = plan.get("operation")
    if operation == "unsupported":
        return {"operation": "unsupported"}
    collection = plan.get("collection")
    excluded = {str(name).strip().lower() for name in getattr(settings, "EXCLUDE_COLLECTIONS", [])}
    if (not isinstance(collection, str) or collection not in catalog
            or mongo_service.is_blocked_collection(collection) or collection.lower() in excluded):
        return None
    valid_fields = _collection_fields(catalog[collection])
    if not valid_fields:
        return None
    maximum = max_rows or settings.LLM_MONGO_QUERY_MAX_ROWS

    if operation == "find":
        if set(plan) - {"collection", "operation", "filter", "projection", "sort", "limit"}:
            return None
        query = plan.get("filter", {})
        if query is None:
            query = {}
        if not isinstance(query, dict):
            return None
        if query and not _validate_filter(query, valid_fields, {}, catalog[collection].get("fields")):
            return None
        projection = plan.get("projection")
        if projection is not None:
            if not isinstance(projection, dict) or not projection:
                return None
            if any(field != "_id" and field not in valid_fields for field in projection):
                return None
            if any(value not in (0, 1) or isinstance(value, bool) for value in projection.values()):
                return None
            if any(value == 0 for field, value in projection.items() if field != "_id"):
                return None
            if sum(value == 1 for value in projection.values()) > _MAX_OUTPUT_FIELDS:
                return None
            if not any(field != "_id" and value == 1 for field, value in projection.items()):
                return None
        sort = plan.get("sort")
        if sort is not None and (
            not isinstance(sort, dict) or not sort or len(sort) > 3
            or any(field not in valid_fields or direction not in (-1, 1)
                   or isinstance(direction, bool) for field, direction in sort.items())
        ):
            return None
        limit = plan.get("limit", maximum)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= maximum:
            return None
        return {
            "collection": collection, "operation": operation, "filter": query,
            "projection": projection, "sort": sort, "limit": limit,
        }

    if operation == "count":
        if set(plan) - {"collection", "operation", "filter"}:
            return None
        query = plan.get("filter", {})
        if query is None:
            query = {}
        if not isinstance(query, dict):
            return None
        if query and not _validate_filter(query, valid_fields, {}, catalog[collection].get("fields")):
            return None
        return {"collection": collection, "operation": operation, "filter": query}

    if operation != "aggregate" or set(plan) - {"collection", "operation", "pipeline"}:
        return None
    pipeline = plan.get("pipeline")
    if not isinstance(pipeline, list) or not 1 <= len(pipeline) <= _MAX_PIPELINE_STAGES:
        return None

    validated = []
    lookups = {}
    lookup_count = 0
    has_bounded_output = False
    stage_fields = set(valid_fields)
    schema_reduced = False
    for stage in pipeline:
        if not isinstance(stage, dict) or len(stage) != 1:
            return None
        name, body = next(iter(stage.items()))
        if name not in _PIPELINE_STAGES:
            return None
        if name == "$match":
            if not _validate_filter(body, stage_fields, lookups, catalog[collection].get("fields")):
                return None
        elif name == "$lookup":
            lookup_count += 1
            if lookup_count > _MAX_LOOKUPS or schema_reduced or not isinstance(body, dict):
                return None
            if set(body) != {"from", "localField", "foreignField", "as"}:
                return None
            foreign = body["from"]
            local = body["localField"]
            alias = body["as"]
            if not isinstance(foreign, str) or not isinstance(local, str):
                return None
            foreign_info = catalog.get(foreign, {})
            ref = (catalog[collection].get("fields") or {}).get(local, {}).get("ref")
            foreign_fields = _collection_fields(foreign_info)
            if (not isinstance(foreign, str) or foreign not in catalog
                    or mongo_service.is_blocked_collection(foreign)
                    or foreign.lower() in excluded
                    or body["foreignField"] != "_id"
                    or ref != foreign
                    or local not in stage_fields
                    or not _SAFE_ALIAS.fullmatch(str(alias))
                    or _excluded_field(alias)
                    or not foreign_fields):
                return None
            lookups[alias] = foreign_fields
        elif name == "$project":
            if not isinstance(body, dict) or not body or len(body) > _MAX_OUTPUT_FIELDS:
                return None
            for field, expression in body.items():
                if field == "_id" and expression == 0:
                    continue
                if not isinstance(field, str) or not _SAFE_ALIAS.fullmatch(field) or _excluded_field(field):
                    return None
                if expression in (0, 1) and not isinstance(expression, bool):
                    if expression == 0:
                        return None
                    if field not in stage_fields and not _valid_field(field, stage_fields, lookups):
                        return None
                elif not _validate_expression(expression, stage_fields, lookups):
                    return None
            stage_fields = {
                field for field, expression in body.items()
                if field != "_id" and expression != 0
            }
            if body.get("_id", 1) != 0:
                stage_fields.add("_id")
            schema_reduced = True
            has_bounded_output = True
        elif name == "$group":
            if not isinstance(body, dict) or "_id" not in body or len(body) > _MAX_OUTPUT_FIELDS:
                return None
            group_key = body["_id"]
            if group_key is not None and not _validate_expression(group_key, stage_fields, lookups):
                return None
            for output, expression in body.items():
                if output == "_id":
                    continue
                if (not _SAFE_ALIAS.fullmatch(str(output)) or _excluded_field(output)
                        or not isinstance(expression, dict) or len(expression) != 1):
                    return None
                operator, argument = next(iter(expression.items()))
                if operator not in _GROUP_OPS or not _validate_expression(argument, stage_fields, lookups):
                    return None
            stage_fields = set(body)
            schema_reduced = True
            has_bounded_output = True
        elif name == "$sort":
            if (not isinstance(body, dict) or not body or len(body) > 3
                    or any(not _valid_field(field, stage_fields, lookups)
                           or direction not in (-1, 1) or isinstance(direction, bool)
                           for field, direction in body.items())):
                return None
        elif name == "$unwind":
            if isinstance(body, dict) and set(body) != {"path"}:
                return None
            path = body.get("path") if isinstance(body, dict) else body
            if not isinstance(path, str) or not path.startswith("$") or not _valid_field(path[1:], stage_fields, lookups):
                return None
        elif name in ("$skip", "$limit"):
            upper = min(maximum, 1000) if name == "$skip" else maximum
            if not isinstance(body, int) or isinstance(body, bool) or not (0 <= body <= upper if name == "$skip" else 1 <= body <= upper):
                return None
        elif name == "$count":
            if not isinstance(body, str) or not _SAFE_ALIAS.fullmatch(body) or _excluded_field(body):
                return None
            has_bounded_output = True
        validated.append(stage)

    if not has_bounded_output:
        return None
    return {"collection": collection, "operation": operation, "pipeline": validated}


def _schema_value(value, meta):
    types = set(meta.get("types") or [])
    if "date" not in types or not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        return value
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), datetime.min.time())
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value


def _find_reference_ids(db, collection, value, workspace_id, catalog, structured_query):
    fields = (document_converter.NAME_FIELDS + document_converter.EXTRA_NAME_FIELDS)
    target_fields = _collection_fields(catalog.get(collection, {}))
    fields = [field for field in fields if field in target_fields]
    if not fields:
        return []
    terms = [term for term in re.findall(r"[\w'-]+", str(value)) if term]
    if not terms:
        return []
    filters = [{"$or": [{field: re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)} for field in fields]}
               for term in terms[:4]]
    query = structured_query._and_merge(
        structured_query._workspace_filter(collection, workspace_id, db),
        {"$and": filters},
    )
    docs = list(db[collection].find(query, {"_id": 1, **{field: 1 for field in fields}}).limit(21))
    ids, names = [], []
    for doc in docs:
        ids.append(doc["_id"])
        names.append(document_converter.pick_display_name(doc) or str(doc["_id"]))
    if collection == "users" and len(ids) > 1:
        raise AmbiguousReference(value, sorted(set(names), key=str.casefold))
    return ids


def _rewrite_filter(query, collection, catalog, db, workspace_id, structured_query):
    if not isinstance(query, dict):
        return query
    rewritten = {}
    for field, condition in query.items():
        if field in ("$and", "$or"):
            rewritten[field] = [
                _rewrite_filter(item, collection, catalog, db, workspace_id, structured_query)
                for item in condition
            ]
            continue
        meta = (catalog[collection].get("fields") or {}).get(field, {})
        target = meta.get("ref")
        if isinstance(condition, dict):
            operators = {}
            for operator, value in condition.items():
                if target and operator in ("$eq", "$ne", "$in", "$nin"):
                    values = value if operator in ("$in", "$nin") else [value]
                    resolved = []
                    for item in values:
                        if isinstance(item, str) and ObjectId.is_valid(item):
                            resolved.extend(structured_query._id_variants([item]))
                        elif isinstance(item, str) and item.lstrip("-").isdigit():
                            resolved.extend(structured_query._id_variants([item]))
                        elif isinstance(item, str):
                            resolved.extend(_find_reference_ids(db, target, item, workspace_id, catalog, structured_query))
                        else:
                            resolved.append(item)
                    operators[operator] = resolved if operator in ("$in", "$nin") else (
                        {"$in": resolved} if operator == "$eq" else {"$nin": resolved}
                    )
                else:
                    operators[operator] = _schema_value(value, meta)
            if "$eq" in operators and isinstance(operators["$eq"], dict):
                rewritten[field] = operators["$eq"]
                continue
            if "$ne" in operators and isinstance(operators["$ne"], dict):
                rewritten[field] = operators["$ne"]
                continue
            rewritten[field] = operators
        elif target and isinstance(condition, str):
            if ObjectId.is_valid(condition) or condition.lstrip("-").isdigit():
                ids = structured_query._id_variants([condition])
            else:
                ids = _find_reference_ids(db, target, condition, workspace_id, catalog, structured_query)
            rewritten[field] = {"$in": ids}
        else:
            rewritten[field] = _schema_value(condition, meta)
    return rewritten


def _json_safe(value, depth=0):
    if depth >= 5:
        return "[nested value omitted]"
    if isinstance(value, ObjectId):
        return "[record reference hidden]"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal128):
        return float(value.to_decimal())
    if isinstance(value, dict):
        cleaned = {
            str(key): _json_safe(item, depth + 1)
            for key, item in list(value.items())[:40] if not _excluded_field(key)
        }
        if len(value) > 40:
            cleaned["__omitted_fields__"] = True
        return cleaned
    if isinstance(value, (list, tuple)):
        cleaned = [_json_safe(item, depth + 1) for item in value[:100]]
        if len(value) > 100:
            cleaned.append("[additional items omitted]")
        return cleaned
    if isinstance(value, float) and not math.isfinite(value):
        return "[non-finite number]"
    if isinstance(value, str):
        if re.fullmatch(r"[0-9a-fA-F]{24}", value):
            return "[record reference hidden]"
        return value[:1000] + (" [text truncated]" if len(value) > 1000 else "")
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    text = str(value)
    return text[:1000] + (" [text truncated]" if len(text) > 1000 else "")


def _contains_truncation(value):
    if isinstance(value, dict):
        return "__omitted_fields__" in value or any(_contains_truncation(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_truncation(item) for item in value)
    if isinstance(value, str):
        return (
            value == "[nested value omitted]"
            or value.endswith(" [text truncated]")
            or value.startswith("[additional items omitted]")
        )
    return False


def _render_rows(rows):
    max_chars = max(1000, min(30000, settings.MAX_CONTEXT_CHARS))
    included = []
    for row in rows:
        candidate = json.dumps(included + [row], ensure_ascii=True, separators=(",", ":"))
        if len(candidate) > max_chars:
            break
        included.append(row)
    truncated = len(included) < len(rows)
    rendered = json.dumps(included, ensure_ascii=True, separators=(",", ":"))
    if truncated:
        rendered = rendered[:-1] + ("," if included else "") + '"[additional result rows omitted by output limit]"' + "]"
    return rendered, len(included), truncated


def _read_collection_names(db):
    try:
        return set(db.list_collection_names())
    except (AttributeError, NotImplementedError):
        return None


def _scope_pipeline(pipeline, catalog, workspace_id, db, structured_query):
    output = []
    for stage in pipeline:
        name, body = next(iter(stage.items()))
        if name != "$lookup":
            output.append(stage)
            continue
        foreign = body["from"]
        scope = structured_query._workspace_filter(foreign, workspace_id, db)
        if not scope:
            return None
        foreign_projection = {"_id": 0}
        foreign_projection.update({field: 1 for field in sorted(_collection_fields(catalog[foreign]))[:_MAX_OUTPUT_FIELDS]})
        rewritten = {
            "from": foreign,
            "localField": body["localField"],
            "foreignField": body["foreignField"],
            "pipeline": [
                {"$match": scope},
                {"$limit": settings.LLM_MONGO_QUERY_MAX_ROWS},
                {"$project": foreign_projection},
            ],
            "as": body["as"],
        }
        output.append({"$lookup": rewritten})
    return output


def execute_plan(plan, catalog, workspace_id, is_admin=False, db=None):
    """Execute only validated plans against the dedicated read-only Mongo client."""
    from . import structured_query

    if not settings.LLM_MONGO_QUERY_ENABLED:
        return None
    if not is_admin or not workspace_id:
        raise ConfigError("LLM-generated Mongo queries require an admin and active workspace.")
    validated = validate_plan(plan, catalog)
    if validated != plan:
        return None
    db = mongo_service.get_read_only_db() if db is None else db
    collection_name = plan["collection"]
    names = _read_collection_names(db)
    if (mongo_service.is_blocked_collection(collection_name)
            or collection_name.lower() in {str(n).lower() for n in settings.EXCLUDE_COLLECTIONS}
            or names is not None and collection_name not in names):
        return None
    workspace_scope = structured_query._workspace_filter(collection_name, workspace_id, db)
    if not workspace_scope:
        return None

    started = time.perf_counter()
    collection = db[collection_name]
    if plan["operation"] in ("find", "count"):
        query = _rewrite_filter(plan.get("filter", {}), collection_name, catalog, db, workspace_id, structured_query)
        query = structured_query._and_merge(workspace_scope, query)
        if plan["operation"] == "count":
            total = collection.count_documents(query, maxTimeMS=settings.LLM_MONGO_QUERY_TIMEOUT_MS)
            return structured_query.ExactResult(
                collection=collection_name, total=total, records=[],
                conditions="LLM-planned, validated query; active workspace enforced",
                complete=True, source="llm-planner", operation="count",
                direct_answer=f"There are {total} matching records in the active workspace.",
                timings={"db": round((time.perf_counter() - started) * 1000)},
            )

        projection = plan.get("projection")
        if projection is None:
            projection = {"_id": 0}
            projection.update({field: 1 for field in sorted(_collection_fields(catalog[collection_name]))[:_MAX_OUTPUT_FIELDS]})
        else:
            projection = dict(projection)
            projection["_id"] = 0
        total = collection.count_documents(query, maxTimeMS=settings.LLM_MONGO_QUERY_TIMEOUT_MS)
        cursor = collection.find(query, projection)
        if plan.get("sort"):
            cursor = cursor.sort(list(plan["sort"].items()))
        cursor = cursor.limit(plan["limit"])
        if callable(getattr(cursor, "max_time_ms", None)):
            cursor = cursor.max_time_ms(settings.LLM_MONGO_QUERY_TIMEOUT_MS)
        rows = [_json_safe(doc) for doc in cursor]
        rendered, displayed, truncated = _render_rows(rows)
        truncated = truncated or any(_contains_truncation(row) for row in rows)
        complete = total <= len(rows) and not truncated
        conditions = json.dumps(
            _json_safe(plan.get("filter", {})), ensure_ascii=True, separators=(",", ":"),
        )
        listing = (
            f"All {displayed} returned records are listed."
            if complete else f"Only {displayed} records are shown; the list is incomplete."
        )
        context = (
            f"EXACT QUERY RESULT from the '{collection_name}' collection (read live from the database, not a similarity search).\n"
            f"Conditions applied: {conditions}; active workspace enforced.\n"
            f"Exact number of matching records: {total}. {listing}\n"
            f"Records (JSON): {rendered}"
        )
        return structured_query.ExactResult(
            collection=collection_name, total=total, records=[],
            conditions="LLM-planned, validated query; active workspace enforced",
            complete=complete, source="llm-planner", operation="find",
            context=context, timings={"db": round((time.perf_counter() - started) * 1000)},
        )

    pipeline = _scope_pipeline(plan["pipeline"], catalog, workspace_id, db, structured_query)
    if pipeline is None:
        return None
    pipeline = _rewrite_aggregate_references(pipeline, collection_name, catalog, db, workspace_id, structured_query)
    pipeline = [{"$match": workspace_scope}] + pipeline
    pipeline.append({"$limit": settings.LLM_MONGO_QUERY_MAX_ROWS})
    rows = list(collection.aggregate(
        pipeline, maxTimeMS=settings.LLM_MONGO_QUERY_TIMEOUT_MS, allowDiskUse=False,
    ))
    rows = [_json_safe(doc) for doc in rows]
    rendered, displayed, truncated = _render_rows(rows)
    truncated = truncated or any(_contains_truncation(row) for row in rows)
    context = (
        f"EXACT QUERY RESULT (aggregation output) from the '{collection_name}' collection.\n"
        f"These are output rows, not a count of matching source documents. Results may be limited by "
        f"the requested pipeline or the {settings.LLM_MONGO_QUERY_MAX_ROWS}-row server cap. "
        f"Retrieved {len(rows)} rows; displayed {displayed}; output truncated: {truncated}.\n"
        f"Aggregate result (JSON): {rendered}"
    )
    return structured_query.ExactResult(
        collection=collection_name, total=len(rows), records=[],
        conditions="LLM-planned aggregation; active workspace enforced",
        complete=not truncated and len(rows) < settings.LLM_MONGO_QUERY_MAX_ROWS,
        source="llm-planner", operation="aggregate",
        context=context, timings={"db": round((time.perf_counter() - started) * 1000)},
    )


def _rewrite_aggregate_references(pipeline, collection, catalog, db, workspace_id, structured_query):
    rewritten = []
    for stage in pipeline:
        name, body = next(iter(stage.items()))
        if name == "$match":
            body = _rewrite_filter(body, collection, catalog, db, workspace_id, structured_query)
        rewritten.append({name: body})
    return rewritten


def clarify_reference(collection, value, names):
    from . import structured_query

    message = (
        f"I found multiple employees matching '{value}': {', '.join(names[:10])}. "
        "Please specify which employee you mean."
    )
    return structured_query.ExactResult(
        collection=collection, total=len(names), records=[],
        conditions="ambiguous employee identity", complete=True,
        source="llm-planner", operation="clarify", direct_answer=message,
    )


def run(question, history=None, verified_user=None, workspace_id=None, is_admin=False):
    """Plan, validate, and execute one read-only query; return None for unsupported intent."""
    global _SCHEMA_CATALOG, _SCHEMA_BUILT_AT
    if not settings.LLM_MONGO_QUERY_ENABLED:
        return None
    if not is_admin or not verified_user or not workspace_id:
        raise ConfigError("LLM-generated Mongo queries require a verified admin and active workspace.")
    read_uri = (getattr(settings, "MONGO_READ_ONLY_URI", "") or "").strip()
    if not read_uri:
        raise ConfigError("MONGO_READ_ONLY_URI is required when LLM_MONGO_QUERY_ENABLED is true.")
    if read_uri == (getattr(settings, "MONGO_URI", "") or "").strip():
        raise ConfigError("MONGO_READ_ONLY_URI must use a separate read-only MongoDB credential.")
    from . import structured_query

    read_db = mongo_service.get_read_only_db()
    with _SCHEMA_LOCK:
        if (_SCHEMA_CATALOG is None
                or time.monotonic() - _SCHEMA_BUILT_AT >= settings.CATALOG_TTL_SECONDS):
            _SCHEMA_CATALOG = structured_query.build_catalog(db=read_db)
            _SCHEMA_BUILT_AT = time.monotonic()
        catalog = _SCHEMA_CATALOG
    schema = schema_text(catalog)
    if not schema:
        return None
    identity_doc = read_db["users"].find_one(
        {"_id": {"$in": structured_query._id_variants([verified_user])}},
        {"name": 1, "fullName": 1, "full_name": 1, "displayName": 1,
         "display_name": 1, "firstName": 1, "first_name": 1,
         "lastName": 1, "last_name": 1, "username": 1},
    )
    verified_user_name = document_converter.pick_display_name(identity_doc) if identity_doc else None
    retrieval_logger.set_intent("llm_mongo_planner", "Interpreting intent against live schema for admin query")
    plan_started = time.perf_counter()
    plan = None
    try:
        plan = llm_service.plan_mongo_read(
            question, schema, history=history, verified_user_name=verified_user_name,
        )
        clean = validate_plan(plan, catalog)
    except LLMError as exc:
        retrieval_logger.log_diagnostic(logger, logging.WARNING, "planner_degraded", "llm",
                                        exc.code, exc)
        return None
    except ChatbotError as exc:
        retrieval_logger.log_diagnostic(logger, logging.ERROR, "planner_failed", "llm",
                                        exc.code, exc)
        raise
    except Exception as exc:
        retrieval_logger.log_diagnostic(logger, logging.ERROR, "planner_failed", "llm",
                                        "unexpected_error", exc)
        raise
    retrieval_logger.set_intent(
        "llm_mongo_planner",
        f"Validated plan for '{clean.get('collection')}' ({clean.get('operation')})"
        if clean else "Planner response rejected by backend validation",
    )
    plan_ms = round((time.perf_counter() - plan_started) * 1000)
    logger.info(
        "LLM Mongo plan interpreted and validated: collection=%s operation=%s accepted=%s plan_ms=%d",
        clean.get("collection") if clean else None,
        clean.get("operation") if clean else (plan.get("operation") if isinstance(plan, dict) else None),
        bool(clean),
        plan_ms,
    )
    if not clean or clean["operation"] == "unsupported":
        return None
    try:
        result = execute_plan(clean, catalog, workspace_id, is_admin=is_admin, db=read_db)
    except AmbiguousReference as exc:
        result = clarify_reference(clean["collection"], exc.value, exc.names)
    except (PyMongoError, MongoServiceError) as exc:
        retrieval_logger.log_diagnostic(logger, logging.ERROR, "query_failed", "mongodb",
                                        "database_unavailable", exc)
        raise
    if result is not None:
        result.timings["plan"] = plan_ms
        logger.info(
            "LLM Mongo read complete: collection=%s operation=%s result_rows=%d db_ms=%d",
            result.collection, result.operation, result.total, result.timings.get("db", 0),
        )
    return result
