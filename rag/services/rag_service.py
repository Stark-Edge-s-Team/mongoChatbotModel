"""
The full RAG pipeline for one question:

  question -> hybrid search (vector + keyword) -> multi-hop expansion -> context -> LLM -> answer

Only a few relevant records are sent to the LLM, never the whole database.
Answers are cached (keyed by question + index version), so repeated questions are free.
"""
import copy
import logging
import re
import time
from html import unescape
from urllib.parse import urlparse
from pymongo.errors import PyMongoError

from django.conf import settings
from django.db import DatabaseError, connection

import contextvars

from . import (action_guard, cache_service, embedding_service, embedding_store, llm_service, retrieval,
               chat_memory, mem0_memory, mongo_service, retrieval_logger, structured_query, vector_index,
               query_correction, authorization_service, policy_service, nlu as nlu_service)

_current_nlu = contextvars.ContextVar("current_nlu", default=None)


def _nlu_understand(question: str, history=None):
    """Deterministic NLU parse, or None when disabled/unavailable (legacy path)."""
    if not getattr(settings, "NLU_ENABLED", True):
        return None
    extra_vocab = None
    try:
        extra_vocab = query_correction._load_vocabulary()[0]
    except Exception:
        extra_vocab = None
    try:
        return nlu_service.understand(
            question, history=history,
            aliases=getattr(settings, "COLLECTION_ALIASES", None),
            extra_vocab=extra_vocab)
    except Exception:
        logger.warning("event=nlu_failed component=nlu", exc_info=True)
        return None


def streaming_enabled() -> bool:
    """CHATBOT_STREAMING_ENABLED, read per request so the mode can be toggled live via settings."""
    return bool(getattr(settings, "CHATBOT_STREAMING_ENABLED", False))


from .exceptions import (
    AuthorizationError,
    ChatbotError,
    ConfigError,
    InvalidRequestError,
    LLMError,
    MongoServiceError,
)
from .llm_service import NOT_FOUND_ANSWER
from .structured_query import _sanitize_ids, _HEX24_STANDALONE
from .document_converter import strip_html as _strip_html, redact_sensitive_text, HEX24, _CREDENTIAL_LINE
from .document_converter import pick_display_name

logger = logging.getLogger(__name__)

MIN_QUESTION_CHARS, MAX_QUESTION_CHARS = 2, 500
_answer_cache = cache_service.TTLCache(settings.CACHE_MAX_ENTRIES, settings.CACHE_TTL_SECONDS)


def _needs_person(question: str) -> bool:
    """Return True if the question looks for a person but none is mentioned."""
    # Heuristic: contains words like "who", "whose", "person", "employee"
    # but lacks a proper name (no capitalized token longer than 2 chars).
    if re.search(r"\b(who|whose|person|employee|member)\b", question, re.IGNORECASE):
        return not re.search(r"\b[A-Z][a-z]{2,}\b", question)
    return False


def _needs_date_or_period(question: str) -> bool:
    """Return True if the question talks about a time frame but no date/period is present."""
    if re.search(r"\b(last|past|next|upcoming|this month|this week|year|quarter)\b", question, re.IGNORECASE):
        # Look for any concrete date pattern (YYYY-MM-DD, month name, etc.)
        return not structured_query._EXTRACT_DATE_PATTERN.search(question)
    return False


def _clarify_response(question: str) -> dict:
    """Build a minimal "clarify" payload."""
    missing = []
    if _needs_person(question):
        missing.append("person")
    if _needs_date_or_period(question):
        missing.append("date/period")
    # Workspace is already forced by the API; no need to ask here.
    return {
        "question": question,
        "answer": f"⚠️ I need a clearer question – could you specify the {' and '.join(missing)}?",
        "sources": [],
        "cached": False,
        "clarify": True,  # custom flag for the frontend
    }


# Questions that expect SEVERAL answers. They automatically retrieve more records (LIST_TOP_K).
LIST_PATTERN = re.compile(
    r"\b(?:all|every|each|list|enumerate|how many|show me|what are|who are|"
    r"last|latest|recent|when did|which\s+(?!is\b|are\b)\w{3,}s?|"
    r"what did|what has|what have|completed|complete|done|finished|total|"
    r"progress|performance|working|overview|assigned|department wise|group|grouped|grouping|sort|sorted|filter|breakdown)\b",
    re.IGNORECASE,
)



def is_list_question(question: str) -> bool:
    return bool(LIST_PATTERN.search(question))


def _multi_topic_leave_question(question: str) -> bool:
    """Keep policy and taken-leave details together in semantic retrieval when both are asked."""
    text = question.lower()
    asks_leave = re.search(r"\b(?:leave|leaves|vacation|time off)\b", text)
    asks_policy = re.search(r"\b(?:credit|credited|crediting|accrual|accrued|allowance|balance)\b", text)
    asks_usage = re.search(r"\b(?:take|takes|taken|request|requests|history|date|dates|expiry|expire|expires)\b", text)
    return bool(asks_leave and asks_policy and asks_usage)


GREETING_WORDS = {
    "hello", "hi", "hey", "hiya", "greetings", "namaste", "hola",
    "good morning", "good afternoon", "good evening", "good day",
    "hey there", "hello there", "hi there"
}

HOW_ARE_YOU_WORDS = {
    "how are you", "how are you doing", "how is it going", "hows it going",
    "how do you do", "what is up", "whats up", "wassup"
}

THANKS_WORDS = {
    "thanks", "thank you", "thank you so much", "thanks a lot", "thx",
    "many thanks", "appreciate it"
}

GOODBYE_WORDS = {
    "bye", "goodbye", "see you", "see ya", "take care", "cya", "good night", "have a good day"
}

CAPABILITIES_WORDS = {
    "who are you", "what are you", "what can you do", "help", "help me",
    "what do you do", "what is this", "what is this app"
}


SELF_IDENTITY_PATTERNS = re.compile(
    r"\b(?:who\s+(?:am\s+i|i\s+am)|what\s+is\s+my\s+name|what\s+am\s+i\s+called|"
    r"my\s+name\s+is|tell\s+me\s+my\s+name|identify\s+me|tell\s+me\s+about\s+myself|"
    r"my\s+profile|my\s+account|my\s+details|my\s+information|"
    r"what\s+is\s+my\s+email|my\s+email\s+address|tell\s+me\s+my\s+email|"
    r"what\s+is\s+my\s+role|my\s+role|tell\s+me\s+my\s+role|"
    r"what\s+do\s+you\s+know\s+about\s+me|am\s+i\s+an\s+admin|"
    r"am\s+i\s+an\s+employee|tell\s+me\s+about\s+me)\b",
    re.IGNORECASE,
)

_NAME_WORDS = re.compile(r"\bname\b", re.IGNORECASE)
_EMAIL_WORDS = re.compile(r"\bemail\b|\bemail\s+address\b", re.IGNORECASE)
_ROLE_WORDS = re.compile(r"\brole\b|\badmin\b|\bemployee\b", re.IGNORECASE)

SELF_IDENTITY_UNAVAILABLE = ("I can't confirm your identity from the account information available. "
                             "Please sign in to your account and try again.")


def check_self_identity(question: str, scope) -> str | None:
    """Answer questions about the user's own identity (name, email, role) from the verified account.

    This is a hard guard: the answer never comes from retrieved records and never uses the language
    model. An unverified or guest account gets a safe message instead of a guess.
    """
    if not SELF_IDENTITY_PATTERNS.search(question):
        return None
    if scope.user_id.startswith("guest:") or not scope.user_name:
        return SELF_IDENTITY_UNAVAILABLE

    asks_name = bool(_NAME_WORDS.search(question))
    asks_email = bool(_EMAIL_WORDS.search(question))
    asks_role = bool(_ROLE_WORDS.search(question))

    # "who am i" with no specific field word is a general identity question.
    general = not (asks_name or asks_email or asks_role)

    parts = []
    if general or asks_name:
        parts.append(f"Your name is {scope.user_name}.")
    if (general or asks_email) and scope.user_email:
        parts.append(f"Your email is {scope.user_email}.")
    if (general or asks_role) and scope.user_role:
        parts.append(f"Your role is {scope.user_role}.")

    if not parts:
        parts.append(f"Your name is {scope.user_name}.")

    return " ".join(parts)


COMPANY_IDENTITY_PATTERNS = re.compile(
    r"\b(?:what\s+is\s+my\s+company|my\s+company|what\s+is\s+my\s+workspace|my\s+workspace|"
    r"which\s+company|which\s+workspace|my\s+organization|my\s+organization\s+name|"
    r"what\s+organization\s+am\s+i\s+in|my\s+company\s+name|"
    r"company\s+name\s+of\s+([A-Za-z][A-Za-z .'-]*?)|"
    r"([A-Za-z][A-Za-z .'-]*?)['’]s\s+company|"
    r"what\s+is\s+([A-Za-z][A-Za-z .'-]*?)['’]s\s+company)\b",
    re.IGNORECASE,
)

_COMPANY_PERSON_PATTERNS = (
    r"what\s+is\s+([A-Za-z][A-Za-z .'-]{1,40}?)['’]s\s+company\b",
    r"company\s+name\s+of\s+([A-Za-z][A-Za-z .'-]{1,40}?)(?=\s*(?:$|[?.!]|company|workspace|organization))",
    r"([A-Za-z][A-Za-z .'-]{1,40}?)['’]s\s+company\b",
)


def _person_name_from_company_question(question: str) -> str | None:
    """Extract a person's name from 'company name of <person>' or '<person>'s company' questions."""
    _COMPANY_STOP_WORDS = {'company', 'companies', 'workspace', 'workspaces',
                           'organization', 'organizations', 'corporation', 'corp', 'inc', 'llc'}
    for pattern in _COMPANY_PERSON_PATTERNS:
        m = re.search(pattern, question, re.IGNORECASE)
        if m:
            name = m.group(1).strip()
            name = name.strip(" .'-")
            # Remove trailing stop words that may have been captured.
            words = name.split()
            while words and words[-1].lower() in _COMPANY_STOP_WORDS:
                words.pop()
            name = ' '.join(words).strip(" .'-")
            if name and len(name) >= 2:
                return name
    return None


def check_company_identity(question: str, scope) -> str | None:
    """Answer 'what is my company' / 'my workspace' / '<person>'s company' questions from verified accounts."""
    if not getattr(settings, "STRUCTURED_QUERIES", True):
        return None
    if not COMPANY_IDENTITY_PATTERNS.search(question):
        return None
    # Do not hijack data questions that merely mention "my workspace"
    # (for example, "show leave requests in my workspace").
    if re.search(
        r"\b(?:leave|leaves|vacation|time\s*off|attendance|timesheets?|logged\s*time|"
        r"tasks?|cards?|boards?|projects?|tickets?|bugs?)\b",
        question, re.IGNORECASE,
    ):
        return None
    if scope.user_id.startswith("guest:"):
        return None

    # Check if asking about a specific person's company.
    person_name = _person_name_from_company_question(question)
    if person_name:
        # If asking about yourself, use the already-resolved scope (no DB lookup needed).
        if scope.user_name and person_name.casefold() == scope.user_name.casefold():
            if scope.user_company:
                return f"{person_name}'s company is {scope.user_company}."
            return f"{person_name} doesn't have a company/workspace recorded."
        # Privacy: only admins may look up another member's company/workspace.
        if not scope.is_admin:
            return "You are not authorized to view other members' company details."
        try:
            from . import mongo_service
            db = mongo_service.traced_db()
            # Direct name lookup across common name fields.
            user = db["users"].find_one(
                {
                    "$or": [
                        {"name": {"$regex": person_name, "$options": "i"}},
                        {"fullName": {"$regex": person_name, "$options": "i"}},
                        {"full_name": {"$regex": person_name, "$options": "i"}},
                        {"firstName": {"$regex": person_name, "$options": "i"}},
                        {"first_name": {"$regex": person_name, "$options": "i"}},
                        {"displayName": {"$regex": person_name, "$options": "i"}},
                        {"display_name": {"$regex": person_name, "$options": "i"}},
                        {"username": {"$regex": person_name, "$options": "i"}},
                    ]
                },
                {"lastActiveWorkspace": 1, "name": 1, "email": 1},
            )
            if not user:
                return f"I couldn't find a user named '{person_name}'."
            workspace_id = user.get("lastActiveWorkspace")
            if not workspace_id:
                return f"{person_name} doesn't have a company/workspace recorded."
            sid = str(workspace_id)
            workspace = db["workspaces"].find_one({"_id": sid})
            if not workspace:
                try:
                    from bson import ObjectId
                    workspace = db["workspaces"].find_one({"_id": ObjectId(sid)})
                except Exception:
                    workspace = None
            if not workspace:
                return f"{person_name}'s workspace could not be resolved."
            company = pick_display_name(workspace)
            if not company:
                company = workspace.get("name") or workspace.get("project") or "Unknown company"
            return f"{person_name}'s company is {company}."
        except (PyMongoError, ConfigError, MongoServiceError) as exc:
            logger.warning("event=company_lookup_failed component=identity_lookup exception_type=%s",
                           type(exc).__name__)
            raise MongoServiceError("Could not verify the requested company information.") from exc

    # "my company" / "my workspace" questions.
    if not scope.user_company:
        return None
    return f"Your company is {scope.user_company}."


def check_conversational(question: str) -> str | None:
    cleaned = " ".join(re.sub(r"[^a-z0-9\s]", "", question.lower()).split())
    if not cleaned:
        return None
    if cleaned in GREETING_WORDS:
        return "Hello! How can I help you today? You can ask me about employees, workspaces, projects, tasks, departments, or other data in the database."
    if cleaned in HOW_ARE_YOU_WORDS:
        return "I'm doing well, thank you! How can I assist you with your projects, employees, or database records today?"
    if cleaned in THANKS_WORDS:
        return "You're welcome! Let me know if you need any other information from the database."
    if cleaned in GOODBYE_WORDS:
        return "Goodbye! Have a great day ahead. Feel free to come back whenever you need database insights."
    if cleaned in CAPABILITIES_WORDS:
        return ("I am your Chatbot. You can ask me to list employees, "
                "check assigned tasks, view departments, inspect projects.")
    return None


def strip_greeting(text: str) -> str:
    cleaned = re.sub(
        r"^(?:hello|hi|hey|good\s+(?:morning|afternoon|evening)|greetings|namaste)\b[\s,!:\.\-]*",
        "", text, flags=re.IGNORECASE
    ).strip()
    return cleaned or text


def validate_question(question) -> str:
    if not isinstance(question, str):
        raise InvalidRequestError("The question must be text.")
    question = " ".join(question.split())
    if len(question) < MIN_QUESTION_CHARS:
        raise InvalidRequestError("Please type a question.")
    if len(question) > MAX_QUESTION_CHARS:
        raise InvalidRequestError(f"Please keep your question under {MAX_QUESTION_CHARS} characters.")
    return question


def _group(hits: list) -> list:
    """Merge chunks of the same document; best-scoring document first."""
    groups = {}
    for hit in hits:
        groups.setdefault(hit.doc_key, []).append(hit)
    ordered = sorted(groups.values(), key=lambda g: max(h.score for h in g), reverse=True)
    return [sorted(g, key=lambda h: h.chunk_index) for g in ordered]


_LOGGED_TIME_LINE = re.compile(
    r"^\s*(?:Logged\s+Time|Time\s+Logged|LoggedTime|Work\s+Logs?|Time\s+Logs?|Timesheets?)\b",
    re.IGNORECASE,
)


def _without_logged_time_text(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not _LOGGED_TIME_LINE.match(line))


def _clean_context_ids(text: str) -> str:
    """Resolve user IDs to names in LLM context; redact raw user/document hex IDs so the LLM never sees them."""
    if not isinstance(text, str) or not text:
        return text
    found_ids = list(set(_HEX24_STANDALONE.findall(text)))
    if found_ids:
        try:
            from .mongo_service import traced_db as get_db
            from bson import ObjectId
            db = get_db()
            candidates = []
            for sid in found_ids:
                candidates.append(sid)
                if len(sid) == 24:
                    try:
                        candidates.append(ObjectId(sid))
                    except Exception:
                        pass
            users_map = {}
            for u in db["users"].find({"_id": {"$in": candidates}}, {"name": 1, "fullName": 1, "firstName": 1, "lastName": 1, "username": 1}):
                uid = str(u["_id"])
                uname = u.get("name") or u.get("fullName") or " ".join(filter(None, [u.get("firstName"), u.get("lastName")])) or u.get("username")
                if uname:
                    users_map[uid] = uname
            for uid, uname in users_map.items():
                pattern = re.compile(rf'(?:(?:the\s+)?(?:user\s+(?:with\s+)?(?:ID|id|Id):?\s*)|(?:(?:ID|id|Id):?\s*))?{uid}\b', re.IGNORECASE)
                text = pattern.sub(uname, text)
        except Exception:
            pass
    # For common user relation lines like "Owner ID: <hex>", "Members ID: <hex>" where the user is unresolved:
    text = re.sub(r'^(?:Owner|Members|Assignee|Assignees|Uploaded By|Created By)\s+IDs?:\s*[0-9a-fA-F]{24}\b', r'', text, flags=re.MULTILINE | re.IGNORECASE)
    # Strip any remaining standalone hex IDs from context
    text = _HEX24_STANDALONE.sub('', text)
    return text


def build_context(main_groups: list, related_groups: list, budget: int = None,
                  include_logged_time: bool = True):
    """Build the prompt context under a character budget. Returns (context, included_main, included_related)."""
    budget, used = budget or settings.MAX_CONTEXT_CHARS, 0
    blocks, main_done, related_done = [], [], []
    label_of = {}

    def add(label, group, note=""):
        nonlocal used, truncated_first
        text = "\n...\n".join(_clean_context_ids(redact_sensitive_text(_strip_html(h.text))) for h in group)
        if not include_logged_time:
            text = _without_logged_time_text(text)
        prefix = f"[{label}]{note}\n"
        remaining = budget - used - (2 if blocks else 0)
        if remaining <= len(prefix):
            return False
        if len(prefix) + len(text) > remaining:
            if blocks:
                return False
            cut = text[:remaining - len(prefix)]
            # Never cut a record mid-line: fall back to the last complete line.
            newline = cut.rfind("\n")
            if newline > 0:
                cut = cut[:newline]
            text = cut.rstrip()
            truncated_first = True
        block = prefix + text
        blocks.append(block)
        used += len(block) + 2
        return True

    total_groups = len(main_groups) + len(related_groups)
    truncated_first = False
    for number, group in enumerate(main_groups, 1):
        if add(str(number), group):
            main_done.append(group)
            label_of[group[0].doc_key] = number
    for number, group in enumerate(related_groups, 1):
        via = group[0].via or {}
        origin = label_of.get(via.get("from_doc"))
        note = f" (linked from record {origin} via '{via.get('field')}')" if origin else ""
        if add(f"R{number}", group, note):
            related_done.append(group)
    context_text = "\n\n".join(blocks)
    dropped = total_groups - len(main_done) - len(related_done)
    if dropped > 0 or truncated_first:
        # Tell the model explicitly what it cannot see, so it never presents a
        # partial view as complete (a major hallucination source).
        shown = len(main_done) + len(related_done)
        context_text += (
            f"\n\nNote: only {shown} of the {total_groups} retrieved records fit in this context"
            + (" and the last shown record was cut off." if truncated_first else ".")
            + " The remaining records were NOT shown. Answer only from the records above; "
            "if the question asks for all/every item, say the list may not be complete."
        )
    return context_text, main_done, related_done


_REFUSAL_START = re.compile(
    r"^(?:i (?:couldn'?t|can'?t|could not|cannot|was unable to|am unable to) find"
    r"|no (?:matching )?(?:records|entries|results|data|information|details)"
    r"|i don'?t have (?:any )?(?:information|data|records|details)"
    r"|i (?:do not|don'?t) see any|not found|nothing (?:found|matches)"
    r"|the records don'?t (?:contain|show|include))",
    re.IGNORECASE,
)


def _is_refusal(answer: str) -> bool:
    """True when the answer is a not-found refusal, even when the model paraphrases it.

    The LLM is instructed to reply with the exact NOT_FOUND sentence, but it sometimes
    paraphrases; an undetected refusal would otherwise get sources attached and look
    like a verified partial answer.
    """
    text = " ".join(str(answer or "").split())
    if not text:
        return False
    head = text[:200]
    if head.lower().startswith(NOT_FOUND_ANSWER.lower().rstrip(".")):
        return True
    return bool(_REFUSAL_START.match(head))


def _source(group, related=False) -> dict:
    head = group[0]
    source = {"collection": head.collection, "document_id": head.primary_id, "name": head.display_name,
              "score": round(max(h.score for h in group), 4), "related": related}
    if related and head.via:
        source["via"] = {"from": list(head.via["from_doc"]), "field": head.via["field"],
                         "direction": head.via["direction"]}
    return source


def _verify_sources(sources: list[dict], allowed_ids: set[str] | None) -> list[dict]:
    """Keep only sources with at least one chunk ID in the caller's allowed set."""
    if allowed_ids is None:
        return sources
    return [
        source for source in sources
        if any(doc_id.startswith(f"{source.get('collection')}:{source.get('document_id')}:")
               for doc_id in allowed_ids)
    ]


def _distinct_person_sources(sources: list[dict]) -> list[dict]:
    """Keep only deduplicated sources from the 'users' collection with human names."""
    seen = set()
    unique = []
    for source in sources or []:
        if str(source.get("collection") or "").lower() != "users":
            continue
        doc_id = str(source.get("document_id") or "").strip()
        name = str(source.get("name") or "").strip()
        if not name or _HEX24_STANDALONE.fullmatch(name):
            try:
                db = mongo_service.traced_db()
                user = db["users"].find_one({"_id": {"$in": structured_query._id_variants([doc_id])}}, {"name": 1, "fullName": 1})
                name = (user or {}).get("name") or (user or {}).get("fullName") or ""
            except Exception:
                pass
        if not name or _HEX24_STANDALONE.fullmatch(name):
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        s_copy = dict(source)
        s_copy["name"] = name
        unique.append(s_copy)
    return unique


def _person_disambiguation_answer(sources: list[dict]) -> str:
    """Build a clean disambiguation answer without exposing raw database IDs."""
    db = mongo_service.traced_db()
    lines = []
    for s in sources:
        doc_id = s.get("document_id")
        user = None
        if doc_id:
            try:
                user = db["users"].find_one(
                    {"_id": {"$in": structured_query._id_variants([doc_id])}},
                    {"name": 1, "fullName": 1, "role": 1, "email": 1, "title": 1}
                )
            except Exception:
                pass
        name = (user or {}).get("name") or (user or {}).get("fullName") or s.get("name")
        if not name or _HEX24_STANDALONE.fullmatch(str(name).strip()):
            continue
        details = []
        role = (user or {}).get("role") or (user or {}).get("title")
        if role and str(role).strip().lower() not in {"user"}:
            details.append(f"Role: {str(role).capitalize()}")
        email = (user or {}).get("email")
        if email and "@" in str(email):
            details.append(f"Email: {email}")
        detail_str = f" ({', '.join(details)})" if details else ""
        lines.append(f"- **{name}**{detail_str}")

    if not lines:
        return NOT_FOUND_ANSWER
    return "I found multiple team members matching that name. Please specify which one you mean:\n\n" + "\n".join(lines)


SOURCE_CAP = 25


_REFERENCE_PATTERN = re.compile(
    r"\b(?:and|also|it|its|their|them|those|these|his|her|him|he|she|which ones?|what about|"
    r"who else|sort|sorted|group|grouped|grouping|breakdown|filter|more|that|this)\b",
    re.IGNORECASE,
)


def _retrieval_query(question: str, history: list) -> str:
    """Use a recent prior question as a narrow anchor for elliptical follow-ups, never prior answers.

    Blending several prior questions into the embedding query causes retrieval drift: the
    earlier topics dominate the vector and the current question retrieves the wrong records,
    which the LLM then weaves into an answer. So history is only included for genuinely
    elliptical questions (pronouns/references, or very short follow-ups), and only the
    immediately preceding question is used.
    """
    if not history:
        return question
    words = question.split()
    if len(words) > 6 and not _REFERENCE_PATTERN.search(question):
        return question
    prior_turn = history[-1]
    prior = " ".join(str(prior_turn.get("question", "")).split())
    if not prior:
        return question
    names = []
    for source in prior_turn.get("sources", []):
        name = " ".join(str(source.get("name") or "").split())
        if name and name.casefold() not in {item.casefold() for item in names}:
            names.append(name)
    entity_context = f"\nSourced entities: {', '.join(names[:8])}" if names else ""
    return (f"Follow-up context: {prior}{entity_context}\n"
            f"Current question (focus retrieval on this): {question}")[-2000:]


def _is_ordinal_followup(question: str) -> bool:
    """Ordinals require a source-ordered list, which chat prose alone cannot guarantee."""
    return bool(re.fullmatch(
        r"(?:what(?:'s| is| was)\s+(?:the\s+)?|which\s+(?:one\s+)?(?:was|is)\s+(?:the\s+)?|name\s+the\s+)"
        r"(first|second|third|last)(?:\s+(?:one|item|category|person|task|project))?[?.!]*",
        question.strip(), flags=re.IGNORECASE,
    ))


def _has_ambiguous_person_reference(question: str, history: list) -> bool:
    """Ask for a name when a person pronoun has zero or multiple sourced referents."""
    if not history or not re.search(r"\b(?:he|him|his|she|her|hers|their)\b", question, re.IGNORECASE):
        return False
    if not re.search(r"\b(?:email|role|workspace|company|department|task|project|manager|name|work)\b",
                     question, re.IGNORECASE):
        return False
    # If the question explicitly names a person who exists in the users collection,
    # the pronoun is a bound reference to that named person, not an ambiguous reference to history.
    words = [w for w in re.findall(r"[A-Za-z][A-Za-z'-]*", question) if len(w) >= 3]
    for w in words:
        if w.lower() not in structured_query._NAME_STOPS and w.lower() not in structured_query._LOGGED_TIME_STOPS:
            try:
                if structured_query._ids_by_name("users", w):
                    return False
            except Exception:
                pass
    people = {
        str(source.get("name") or "").strip().casefold()
        for source in history[-1].get("sources", [])
        if str(source.get("collection") or "").casefold() == "users" and source.get("name")
    }
    return len(people) != 1


def _person_selected_from_history(question: str, history: list):
    """Resolve a bare name only when it exactly matches a prior person lookup choice."""
    if not history or not structured_query.is_person_lookup_question(history[-1].get("question", "")):
        return None
    candidates = {}
    for source in history[-1].get("sources", []):
        name = " ".join(str(source.get("name") or "").split())
        if str(source.get("collection") or "").casefold() == "users" and name:
            candidates[name.casefold()] = source
    if len(candidates) < 2:
        return None
    selection = " ".join(str(question).strip().rstrip("?.!").split()).casefold()
    return candidates.get(selection)


def _ground_history(history: list) -> list:
    """Bound history and replace generated prose with names from persisted source metadata."""
    grounded = []
    for turn in (history or [])[-2:]:
        entities = []
        for source in turn.get("sources") or []:
            name = " ".join(str(source.get("name") or "").split())
            collection = " ".join(str(source.get("collection") or "").split())
            if not name:
                continue
            label = f"{name} ({collection})" if collection else name
            if label.casefold() not in {item.casefold() for item in entities}:
                entities.append(label)
        grounded.append({
            "question": " ".join(str(turn.get("question", "")).split()),
            # Never reuse the previous generated answer as evidence.
            "answer": "Sourced entities: " + "; ".join(entities[:8]) if entities else "",
            "sources": turn.get("sources") or [],
        })
    return grounded


_EMPTY_BULLET_LINE = re.compile(
    r"^\s*(?:[•*+\-]|\d+[.)])\s*[\s,.;:•·\-\u00a0\u200b-\u200d\ufeff]*$"
)


def _strip_blank_bullet_lines(text: str) -> str:
    lines = []
    for line in unescape(str(text or "")).splitlines():
        if _EMPTY_BULLET_LINE.match(line):
            continue
        if not line.strip() and (not lines or not lines[-1].strip()):
            continue
        lines.append(line.rstrip())
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines).strip()


def _remember(session_id, question, result, edit_index=None, user_id=None, workspace_id=None):
    # This also protects chat history from answers cached before redaction was added.
    result["answer"] = redact_sensitive_text(result.get("answer", ""))
    if session_id:
        if edit_index is None:
            chat_memory.add(session_id, question, result["answer"], owner_id=user_id)
        else:
            chat_memory.replace(session_id, edit_index, question, result["answer"], owner_id=user_id)
    # Store user exchange into Mem0 for cross-session continuity
    if user_id and result.get("answer") and not result.get("blocked"):
        mem0_memory.add_async(question, result["answer"], user_id, workspace_id=workspace_id)


def _plain_answer(exact) -> str:
    """The exact result without the LLM, used when the language model is unavailable."""
    head = (f"The language model is unavailable right now, so this is the plain result read directly from the "
            f"database: {exact.total} matching record(s) in '{exact.collection}' (conditions: {exact.conditions}).")
    if exact.operation == "count":
        return head
    items = "\n".join(f"- {r['name'] or r['text'][:160]}" for r in exact.records)
    more = "" if exact.complete else f"\n\nShowing the first {len(exact.records)} of {exact.total}."
    return f"{head}\n\n{items}{more}"


def _field_from_text(text: str, label: str) -> str:
    match = re.search(rf"\b{re.escape(label)}:\s*([^;]+)", text or "", re.IGNORECASE)
    return match.group(1).strip() if match else ""


def _unique_records(records: list) -> list:
    """Collapse duplicate display rows while keeping the richest copy."""
    unique, seen = [], {}
    for record in records or []:
        text = _strip_html(record.get("text", "") or "")
        name = _strip_html(str(record.get("name") or "")).strip()
        status = _field_from_text(text, "status").casefold()
        project = _field_from_text(text, "project").casefold()
        key = (("name", name.casefold(), status, project) if name
               else ("id", str(record.get("document_id") or text.casefold())))
        current = seen.get(key)
        if current is None:
            seen[key] = len(unique)
            unique.append(record)
        elif len(text) > len(_strip_html(unique[seen[key]].get("text", "") or "")):
            unique[seen[key]] = record
    return unique


_BLANK_TEXT = re.compile(r"[\u00a0\u200b-\u200d\ufeff\u2022\u00b7]+")
_PLACEHOLDER_VALUES = {"yes", "no", "true", "false", "none", "null", "n/a", "na", "-", "--"}


def _meaningful_field(value: str) -> bool:
    text = unescape(str(value or ""))
    text = _strip_html(text)
    text = _BLANK_TEXT.sub(" ", text)
    text = " ".join(text.split()).strip()
    if not re.search(r"[A-Za-z0-9]", text):
        return False
    return text.casefold() not in _PLACEHOLDER_VALUES


def _format_board_answer(exact) -> str:
    """Render board/card exact records as clean, scannable grouped markdown.

    No box-drawing (keeps output readable on any screen), no raw URLs, no LLM
    truncation — every matching record is shown once.
    """
    records = _unique_records(exact.records or [])
    if not records:
        return f"No {exact.collection} records found."

    def _status_of(text):
        m = re.search(r"\bstatus:\s*([^;]+)", text or "", re.IGNORECASE)
        return (m.group(1).strip() if m else "Unknown")

    STATUS_EMOJI = {
        "planning": "🟡", "plan": "🟡",
        "in-progress": "🔵", "in progress": "🔵", "in_progress": "🔵",
        "done": "🟢", "completed": "🟢", "complete": "🟢", "closed": "🟢",
        "blocked": "🔴",
    }

    def _emoji(status):
        s = str(status).strip().lower().replace("-", " ").replace("_", " ")
        return STATUS_EMOJI.get(s, "⚪")

    groups = {}
    for r in records:
        groups.setdefault(_status_of(r.get("text", "")), []).append(r)

    order = ["in progress", "planning", "done", "blocked"]

    def sort_key(status):
        s = str(status).strip().lower().replace("-", " ").replace("_", " ")
        try:
            return (order.index(s), s)
        except ValueError:
            return (99, s)

    lines = [f"📊 {len(records)} {exact.collection.title()} Records", ""]
    for status in sorted(groups, key=sort_key):
        items = groups[status]
        label = status.title() if status else "Other"
        lines.append(f"### {_emoji(status)} {label} ({len(items)})")
        lines.append("")
        for r in items:
            name = r.get("name") or r.get("document_id") or "Untitled"
            text = _strip_html(r.get("text", "") or "")
            fields = {}
            for part in text.split(";"):
                part = part.strip()
                if ":" in part:
                    k, v = part.split(":", 1)
                    fields[k.strip().lower()] = v.strip()
            lines.append(f"**{_emoji(status)} {name}** — `{label}`")
            bullets = []

            def add_bullet(value):
                value = unescape(str(value or ""))
                value = _strip_html(value)
                value = _BLANK_TEXT.sub(" ", value)
                value = " ".join(value.split()).strip()
                if not _meaningful_field(value) or value.casefold() in {name.casefold(), label.casefold()}:
                    return
                bullet = f"• {value}"
                if bullet not in bullets:
                    bullets.append(bullet)

            for key in ("description", "scope", "next steps", "client", "tools", "deadline"):
                if key in fields:
                    add_bullet(fields[key])
            if not bullets:
                shown = 0
                for k, v in fields.items():
                    if k in {"status", "links", "title", "name", "document id", "document_id"}:
                        continue
                    before = len(bullets)
                    add_bullet(v)
                    if len(bullets) > before:
                        shown += 1
                    if shown >= 3:
                        break
            for b in bullets[:4]:
                lines.append(b)
            urls = re.findall(r"https?://[^\s;]+", text)
            if urls:
                labels = []
                for u in urls[:3]:
                    u = u.rstrip(",.;:)}]")
                    low = u.lower()
                    if "zoom.us" in low:
                        labels.append("[🎥 Meeting](" + u + ")")
                    elif "docs.google.com/document" in low:
                        labels.append("[📄 Doc](" + u + ")")
                    elif "figma.com" in low:
                        labels.append("[🎨 Figma](" + u + ")")
                    elif "swagger" in low:
                        labels.append("[🔌 API](" + u + ")")
                    elif "hubspot" in low:
                        labels.append("[⚙️ HubSpot](" + u + ")")
                    else:
                        labels.append("[🔗 " + urlparse(u).netloc + "](" + u + ")")
                lines.append("🔗 " + " · ".join(labels))
            lines.append("")
    return "\n".join(lines).rstrip()


def _clean_html_text(text: str) -> str:
    """Strip HTML tags while preserving linebreaks and decoding entities."""
    if not text or "<" not in text:
        return text
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", text)
    s = re.sub(r"<[^>]+>", "", s)
    s = unescape(s)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in s.splitlines()]
    return "\n".join(line for line in lines if line)


class _StreamCancelled(Exception):
    """Raised by the SSE sink after a client disconnect; aborts generation in the worker thread."""


_HEX_USER_PHRASE_RE = re.compile(r'(?:the\s+)?user\s+(?:with\s+)?(?:ID|id|Id):?\s*[0-9a-fA-F]{24}\b', re.IGNORECASE)
_HEX_USER_ID_RE = re.compile(r'(?:the\s+)?user\s+ID:?\s*[0-9a-fA-F]{24}\b', re.IGNORECASE)
_HEX_ID_RE = re.compile(r'(?:(?:ID|id|Id):?\s*)?[0-9a-fA-F]{24}\b')


def _stream_safe_segment(text: str) -> str:
    """Preview scrub for one complete line: same credential/hex rules as the final answer.

    The final stored answer still goes through the full _sanitize_ids (incl. DB name
    resolution); this only guarantees a streamed preview never shows a credential
    line or a 24-char hex ID. The client's `done` event carries the authoritative text.
    """
    text = redact_sensitive_text(text)
    text = _HEX_USER_PHRASE_RE.sub('a team member', text)
    text = _HEX_USER_ID_RE.sub('a team member', text)
    return _HEX_ID_RE.sub('', text)


_CREDENTIAL_HINT_RE = re.compile(
    r"(password|passwd|passcode|secret|api[ _-]?key|access[ _-]?token|refresh[ _-]?token|bearer|private[ _-]?key)",
    re.IGNORECASE)
_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


class _StreamSanitizer:
    """Holdback sink adapter: complete lines always emit; long partial lines emit a
    safe prefix so single-paragraph answers still stream gradually.

    A mid-line prefix is withheld when the current line looks like a credential
    assignment, and the cut is walked back out of any 24-char hex run, so a
    credential value or hex ID split across provider chunks is never emitted
    half-scrubbed. The trailing tail is flushed by finish() after the same checks.
    """

    _HOLDBACK = 48

    def __init__(self, sink):
        self._sink = sink
        self._buffer = ""
        self._line_prefix = ""   # raw text already emitted for the current line
        self.emitted_any = False

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self._buffer += chunk
        cut = self._buffer.rfind("\n") + 1
        if cut > 0:
            segment, self._buffer = self._buffer[:cut], self._buffer[cut:]
            self._emit(segment)
        if len(self._buffer) > self._HOLDBACK and not self._current_line_risky():
            cut = len(self._buffer) - self._HOLDBACK
            while 0 < cut < len(self._buffer) and self._buffer[cut - 1] in _HEX_CHARS \
                    and self._buffer[cut] in _HEX_CHARS:
                cut -= 1
            if cut > 0:
                segment, self._buffer = self._buffer[:cut], self._buffer[cut:]
                self._emit(segment)

    def _current_line_risky(self) -> bool:
        line = self._line_prefix + self._buffer
        return bool(_CREDENTIAL_HINT_RE.search(line) or _CREDENTIAL_LINE.search(line))

    def finish(self) -> None:
        if self._buffer:
            segment, self._buffer = self._buffer, ""
            self._emit(segment)

    def _emit(self, segment: str) -> None:
        combined = self._line_prefix + segment
        # Continuation of a line whose start was already emitted: suppress the rest
        # of the line if the combined line is a credential assignment (the part
        # already shown contains no value yet; the final answer is redacted).
        suppress = bool(self._line_prefix) and bool(_CREDENTIAL_LINE.search(combined))
        self._line_prefix = segment.rsplit("\n", 1)[-1] if "\n" in segment else combined
        if suppress:
            return
        trailing_newline = segment.endswith("\n")
        out = _stream_safe_segment(segment[:-1] if trailing_newline else segment)
        if trailing_newline:
            out += "\n"
        if out:
            self.emitted_any = True
            self._sink(out)   # may raise _StreamCancelled after a client disconnect


def _stream_generate(question, context, sanitizer: _StreamSanitizer,
                     max_tokens=None, history=None, memory_context: str = "") -> str:
    """Accumulate generate_stream() chunks (feeding the sink) and return the full raw answer."""
    parts = []
    for piece in llm_service.generate_stream(question, context, max_tokens=max_tokens,
                                             history=history, memory_context=memory_context):
        parts.append(piece)
        sanitizer.feed(piece)
    sanitizer.finish()
    return "".join(parts) or NOT_FOUND_ANSWER


def _exact_answer(question: str, exact, history=None, memory_context: str = "", stream_sink=None) -> dict:
    """Answer from an exact database query (complete list / exact count)."""
    timings = dict(exact.timings)
    mark = time.perf_counter()
    degraded = False
    if exact.direct_answer:
        # Complete data (for example every logged-time entry) is returned byte-for-byte;
        # the LLM is never allowed to shorten it or drop rows.
        answer = _clean_html_text(_sanitize_ids(exact.direct_answer))
    elif exact.collection in {"boards", "cards"} and exact.records:
        # Render board/card records directly as clean grouped markdown: full data,
        # no LLM truncation, no raw URLs.
        answer = _sanitize_ids(_format_board_answer(exact))
    else:
        sanitizer = _StreamSanitizer(stream_sink) if stream_sink is not None else None
        try:
            if sanitizer is None:
                answer = llm_service.generate(question, exact.context, max_tokens=settings.LIST_MAX_TOKENS,
                                              history=history, memory_context=memory_context)
            else:
                answer = _stream_generate(question, exact.context, sanitizer,
                                          max_tokens=settings.LIST_MAX_TOKENS,
                                          history=history, memory_context=memory_context)
        except LLMError as exc:
            if sanitizer is not None and sanitizer.emitted_any:
                raise   # partial answer already streamed: surface the error instead of a degraded replacement
            logger.warning("event=exact_answer_degraded component=llm error_code=%s", exc.code)
            answer, degraded = _plain_answer(exact), True
    answer = redact_sensitive_text(_strip_blank_bullet_lines(_sanitize_ids(answer)))
    timings["llm"] = round((time.perf_counter() - mark) * 1000)
    not_found = not degraded and _is_refusal(answer)
    visible_records = _unique_records(exact.records)
    sources = [] if not_found else [
        {"collection": exact.collection, "document_id": r["document_id"], "name": r["name"],
         "score": None, "related": False} for r in visible_records[:SOURCE_CAP]]
    result = {"question": question, "answer": answer, "sources": sources, "cached": False, "mode": "structured",
            "collection": exact.collection, "total_matching": exact.total, "records_used": len(visible_records),
            "conditions": exact.conditions, "list_mode": True, "degraded": degraded, "timings_ms": timings}
    return result


def ask(
    question,
    top_k=None,
    collections=None,
    hops=None,
    session_id=None,
    edit_index=None,
    user_id=None,
    email=None,
    history=None,
    workspace_id=None,
    resolved_scope=None,
    stream_sink=None,
) -> dict:
    trace, token = retrieval_logger.start_trace(
        operation="ask",
        question=str(question) if isinstance(question, str) else "",
        user_id=str(resolved_scope.user_id if resolved_scope else (user_id or "")) or None,
        workspace_id=str(resolved_scope.workspace_id if resolved_scope else (workspace_id or "")) or None,
    )
    trace_status = "success"
    err_msg = None
    result = None
    try:
        result = _ask_impl(
            question, top_k=top_k, collections=collections, hops=hops,
            session_id=session_id, edit_index=edit_index, user_id=user_id,
            email=email, history=history, workspace_id=workspace_id,
            resolved_scope=resolved_scope, trace=trace, stream_sink=stream_sink,
        )
        _parsed = _current_nlu.get()
        if _parsed is not None and isinstance(result, dict):
            result.setdefault("nlu", {
                "intent": _parsed.intent,
                "confidence": _parsed.confidence,
                "corrections": _parsed.corrections,
                "resolved": bool(_parsed.resolved_query),
                "ambiguous": _parsed.ambiguous,
                "entities": {k: v for k, v in _parsed.entities.items() if v},
            })
        if result.get("blocked"):
            trace_status = "blocked"
        elif result.get("clarify"):
            trace_status = "clarify"
        elif not result.get("sources") and _is_refusal(result.get("answer", "")):
            trace_status = "no_data"
        return result
    except AuthorizationError as exc:
        trace_status = "denied"
        err_msg = exc.code
        raise
    except ChatbotError as exc:
        trace_status = "error"
        err_msg = exc.code
        raise
    except Exception as exc:
        trace_status = "error"
        err_msg = type(exc).__name__
        raise
    finally:
        summary = retrieval_logger.finish_trace(trace, token, status=trace_status, error_message=err_msg)
        if isinstance(result, dict):
            result["retrieval_trace"] = summary


def _ask_impl(
    question,
    top_k=None,
    collections=None,
    hops=None,
    session_id=None,
    edit_index=None,
    user_id=None,
    email=None,
    history=None,
    workspace_id=None,
    resolved_scope=None,
    trace=None,
    stream_sink=None,
) -> dict:
    question = validate_question(question)
    if trace is not None:
        trace.question = question[:240]
    if session_id is not None and (not isinstance(session_id, str) or not re.fullmatch(r"[A-Fa-f0-9-]{1,64}", session_id)):
        raise InvalidRequestError("'session_id' must be a valid session identifier.")
    warning = action_guard.warning_for_request(question)
    if warning:
        retrieval_logger.set_intent("safety_warning", f"Blocked by action_guard ({warning.get('category')})")
        return {
            "question": question,
            "answer": warning["message"],
            "sources": [],
            "cached": False,
            "mode": "safety_warning",
            "blocked": True,
            "warning": warning,
            "timings_ms": {"total": 0},
        }
    scope = resolved_scope or authorization_service.resolve_scope(user_id, email=email, workspace_id=workspace_id)
    if trace is not None:
        trace.user_id = scope.user_id
        trace.workspace_id = scope.workspace_id
    chat_owner_id = scope.chat_owner_id

    # Keep saved chat transcripts available to the UI, but do not use prior turns
    # to interpret a new request while contextual memory is disabled.
    if not settings.CHAT_CONTEXT_ENABLED:
        history = []
        edit_index = None

    # Self-identity questions are about the current account only, not another user's data,
    # so answer them before the mentions-another-user guard.
    self_identity = check_self_identity(question, scope)
    if self_identity is not None:
        retrieval_logger.set_intent("self_identity", "Matched SELF_IDENTITY_PATTERNS")
        result = {
            "question": question,
            "answer": self_identity,
            "sources": [],
            "cached": False,
            "mode": "self_identity",
            "timings_ms": {"total": 0}
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    # Company identity check – placed after the anti‑OSINT guard as recommended.
    company_identity = check_company_identity(question, scope)
    if company_identity is not None:
        retrieval_logger.set_intent("company_identity", "Matched COMPANY_IDENTITY_PATTERNS")
        result = {
            "question": question,
            "answer": company_identity,
            "sources": [],
            "cached": False,
            "mode": "company_identity",
            "timings_ms": {"total": 0}
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    if not scope.is_admin and (
        structured_query.is_person_lookup_question(question) or structured_query.is_person_attribute_question(question)
    ) and authorization_service.mentions_another_user(question, scope.user_id, scope.user_name):
        retrieval_logger.set_intent("cross_user_denied", "Non-admin queried another user's person/attribute details")
        raise AuthorizationError("You are not authenticated , to access information")
    if session_id and not chat_memory.can_access(session_id, owner_id=chat_owner_id):
        raise InvalidRequestError("This chat session does not belong to your account.")
    if history is None:
        state = chat_memory.get_state(session_id, owner_id=chat_owner_id) if session_id else {
            "turns": [], "offset": 0,
        }
        history, history_offset = state["turns"], state["offset"]
    else:
        history = history[-chat_memory.MAX_TURNS:]
        history_offset = 0
    if edit_index is not None:
        if (not isinstance(edit_index, int) or isinstance(edit_index, bool)
                or not history_offset <= edit_index < history_offset + len(history)):
            raise InvalidRequestError(
                f"This turn is outside the {chat_memory.MAX_TURNS}-turn edit history. "
                "Refresh the chat and edit a more recent turn."
            )
        history = history[:edit_index - history_offset]
    history = _ground_history(history)
    parsed_nlu = _nlu_understand(question, history)
    _current_nlu.set(parsed_nlu)
    memory_context = (
        mem0_memory.search(question, scope.chat_owner_id, scope.workspace_id)
        if settings.MEM0_ENABLED else ""
    )

    selected_person = _person_selected_from_history(question, history)
    if selected_person:
        retrieval_logger.set_intent("person_selection", "Resolved bare name selection from prior turn")
        result = {
            "question": question,
            "answer": f"Got it — {selected_person['name']}. What would you like to know about them?",
            "sources": [selected_person],
            "cached": False,
            "mode": "person_selection",
            "timings_ms": {"total": 0},
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    conversational = check_conversational(question)
    if conversational is None and parsed_nlu is not None:
        conversational = check_conversational(parsed_nlu.corrected)
    if conversational is None and parsed_nlu is not None and parsed_nlu.intent == "greeting":
        conversational = ("Hello! How can I help you today? You can ask me about employees, workspaces, "
                          "projects, tasks, departments, or other data in the database.")
    if conversational is not None:
        retrieval_logger.set_intent("conversational", "Matched greeting/capabilities/thanks fast-path")
        result = {
            "question": question,
            "answer": conversational,
            "sources": [],
            "cached": False,
            "mode": "conversational",
            "timings_ms": {"total": 0}
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    if history and _is_ordinal_followup(question):
        retrieval_logger.set_intent("clarify_ordinal", "Ordinal follow-up requires named item")
        result = {
            "question": question,
            "answer": "I can’t reliably identify that item from the earlier generated list. Please repeat the list or name the item you mean.",
            "sources": [],
            "cached": False,
            "mode": "clarify",
            "clarify": True,
            "timings_ms": {"total": 0},
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    if _has_ambiguous_person_reference(question, history):
        retrieval_logger.set_intent("clarify_ambiguous_person", "Pronoun reference has zero or multiple referents")
        result = {
            "question": question,
            "answer": "Which person do you mean? Please give me their name so I can look up the right information.",
            "sources": [],
            "cached": False,
            "mode": "clarify",
            "clarify": True,
            "timings_ms": {"total": 0},
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    # NLU ambiguity intercept: only follow-up/pronoun ambiguity (legacy
    # ambiguous-person check above already ran first and is unchanged).
    if (parsed_nlu is not None and getattr(settings, "NLU_CLARIFY_ENABLED", True)
            and parsed_nlu.ambiguous and parsed_nlu.is_followup
            and parsed_nlu.clarification and not parsed_nlu.resolved_query):
        retrieval_logger.set_intent("clarify_nlu", "NLU detected unresolvable follow-up/pronoun reference")
        result = {
            "question": question,
            "answer": parsed_nlu.clarification,
            "sources": [],
            "cached": False,
            "mode": "clarify",
            "clarify": True,
            "timings_ms": {"total": 0},
        }
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    if parsed_nlu is not None:
        query_text = parsed_nlu.effective_query
        # Masked fragments only (log**d, log?ged): a trailing sentence "?"
        # must not trigger legacy corpus correction (it rewrites does->docs).
        if re.search(r"[*#•]|\w\?\w", query_text):
            query_text = query_correction.correct_query(query_text)
        query_text = structured_query.normalize_role_lookup_question(query_text)
    else:
        query_text = query_correction.normalize_query(question)
        query_text = query_correction.correct_query(strip_greeting(query_text))
        query_text = structured_query.normalize_role_lookup_question(query_text)
    prefer_semantic = bool(parsed_nlu and parsed_nlu.prefer_semantic)

    # Company leave-policy questions are answered deterministically from the
    # official documents in knowledge/policies, so the answer is grounded in the
    # source text and never invented. "combined" questions also fold in the
    # caller's own leave records. Pure record questions return None here and fall
    # through to the existing structured pipeline below.
    policy_result = policy_service.answer(query_text, scope=scope, history=history)
    if policy_result is not None:
        retrieval_logger.set_intent("leave_policy", "Matched company policy knowledge handler")
        policy_result = dict(policy_result)
        policy_result["question"] = question
        policy_result["cached"] = False
        policy_result.setdefault("timings_ms", {})
        _remember(session_id, question, policy_result, edit_index, chat_owner_id,
                  workspace_id=scope.workspace_id)
        return policy_result

    top_k = top_k or settings.TOP_K
    list_mode = bool(settings.LIST_TOP_K) and (
        is_list_question(query_text)
        or (parsed_nlu is not None and parsed_nlu.intent in {"list", "count", "compare"}))
    if list_mode:
        top_k = max(top_k, settings.LIST_TOP_K)     # never fewer than the user's mode, more for list questions

    # Personal work queries are answered directly from MongoDB and are not answer-cached.
    # Resolve them before checking Qdrant's remote revision marker, which is needed only
    # to invalidate cached semantic RAG answers.
    if not prefer_semantic and not scope.user_id.startswith("guest:"):
        personal_work = structured_query.try_current_user_work(
            query_text, scope.user_id, history=history, user_name=scope.user_name,
            workspace_id=scope.workspace_id, is_admin=scope.is_admin,
        )
        if personal_work is not None:
            retrieval_logger.set_intent("personal_work", f"Matched current-user work handler ({personal_work.collection})")
            result = _exact_answer(question, personal_work, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    # Leave balances are privacy-sensitive live records; resolve named and personal
    # requests through the same authorization-aware MongoDB handler before cache/RAG.
    if (not prefer_semantic and not scope.user_id.startswith("guest:")
            and structured_query.is_leave_balance_question(query_text)):
        balance_result = structured_query.try_structured(
            query_text,
            history=history,
            current_user_id=scope.user_id,
            is_admin=scope.is_admin,
            restrict_unscoped=True,
            workspace_id=scope.workspace_id,
        )
        if balance_result is not None:
            retrieval_logger.set_intent(
                "leave_balance", f"Matched leave balance query ({balance_result.collection})")
            result = _exact_answer(
                question, balance_result, history,
                memory_context=memory_context, stream_sink=stream_sink)
            _remember(
                session_id, question, result, edit_index, chat_owner_id,
                workspace_id=scope.workspace_id)
            return result
        retrieval_logger.set_intent(
            "leave_balance_unavailable", "No exact leave-balance records were available")
        result = {
            "question": question,
            "answer": (
                "I couldn't find a verified leave balance in the active workspace records. "
                "Please contact HR if you believe this is incorrect."
            ),
            "sources": [],
            "cached": False,
            "mode": "exact",
            "timings_ms": {"total": 0},
        }
        _remember(
            session_id, question, result, edit_index, chat_owner_id,
            workspace_id=scope.workspace_id)
        return result

    # This negated project-status query must bypass the general answer cache:
    # older cached planner answers may include completed projects.
    if not prefer_semantic and scope.is_admin and settings.STRUCTURED_QUERIES and not collections:
        uncompleted_projects = structured_query._uncompleted_projects_answer(
            query_text, workspace_id=scope.workspace_id)
        if uncompleted_projects is not None:
            retrieval_logger.set_intent("uncompleted_projects", "Matched negated project-status rule")
            result = _exact_answer(question, uncompleted_projects, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    if settings.STRUCTURED_QUERIES and structured_query._USER_JOB_TITLE_RE.search(" ".join((query_text or "").split())):
        exact_title = structured_query._user_job_title_answer(query_text, workspace_id=scope.workspace_id)
        if exact_title is not None:
            retrieval_logger.set_intent("user_job_title", "Matched user job title lookup")
            result = _exact_answer(question, exact_title, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    if settings.STRUCTURED_QUERIES and structured_query._ENTITY_STATUS_RE.fullmatch(" ".join((query_text or "").split())):
        exact_status = structured_query._entity_status_answer(query_text, workspace_id=scope.workspace_id)
        if exact_status is not None:
            retrieval_logger.set_intent("entity_status", "Matched project/task status lookup")
            result = _exact_answer(question, exact_status, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    if settings.STRUCTURED_QUERIES and structured_query._ENTITY_DESCRIPTION_RE.fullmatch(" ".join((query_text or "").split())):
        exact_desc = structured_query._entity_description_answer(query_text, workspace_id=scope.workspace_id)
        if exact_desc is not None:
            retrieval_logger.set_intent("entity_description", "Matched project/task description lookup")
            result = _exact_answer(question, exact_desc, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    if settings.STRUCTURED_QUERIES and (
        structured_query._PRIORITY_TASK_COUNT_RE.fullmatch(" ".join((query_text or "").split()))
        or structured_query._ENTITY_PRIORITY_RE.fullmatch(" ".join((query_text or "").split()))
    ):
        exact_prio = structured_query._entity_priority_answer(query_text, workspace_id=scope.workspace_id)
        if exact_prio is not None:
            retrieval_logger.set_intent("entity_priority", "Matched project/task priority lookup")
            result = _exact_answer(question, exact_prio, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    if settings.STRUCTURED_QUERIES and structured_query._WORK_SESSION_RE.search(" ".join((query_text or "").split())):
        exact_ws = structured_query._work_session_answer(
            query_text, current_user_id=scope.user_id, is_admin=scope.is_admin, workspace_id=scope.workspace_id
        )
        if exact_ws is not None:
            retrieval_logger.set_intent("work_sessions", "Matched employee work session lookup")
            result = _exact_answer(question, exact_ws, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    # Project type and status filters must be applied against live board records,
    # before a cached or semantic result can return a loosely similar project.
    if (not prefer_semantic and settings.STRUCTURED_QUERIES and not collections
            and structured_query.is_project_type_question(query_text)):
        exact_projects = structured_query.try_structured(
            query_text, history=history, current_user_id=scope.user_id,
            is_admin=scope.is_admin, restrict_unscoped=True,
            workspace_id=scope.workspace_id,
        )
        if exact_projects is not None:
            retrieval_logger.set_intent("project_type", "Matched project-type structured filter")
            result = _exact_answer(question, exact_projects, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    if settings.STRUCTURED_QUERIES and structured_query._EMPLOYEE_TASK_SUMMARY_RE.search(" ".join((query_text or "").split())):
        exact_summary = structured_query._employee_task_summary_answer(
            query_text, current_user_id=scope.user_id, is_admin=scope.is_admin, workspace_id=scope.workspace_id
        )
        if exact_summary is not None:
            retrieval_logger.set_intent("employee_task_summary", "Matched employee task summary")
            result = _exact_answer(question, exact_summary, history, memory_context=memory_context)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    cache_history = history
    normalized_question = question.casefold()
    # An immediate repeat should use the same context key as the original request.
    while (cache_history and
           " ".join(cache_history[-1]["question"].split()).casefold() == normalized_question):
        cache_history = cache_history[:-1]
    history_key = tuple((turn["question"], turn["answer"]) for turn in cache_history)
    cache_key = (scope.cache_key, session_id, normalized_question, top_k, tuple(sorted(collections or [])), hops,
                 history_key, memory_context, vector_index.current_version())
    cache_started = time.perf_counter()
    cached = _answer_cache.get(cache_key)
    retrieval_logger.log_dependency_metric(
        "cache", "lookup", (time.perf_counter() - cache_started) * 1000,
        "hit" if cached is not None else "miss",
        cache_name="answer", hit=cached is not None,
    )
    if cached is not None:
        retrieval_logger.set_intent("cached", "Served from TTL answer cache")
        retrieval_logger.record_event(
            collection=cached.get("collection") or "answer_cache",
            method="cache.get",
            query={"question": normalized_question},
            documents_retrieved=len(cached.get("sources") or []),
            duration_ms=0.0,
            why="Answer cache hit for matching scope and index version",
            status="ok",
        )
        result = copy.deepcopy(cached)
        result["cached"] = True
        _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
        return result


    # Leave-time questions (Full Leave / Short Leave / Halfday Leave logged time)
    # are read from nested loggedTime entries on leave task cards. Privacy is
    # enforced inside _leave_time_answer: a non-admin account only ever sees its
    # own logged time. Route these before the admin-only structured_candidate check.
    # Also routes superlative leave-count queries ("who takes most leaves").
    if not prefer_semantic and not scope.user_id.startswith("guest:"):
        if (structured_query._LEAVE_TIME_QUESTION_PATTERN.search(query_text)
                or structured_query._LEAVE_COUNT_SUPERLATIVE_PATTERN.search(query_text)
                or structured_query._LEAVE_HISTORY_PATTERN.search(query_text)
                or re.search(r"\bwho\s+(?:is|was|are|were)\s+on\s+leave\b|\bis\s+.*?\s+on\s+leave\b|\bon\s+leave\b", query_text, re.IGNORECASE)) and \
                (structured_query._LEAVE_TYPE_PATTERN.search(query_text)
                 or re.search(r"\bleaves?\b", query_text, re.IGNORECASE)):
            leave_time_exact = structured_query.try_structured(
                query_text,
                history=history,
                current_user_id=scope.user_id,
                is_admin=scope.is_admin,
                restrict_unscoped=True,
                workspace_id=scope.workspace_id,
            )
            if leave_time_exact is not None:
                retrieval_logger.set_intent("leave_records", f"Matched leave pattern ({leave_time_exact.collection})")
                result = _exact_answer(question, leave_time_exact, history, memory_context=memory_context, stream_sink=stream_sink)
                _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
                return result

    # Leave types questions (e.g. "types of leaves", "what leave types exist")
    # scan card titles for configured leave types. No privacy restriction needed:
    # this only reports which leave task types exist, not any user's data.
    if not prefer_semantic and not scope.user_id.startswith("guest:"):
        if structured_query._LEAVE_TYPES_PATTERN.search(query_text):
            leave_types_exact = structured_query.try_structured(
                query_text, history=history,
                current_user_id=scope.user_id, is_admin=scope.is_admin,
                restrict_unscoped=True,
            )
            if leave_types_exact is not None:
                retrieval_logger.set_intent("leave_types", "Matched _LEAVE_TYPES_PATTERN")
                result = _exact_answer(question, leave_types_exact, history, memory_context=memory_context, stream_sink=stream_sink)
                _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
                return result

    # Logged-time / timesheet questions always read only nested `loggedTime` entries on
    # 'cards' and return every entry without LLM truncation. Privacy is enforced inside
    # _logged_time_answer: a non-admin account only ever sees its own logged time.
    logged_time_question = (not structured_query.is_attendance_work_hours_question(query_text, history) and (
        structured_query.is_logged_time_question(query_text)
        or structured_query.is_logged_time_followup(query_text, history)
    ))
    # Prevent guest users (non‑admin) from accessing any logged‑time data.
    if logged_time_question and not scope.is_admin and scope.user_id.startswith("guest:"):
        retrieval_logger.set_intent("logged_time", "Denied guest logged-time query")
        raise AuthorizationError("Guest users are not permitted to view logged‑time information.")
    if logged_time_question and not prefer_semantic:
        exact = structured_query.try_structured(
            query_text,
            history=history,
            current_user_id=None if scope.user_id.startswith("guest:") else scope.user_id,
            is_admin=scope.is_admin,
            restrict_unscoped=True,
            workspace_id=scope.workspace_id,
        )
        if exact is not None:
            retrieval_logger.set_intent("logged_time", f"Matched logged-time query ({exact.collection})")
            result = _exact_answer(question, exact, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    # Attendance questions query the canonical 'attendancedays' collection directly for zero-hallucination presence/punctuality/WFH data.
    attendance_question = bool(structured_query._ATTENDANCE_PATTERN.search(query_text)
                               or structured_query.is_attendance_work_hours_question(query_text, history))
    if attendance_question and not scope.is_admin and scope.user_id.startswith("guest:"):
        retrieval_logger.set_intent("attendance", "Denied guest attendance query")
        raise AuthorizationError("Guest users are not permitted to view attendance information.")
    if attendance_question and not prefer_semantic:
        exact = structured_query.try_structured(
            query_text,
            history=history,
            current_user_id=None if scope.user_id.startswith("guest:") else scope.user_id,
            is_admin=scope.is_admin,
            restrict_unscoped=True,
            workspace_id=scope.workspace_id,
        )
        if exact is not None:
            retrieval_logger.set_intent("attendance", f"Matched attendance query ({exact.collection})")
            result = _exact_answer(question, exact, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    # Project/task team / assignee / member questions ("who is working on ...", "team members of ...", etc.)
    team_question = structured_query.is_team_intent_question(query_text)
    if team_question and not prefer_semantic:
        exact = structured_query.try_structured(
            query_text,
            history=history,
            current_user_id=None if scope.user_id.startswith("guest:") else scope.user_id,
            is_admin=scope.is_admin,
            restrict_unscoped=True,
            workspace_id=scope.workspace_id,
        )
        if exact is not None:
            retrieval_logger.set_intent("team_lookup", f"Matched team/assignee intent ({exact.collection})")
            result = _exact_answer(question, exact, history, memory_context=memory_context, stream_sink=stream_sink)
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result

    structured_candidate = (
        not prefer_semantic
        and (settings.STRUCTURED_QUERIES or logged_time_question) and (not collections or logged_time_question)
        and not _multi_topic_leave_question(query_text) and (scope.embedding_ids is None or scope.is_admin)
        and (logged_time_question or (
            scope.is_admin
            and (settings.LLM_MONGO_QUERY_ENABLED or list_mode or structured_query.mentions_collection(query_text)
                 or structured_query.is_workspace_role_question(query_text)
                 or structured_query.is_person_lookup_question(query_text)
                 or structured_query.is_person_attribute_question(query_text))
        ))
    )
    cache_result = True
    if structured_candidate:
        exact = structured_query.try_structured(
            query_text, history=history,
            current_user_id=scope.user_id, is_admin=scope.is_admin,
            restrict_unscoped=True,
            workspace_id=scope.workspace_id,
        )
        if exact is not None:
            retrieval_logger.set_intent(
                f"structured_{exact.source}",
                f"Structured query on '{exact.collection}' ({exact.operation}: {exact.conditions})",
            )
            result = _exact_answer(question, exact, history, memory_context=memory_context, stream_sink=stream_sink)
            if exact.source != "name-match":
                _answer_cache.set(cache_key, copy.deepcopy(result))
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            return result
        cache_result = False

    retrieval_logger.set_intent("semantic_rag", "Hybrid vector + keyword search with multi-hop expansion")
    timings, started = {}, time.perf_counter()

    def mark(stage):
        nonlocal started
        now = time.perf_counter()
        timings[stage] = round((now - started) * 1000)
        started = now

    retrieval_query = query_correction.expand_query(_retrieval_query(query_text, history))
    if parsed_nlu is not None:
        _expansion = nlu_service.retrieval_expansion(parsed_nlu.effective_query)
        if _expansion:
            retrieval_query = f"{retrieval_query} {_expansion}"
    hits = retrieval.search(retrieval_query, top_k=top_k, collections=collections,
                            allowed_ids=scope.embedding_ids, filter_key=scope.cache_key)
    mark("search")
    if not hits:
        fallback_msg = (
            f"{NOT_FOUND_ANSWER} You can ask me about team members, active projects, tasks, "
            "departments, logged hours, sales leads, or company announcements!"
        )
        result = {"question": question, "answer": fallback_msg, "sources": [], "cached": False,
                  "timings_ms": timings}
        _remember(session_id, question, result, edit_index, chat_owner_id)
        return result

    related = retrieval.expand(hits, hops=hops, allowed_ids=scope.embedding_ids)
    mark("expand")
    budget = max(settings.MAX_CONTEXT_CHARS, settings.LIST_CONTEXT_CHARS) if list_mode else settings.MAX_CONTEXT_CHARS
    context, main_done, related_done = build_context(
        _group(hits), _group(related), budget,
        include_logged_time=structured_query.wants_logged_time(question),
    )
    if stream_sink is not None:
        # Decide person disambiguation BEFORE generating: streamed text is already
        # visible and cannot be discarded afterwards (the non-stream path below
        # keeps its existing post-generation check).
        preview_sources = _verify_sources(
            [_source(g) for g in main_done] + [_source(g, related=True) for g in related_done],
            scope.embedding_ids)
        distinct_preview = _distinct_person_sources(preview_sources)
        if structured_query.is_person_lookup_question(query_text) and len(distinct_preview) > 1:
            result = {
                "question": question,
                "answer": _sanitize_ids(_person_disambiguation_answer(distinct_preview)),
                "sources": preview_sources,
                "cached": False,
                "mode": "person_disambiguation",
                "records_used": len(preview_sources),
                "list_mode": list_mode,
                "timings_ms": timings,
            }
            if cache_result:
                _answer_cache.set(cache_key, copy.deepcopy(result))
            _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
            logger.info("ask: person query %r matched multiple records; returning disambiguation", question)
            return result
        sanitizer = _StreamSanitizer(stream_sink)
        answer = _stream_generate(question, context, sanitizer,
                                  max_tokens=settings.LIST_MAX_TOKENS if list_mode else None,
                                  history=history, memory_context=memory_context)
    else:
        answer = llm_service.generate(question, context, max_tokens=settings.LIST_MAX_TOKENS if list_mode else None,
                                      history=history, memory_context=memory_context)
    answer = _sanitize_ids(redact_sensitive_text(_strip_blank_bullet_lines(answer)))
    mark("llm")

    is_pure_refusal = (
        len(answer.strip()) < 200 and _is_refusal(answer)
    )
    sources = [] if is_pure_refusal else (
        [_source(g) for g in main_done] + [_source(g, related=True) for g in related_done])
    # ---- NEW: verify source IDs against scope ----
    sources = _verify_sources(sources, scope.embedding_ids)
    # ---------------------------------------------
    distinct_persons = _distinct_person_sources(sources)
    if structured_query.is_person_lookup_question(query_text) and len(distinct_persons) > 1:
        result = {
            "question": question,
            "answer": _sanitize_ids(_person_disambiguation_answer(distinct_persons)),
            "sources": sources,
            "cached": False,
            "mode": "person_disambiguation",
            "records_used": len(sources),
            "list_mode": list_mode,
            "timings_ms": timings,
        }
        if cache_result:
            _answer_cache.set(cache_key, copy.deepcopy(result))
        _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
        logger.info("ask: person query %r matched multiple records; returning disambiguation", question)
        return result
    result = {
        "question": question,
        "answer": answer,
        "sources": sources,
        "cached": False,
        "records_used": len(main_done),
        "list_mode": list_mode,
        "timings_ms": timings,}
    if cache_result:
        _answer_cache.set(cache_key, copy.deepcopy(result))
    _remember(session_id, question, result, edit_index, chat_owner_id, workspace_id=scope.workspace_id)
    logger.info("ask: %d hits, %d related, timings=%s", len(hits), len(related), timings)
    return result


def search(query, top_k=None, collections=None, hybrid=None, expand=False, hops=None, user_id=None,
           email=None, workspace_id=None, resolved_scope=None) -> dict:
    """Semantic (and keyword) search without the LLM."""
    trace, token = retrieval_logger.start_trace(
        operation="search",
        question=str(query) if isinstance(query, str) else "",
        user_id=str(resolved_scope.user_id if resolved_scope else (user_id or "")) or None,
        workspace_id=str(resolved_scope.workspace_id if resolved_scope else (workspace_id or "")) or None,
    )
    trace_status = "success"
    err_msg = None
    result = None
    try:
        retrieval_logger.set_intent("search", "Direct semantic/keyword search endpoint")
        result = _search_impl(
            query, top_k=top_k, collections=collections, hybrid=hybrid, expand=expand,
            hops=hops, user_id=user_id, email=email, workspace_id=workspace_id,
            resolved_scope=resolved_scope, trace=trace,
        )
        if result.get("blocked"):
            trace_status = "blocked"
        elif not result.get("results"):
            trace_status = "no_data"
        return result
    except AuthorizationError as exc:
        trace_status = "denied"
        err_msg = exc.code
        raise
    except ChatbotError as exc:
        trace_status = "error"
        err_msg = exc.code
        raise
    except Exception as exc:
        trace_status = "error"
        err_msg = type(exc).__name__
        raise
    finally:
        summary = retrieval_logger.finish_trace(trace, token, status=trace_status, error_message=err_msg)
        if isinstance(result, dict):
            result["retrieval_trace"] = summary


def _search_impl(query, top_k=None, collections=None, hybrid=None, expand=False, hops=None, user_id=None,
                 email=None, workspace_id=None, resolved_scope=None, trace=None) -> dict:
    query = validate_question(query)
    if trace is not None:
        trace.question = query[:240]
    warning = action_guard.warning_for_request(query)
    if warning:
        retrieval_logger.set_intent("safety_warning", f"Blocked by action_guard ({warning.get('category')})")
        return {"query": query, "results": [], "blocked": True, "warning": warning,
                "timings_ms": {"total": 0}}
    _parsed_search = _nlu_understand(query)
    if _parsed_search is not None:
        search_query = query_correction.expand_query(_parsed_search.canonical)
        _expansion = nlu_service.retrieval_expansion(_parsed_search.canonical)
        if _expansion:
            search_query = f"{search_query} {_expansion}"
    else:
        search_query = query_correction.expand_query(query_correction.correct_query(query))
    started = time.perf_counter()
    scope = resolved_scope or authorization_service.resolve_scope(user_id, email=email, workspace_id=workspace_id)
    if trace is not None:
        trace.user_id = scope.user_id
        trace.workspace_id = scope.workspace_id
    if not scope.is_admin and authorization_service.mentions_another_user(query, scope.user_id, scope.user_name):
        retrieval_logger.set_intent("cross_user_denied", "Non-admin search referenced another user")
        raise AuthorizationError("You are not authenticated , to access information")
    hits = retrieval.search(search_query, top_k=top_k, collections=collections, hybrid=hybrid,
                            allowed_ids=scope.embedding_ids, filter_key=scope.cache_key)
    result = {"query": query, "results": [h.to_dict() for h in hits]}
    if expand:
        result["related"] = [h.to_dict() for h in retrieval.expand(
            hits, hops=hops, allowed_ids=scope.embedding_ids)]
    result["timings_ms"] = {"total": round((time.perf_counter() - started) * 1000)}
    return result


def health() -> dict:
    from . import mongo_service

    database_started = time.perf_counter()
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        database_check = {
            "ready": True,
            "latency_ms": round((time.perf_counter() - database_started) * 1000, 2),
        }
    except DatabaseError as exc:
        latency_ms = (time.perf_counter() - database_started) * 1000
        retrieval_logger.log_diagnostic(
            logger, logging.ERROR, "health_check_failed", "django_database",
            "database_unavailable", exc,
        )
        database_check = {"ready": False, "latency_ms": round(latency_ms, 2)}
    retrieval_logger.log_dependency_metric(
        "django_database", "health_check", database_check["latency_ms"],
        "ok" if database_check["ready"] else "error",
    )

    mongo_started = time.perf_counter()
    try:
        mongo_ready = mongo_service.ping()
    except Exception as exc:
        mongo_ready = False
        retrieval_logger.log_diagnostic(
            logger, logging.ERROR, "health_check_failed", "mongodb",
            "database_unavailable", exc,
        )
    mongo_latency = (time.perf_counter() - mongo_started) * 1000
    retrieval_logger.log_dependency_metric(
        "mongodb", "health_check", mongo_latency, "ok" if mongo_ready else "error",
    )

    qdrant_started = time.perf_counter()
    embeddings = 0
    index = {"ready": False}
    try:
        embeddings = embedding_store.count()
        vector_index_status = vector_index.get_index()
        index = {
            "ready": True,
            "vectors": len(vector_index_status.ids),
            "built_at": vector_index_status.built_at,
        }
    except ChatbotError as exc:
        index["code"] = exc.code
    except Exception as exc:
        retrieval_logger.log_diagnostic(
            logger, logging.ERROR, "health_check_failed", "qdrant",
            "vector_store_unavailable", exc,
        )
        index["code"] = "vector_store_unavailable"
    qdrant_latency = (time.perf_counter() - qdrant_started) * 1000
    retrieval_logger.log_dependency_metric(
        "qdrant", "health_check", qdrant_latency,
        "ok" if index["ready"] else "error",
    )

    llm_check = llm_service.health_check()
    info = {
        "mongo": mongo_ready,
        "django_database": database_check,
        "qdrant": {
            "ready": index["ready"],
            "latency_ms": round(qdrant_latency, 2),
            "vectors": embeddings,
        },
        "embedding_model": settings.EMBEDDING_MODEL_ID,
        "llm_model": settings.LLM_MODEL,
        "llm": llm_check,
        "hybrid_search": settings.HYBRID_SEARCH,
        "streaming_enabled": streaming_enabled(),
        "cache": _answer_cache.stats(),
        "cache_metrics": {
            "answers": _answer_cache.stats(),
            "embedding_queries": embedding_service.cache_stats(),
        },
        "index": index,
        "embeddings": embeddings,
    }
    info["status"] = (
        "ok" if mongo_ready and database_check["ready"] and index["ready"] and llm_check["ready"]
        else "degraded"
    )
    return info


def warm_up():
    try:
        embedding_store.ensure_indexes()
    except Exception as exc:
        logger.warning("event=warmup_skipped component=qdrant_index exception_type=%s", type(exc).__name__)
    try:
        query_correction.prepare_vocabulary()
    except Exception as exc:
        logger.warning("event=warmup_skipped component=query_correction exception_type=%s", type(exc).__name__)
    try:
        structured_query.build_catalog()      # first list question is then fast
    except Exception as exc:
        logger.warning("event=warmup_skipped component=structured_catalog exception_type=%s", type(exc).__name__)
    try:
        vector_index.get_index()          # preloads the index; never builds one
    except ChatbotError as exc:
        logger.warning("event=warmup_skipped component=vector_index error_code=%s", exc.code)
    if settings.EMBEDDING_PROVIDER == "local":
        embedding_service.get_model()
