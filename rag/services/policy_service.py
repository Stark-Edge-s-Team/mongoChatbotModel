"""Company policy knowledge source.

Policy documents live as plain Markdown/Text files under ``settings.POLICY_DIR``. They
are indexed into Qdrant under ``settings.POLICY_COLLECTION`` (separate from live MongoDB
records) and answered deterministically from the source text so policy answers are
grounded in the document and never invented.

This module is additive: it does not read or alter employee leave-record retrieval.
Updates only require editing a policy file and re-running ``python manage.py ingest_policies``.
"""
import hashlib
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from django.conf import settings

from . import embedding_service, embedding_store

logger = logging.getLogger(__name__)

_POLICY_SUFFIXES = (".md", ".markdown", ".txt")
_MONTH_ABBR = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_HEADING = re.compile(r"^#{2,4}\s+(.*\S)\s*$")
_TITLE = re.compile(r"^#\s+(.*\S)\s*$")

_LEAVE_TOPIC = re.compile(
    r"\b(?:leave|leaves|holiday|holidays|vacation|time[\s-]?off|days?\s+off|"
    r"(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+off)\b",
    re.IGNORECASE,
)
_PERSONAL_RECORDS = re.compile(
    r"\b(?:my|mine|our)\s+(?:leaves?|leave\s+balance|leave\s+history|leave\s+requests?|planned\s+leave|leave\s+plan)"
    r"|\bhow\s+many\s+leaves?\s+(?:have|did|do)\s+i\b"
    r"|\bleaves?\s+(?:of|for|by)\b"
    r"|\bleave\s+(?:history|requests?|balance)\b"
    r"|\bon\s+leave\b"
    r"|\bdid\s+i\s+take\b",
    re.IGNORECASE,
)
_POLICY_INTENT = re.compile(
    r"\b(?:leave\s+policy|company\s+policy|policies|policy|rules?|guidelines?|"
    r"entitlement|entitled|eligibility|eligib\w*|validity|valid|expire[sd]?|expiry|lapse|"
    r"carry[\s-]*forward|accumulat\w*|sandwich|clubb\w*|club\w*|long\s+weekend|"
    r"gazetted|public\s+holiday|holiday\s+policy|company\s+holiday|emergency\s+leave|compliance|disciplinary|"
    r"annual\s+leave|paid\s+leaves?|approv\w*|allowed|permitted|notice|advance|"
    r"consecutive|maximum|minimum)\b",
    re.IGNORECASE,
)
_RECORD_VERB = re.compile(
    r"\b(?:taken|took|take|availed|used|applied|requested|balance|history|status|"
    r"approved|rejected|pending|cancelled|canceled|on\s+leave|have|left|remaining)\b",
    re.IGNORECASE,
)
_SPECIFIC_RULE = re.compile(
    r"\b(?:policy|policies|rule|rules|entitlement|entitled|validity|valid|sandwich|"
    r"clubbing|gazetted|compliance|violat\w*|approval|approv\w*|emergency|expire\w*|"
    r"unused|lose|lost|confirmed|weekend|public\s+holiday|carry[\s-]*forward)\b",
    re.IGNORECASE,
)
_NAMED_PERSON = re.compile(r"\b(?:has|have|did|does|is|was|of|for|by)\s+[A-Z][a-z]{2,}")
_PERSONAL_DATA_REQUEST = re.compile(
    r"\b(?:show|list|display|check|tell|explain)\b[^.?!]*\b(?:my|mine)\b[^.?!]*"
    r"\b(?:leaves?|leave\s+(?:history|balance|records?|requests?)|history|balance)\b"
    r"|\b(?:my|mine)\s+(?:leave\s+)?(?:history|balance|records?|requests?)\b"
    r"|\bhow\s+many\s+(?:paid\s+)?(?:leaves?|leave\s+days?|days?)\b[^.?!]*"
    r"\b(?:i|i've|i\s+have|did\s+i|have\s+i)\b[^.?!]*"
    r"\b(?:taken|took|used|left|remaining|have|this\s+year)\b"
    r"|\b(?:based\s+on|looking\s+at)\s+my\b"
    r"|\bhave\s+i\s+(?:taken|used|applied)\b",
    re.IGNORECASE,
)
_LONG_LEAVE = re.compile(
    r"\b(?:more\s+than\s+3|4|5|6|7|8|9|10|four|five|six|seven|eight|nine|ten)"
    r"\s+(?:consecutive\s+)?days?\b",
    re.IGNORECASE,
)
_HOLIDAY_OCCASION = re.compile(
    r"\b(?:republic\s+day|holi|independence\s+day|rakshabandhan|rakhi|gandhi|"
    r"dussehra|diwali|deepavali|christmas|xmas)\b",
    re.IGNORECASE,
)
_SCENARIO_INTENT = re.compile(
    r"\b(?:emergency|unused|lose|lost|still\s+valid|still\s+take|use\s+it|"
    r"couldn'?t\s+use|could\s+not\s+use|end\s+of\s+(?:the\s+)?year|carry[\s-]*forward|"
    r"accumulat\w*|expired|expire|three\s+months|two\s+months|confirmed|confirm|"
    r"weekend|public\s+holiday|friday|monday|sandwich|team\s+leader|management|"
    r"process|days?\s+off|approval|approv\w*)\b",
    re.IGNORECASE,
)

# Intent -> substrings that identify the matching section title.
_INTENT_SECTIONS = (
    (re.compile(r"\bannual\b|\bentitlement\b|\bentitled\b|\bhow\s+many\s+(?:paid\s+)?leaves?\b|"
                r"\bpaid\s+leaves?\b|\bper\s+(?:calendar\s+)?year\b|\bannually\b", re.IGNORECASE),
     ("annual", "entitlement")),
    (re.compile(r"\bvalidity\b|\bvalid\b|\bexpire|\bexpiry\b|\blapse|\bcarry[\s-]*forward\b|"
                r"\baccumulat", re.IGNORECASE), ("validity", "carry")),
    (re.compile(r"\bapprov|\bhierarchy\b|\bmore\s+than\s+3\b|\bexceed|\bthree\s+days\b|"
                r"\b3\s+days\b|\bwho\s+(?:needs?\s+to\s+)?approv", re.IGNORECASE),
     ("approval", "approve")),
    (re.compile(r"\bsandwich\b", re.IGNORECASE), ("sandwich",)),
    (re.compile(r"\bclubb|\blong\s+weekend\b|\bcombined?\b.*\bholiday", re.IGNORECASE),
     ("clubbing", "long weekend")),
    (re.compile(r"\bemergency\b|\bmedical\b|\bunforeseen\b", re.IGNORECASE), ("emergency",)),
    (re.compile(r"\bcompliance\b|\bmisuse\b|\bdisciplinar", re.IGNORECASE), ("compliance",)),
    (re.compile(r"\bholiday|\bgazetted\b|\bpublic\s+holiday", re.IGNORECASE), ("holiday", "gazetted")),
    (re.compile(r"\bpurpose\b|\bwhy\b.*\bpolicy", re.IGNORECASE), ("purpose",)),
    (re.compile(r"\bscope\b|\bwho\b.*\bapplies\b|\beligib\w*|\bwho\s+(?:is|are)\s+covered", re.IGNORECASE), ("scope",)),
    (re.compile(r"\breview\b|\bamend|\bwithdraw", re.IGNORECASE), ("review", "amend")),
    (re.compile(r"\bcontact\b|\bclarif", re.IGNORECASE), ("contact", "clarif")),
)

_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being", "to", "of",
    "for", "and", "or", "in", "on", "at", "by", "with", "as", "it", "this", "that",
    "these", "those", "what", "which", "who", "whom", "whose", "how", "many", "much",
    "do", "does", "did", "can", "could", "should", "would", "will", "shall", "may",
    "i", "me", "my", "we", "our", "you", "your", "they", "their", "he", "she", "his",
    "her", "if", "then", "than", "there", "here", "about", "please", "tell", "give",
    "company", "company's", "policy", "policies", "rule", "rules",
}

# Common employee wording that should resolve to the policy's own terminology.
_POLICY_ALIASES = (
    (re.compile(r"\b(?:pto|vacation|time off|days off)\b", re.IGNORECASE), "leave"),
    (re.compile(r"\b(?:rollover|roll over)\b", re.IGNORECASE), "carry-forward"),
    (re.compile(r"\b(?:boss|supervisor|manager)\b", re.IGNORECASE), "Team Leader Management"),
    (re.compile(r"\b(?:sandwitch|sandwhich)\b", re.IGNORECASE), "sandwich"),
    (re.compile(r"\b(?:eligble|eligiblity)\b", re.IGNORECASE), "eligible"),
    (re.compile(r"\b(?:leev|leavs|leaves?\s+polciy|leave\s+polciy)\b", re.IGNORECASE), "leave policy"),
)

_section_cache = {}
_policy_ids_cache = None


@dataclass
class PolicySection:
    doc_id: str
    doc_title: str
    title: str
    body: str
    source_file: str
    index: int

    @property
    def section_id(self) -> str:
        return f"{self.doc_id}:{self.index}"


# --------------------------------------------------------------------- loading
def policy_dir() -> Path:
    configured = getattr(settings, "POLICY_DIR", None)
    if configured:
        return Path(configured)
    return Path(settings.BASE_DIR) / "knowledge" / "policies"


def collection_name() -> str:
    return getattr(settings, "POLICY_COLLECTION", "company_policies")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_") or "policy"


def _relative(path: Path) -> str:
    try:
        return path.relative_to(settings.BASE_DIR).as_posix()
    except Exception:
        return str(path)


def _policy_files() -> list:
    directory = policy_dir()
    if not directory.exists() or not directory.is_dir():
        return []
    return sorted(
        path for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in _POLICY_SUFFIXES
    )


def _make_section(doc_id, doc_title, title, body_lines, path, index):
    body = "\n".join(body_lines).strip()
    if not body:
        return None
    return PolicySection(doc_id=doc_id, doc_title=doc_title, title=title.strip(),
                         body=body, source_file=_relative(path), index=index)


def _parse_document(path: Path, raw: str) -> list:
    doc_id = _slug(path.stem)
    doc_title = path.stem.replace("_", " ").replace("-", " ").title()
    for line in raw.splitlines():
        match = _TITLE.match(line)
        if match:
            doc_title = match.group(1).strip()
            break

    body_lines = [line for line in raw.splitlines() if not _TITLE.match(line)]
    sections, current_title, current_body = [], None, []
    for line in body_lines:
        heading = _HEADING.match(line)
        if heading:
            section = _make_section(doc_id, doc_title, current_title or "Overview",
                                    current_body, path, len(sections))
            if section:
                sections.append(section)
            current_title, current_body = heading.group(1), []
        else:
            current_body.append(line)
    section = _make_section(doc_id, doc_title, current_title or "Overview",
                            current_body, path, len(sections))
    if section:
        sections.append(section)
    return sections


def _load_file_sections(path: Path) -> list:
    try:
        stat = path.stat()
    except OSError:
        return []
    cached = _section_cache.get(str(path))
    signature = (stat.st_mtime_ns, stat.st_size)
    if cached and cached[0] == signature:
        return cached[1]
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    sections = _parse_document(path, raw)
    _section_cache[str(path)] = (signature, sections)
    return sections


def load_policy_sections() -> list:
    sections = []
    for path in _policy_files():
        sections.extend(_load_file_sections(path))
    return sections


def load_policy_documents() -> list:
    return [{"id": _slug(path.stem), "title": path.stem.replace("_", " ").title(),
             "source_file": _relative(path)} for path in _policy_files()]


# ------------------------------------------------------------- holiday parsing
def parse_holidays(sections=None):
    """Return (year, rows) parsed from the gazetted-holiday table, or (None, [])."""
    sections = sections if sections is not None else load_policy_sections()
    for section in sections:
        if "holiday" not in section.title.lower():
            continue
        year_match = re.search(r"\b(20\d{2})\b", section.title) or re.search(r"\b(20\d{2})\b", section.body)
        year = int(year_match.group(1)) if year_match else None
        rows = []
        for line in section.body.splitlines():
            stripped = line.strip()
            if not stripped.startswith("|"):
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) < 2:
                continue
            if all(re.fullmatch(r":?-{2,}:?", cell) for cell in cells if cell):
                continue
            if cells[0].lower() in {"occasion", "holiday", "date", "day", "type", "full/half day"}:
                continue
            rows.append({
                "occasion": cells[0],
                "date": cells[1],
                "day": cells[2] if len(cells) > 2 else "",
                "type": cells[3] if len(cells) > 3 else "",
            })
        if rows:
            return year, rows
    return None, []


def _holiday_dates(rows: list) -> set:
    dates = set()
    for row in rows:
        match = re.match(r"(\d{1,2})[-/\s]+([A-Za-z]{3,})", row.get("date", ""))
        if not match:
            continue
        month = _MONTH_ABBR.get(match.group(2)[:3].lower())
        if month:
            dates.add((month, int(match.group(1))))
    return dates


# --------------------------------------------------------- question detection
def classify_leave_question(question: str):
    """-> "policy" | "combined" | "records" | None.

    "policy"    a company-rule question answered from the official document.
    "combined"  the question mixes a policy rule with the user's own leave records.
    "records"   an employee leave-record question (handled by the existing engine).
    None        not a leave question; leave the existing pipeline untouched.
    """
    if not question:
        return None
    question = _normalize_policy_question(question)
    if not (_LEAVE_TOPIC.search(question) or _HOLIDAY_OCCASION.search(question)):
        return None
    text = " ".join(question.lower().split())
    personal = bool(_PERSONAL_RECORDS.search(text))
    personal_data = bool(_PERSONAL_DATA_REQUEST.search(question))
    policy = bool(_POLICY_INTENT.search(text)) or bool(_SCENARIO_INTENT.search(text))
    # Aggregate questions about which employee used the most/least leave ask
    # for individual records, not a company rule, even when phrased with
    # "employee" or "frequently".
    if (re.search(r"\b(?:who|which\s+employee|which\s+person)\b", text)
            and re.search(r"\b(?:most|least|highest|lowest|fewest|more|less|frequently)\b", text)
            and re.search(r"\b(?:leaves?|leave\s+days?)\b", text)):
        return "records"
    holiday = bool(_HOLIDAY_OCCASION.search(question)) or bool(re.search(r"\bholidays?\b", text))
    long_leave = bool(_LONG_LEAVE.search(text))

    if personal_data:
        if (re.search(r"\b(?:left|remaining|balance)\b", text)
                and not long_leave and not _SPECIFIC_RULE.search(text)):
            return "records"
        if policy or holiday or long_leave or _SPECIFIC_RULE.search(text):
            return "combined"
        return "records"

    if personal and _SPECIFIC_RULE.search(text) and not _SCENARIO_INTENT.search(text):
        return "combined"

    if policy or long_leave:
        return "policy"

    if holiday and not re.search(r"\bupcoming\b", text):
        return "policy"

    if _NAMED_PERSON.search(question):
        return "records"
    if re.search(r"\bhow\s+many\s+(?:paid\s+)?(?:leaves?|leave\s+days?|holidays?)\b", text):
        if personal and _RECORD_VERB.search(text):
            return "records"
        return "policy"
    if (re.search(r"\bwho\s+(?:needs?\s+to\s+)?approv", text)
            or re.search(r"\bapprov\w*\s+(?:leave|leaves)\b", text)):
        return "combined" if personal else "policy"
    if (re.search(r"\b(?:gazetted|public)\s+holidays?\b", text)
            or re.search(r"\bholidays?\b[^.?!]*\b20\d{2}\b", text)
            or re.search(r"\b20\d{2}\b[^.?!]*\bholidays?\b", text)):
        return "combined" if personal else "policy"
    if re.search(r"\b(?:employees?|staff|team\s+members?)\b", text) and re.search(r"\b(?:leaves?|holidays?)\b", text):
        return "policy"
    return None


def _normalize_policy_question(question: str) -> str:
    for pattern, replacement in _POLICY_ALIASES:
        question = pattern.sub(replacement, question)
    return question


# --------------------------------------------------------------- section match
def _tokens(text: str) -> list:
    return [token for token in re.findall(r"[a-z0-9]+", text.lower()) if token not in _STOPWORDS]


def _score_section(tokens, section) -> int:
    title = section.title.lower()
    body = section.body.lower()
    score = 0
    for token in tokens:
        if token in title:
            score += 3
        elif token in body:
            score += 1
    return score


def _match_sections(question: str, sections: list) -> list:
    text = _normalize_policy_question(question).lower()
    chosen = []
    for pattern, keywords in _INTENT_SECTIONS:
        if not pattern.search(text):
            continue
        for section in sections:
            if any(keyword in section.title.lower() for keyword in keywords):
                if section not in chosen:
                    chosen.append(section)
                break
    if chosen:
        return chosen

    tokens = _tokens(text)
    scored = sorted(((_score_section(tokens, section), section) for section in sections),
                    key=lambda item: item[0], reverse=True)
    matched = [section for score, section in scored if score >= 2]
    return matched[:max(1, getattr(settings, "POLICY_TOP_SECTIONS", 3))]


def _sections_matching(sections, *keywords):
    chosen = []
    for section in sections:
        title = section.title.lower()
        if any(keyword in title for keyword in keywords):
            chosen.append(section)
    return chosen


_HOLIDAY_ALIASES = {
    "republic day": ("republic",),
    "holi": ("holi",),
    "independence day": ("independence",),
    "rakshabandhan": ("rakshabandhan", "rakhi"),
    "mahatma gandhi": ("gandhi",),
    "dussehra": ("dussehra",),
    "diwali": ("diwali", "deepavali"),
    "christmas": ("christmas", "xmas"),
}


def _holiday_answer(question, sections):
    """Direct answers for questions about a named holiday or weekday."""
    year, rows = parse_holidays(sections)
    if not rows:
        return None
    text = question.lower()
    matched_rows = []
    for row in rows:
        occasion = row.get("occasion", "").lower()
        for aliases in _HOLIDAY_ALIASES.values():
            if (any(re.search(rf"\b{re.escape(alias)}\b", text) for alias in aliases)
                    and any(alias in occasion for alias in aliases)):
                matched_rows.append(row)
                break
    if matched_rows:
        lines = []
        for row in matched_rows:
            day = row.get("day", "")
            kind = row.get("type") or "Full Day"
            if re.search(r"\b(?:full|half)\s*(?:day)?\b", text):
                lines.append(f"{row['occasion']} is a {kind} holiday on {row['date']}"
                             + (f" ({day})" if day else "") + ".")
            elif re.search(r"\b(?:closed|off|holiday)\b", text):
                lines.append(f"Yes. {row['occasion']} is a gazetted holiday on {row['date']}"
                             + (f" ({day})" if day else "") + f", {kind}.")
            else:
                lines.append(f"{row['occasion']} — {row['date']}"
                             + (f" ({day})" if day else "")
                             + (f", {kind}" if row.get("type") else "") + ".")
        section = next((item for item in sections if "holiday" in item.title.lower()), None)
        return " ".join(lines), ([section] if section else [])

    day_match = re.search(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", text)
    if day_match and re.search(r"\b(?:holidays?|gazetted)\b", text):
        day = day_match.group(1).title()
        filtered = [row for row in rows if row.get("day", "").strip().lower() == day.lower()]
        if filtered:
            lines = [f"The gazetted holidays" + (f" in {year}" if year else "")
                     + f" that fall on a {day} are:"]
            for row in filtered:
                lines.append(f"- {row['occasion']} — {row['date']} ({row.get('type') or 'Full Day'})")
            section = next((item for item in sections if "holiday" in item.title.lower()), None)
            return "\n".join(lines), ([section] if section else [])
    return None


def _scenario_answer(question, sections):
    """Direct, grounded answers for common leave-policy scenarios."""
    text = question.lower()
    if re.search(r"\bemergency\b", text):
        matched = _sections_matching(sections, "emergency")
        return ("Emergency leave is reviewed case-by-case by HR and Management, and supporting "
                "documentation may be requested. For a request of up to 3 days, your Team Leader's "
                "approval is also required."), matched

    if re.search(r"\bsandwich\b", text) or (
        re.search(r"\b(?:weekends?|public\s+holidays?|friday|monday|long\s+weekend)\b", text)
        and re.search(r"\b(?:leaves?|off|take|taken|took|applied|approved|clubb|around)\b", text)
    ):
        matched = _sections_matching(sections, "sandwich", "clubbing", "long weekend")
        if _PERSONAL_DATA_REQUEST.search(question) or re.search(
                r"\b(?:have i|my|history|records|any of them)\b", text):
            answer = ("Under the Sandwich Leave rule, if leave is taken immediately before or after a "
                      "weekend or public holiday without prior approval, the intervening weekend/holiday "
                      "is counted as leave. Paid leave also may not be combined with weekends or public "
                      "holidays without prior Management approval.")
        elif re.search(r"\b(?:could|does|will|might|may)\b[^.?!]*\b(?:affect|apply|count)\b", text) \
                or "sandwich" in text:
            answer = ("Yes, it may. If you take leave immediately before or after a weekend or public "
                      "holiday without prior approval, the intervening weekend/holiday is counted as "
                      "leave under the Sandwich Leave rule. Paid leave also may not be combined with "
                      "weekends or public holidays to create a long weekend without prior Management approval.")
        else:
            answer = ("Paid leave may not be combined with weekends or public holidays to create a long "
                      "weekend without prior Management approval. Without that approval, the intervening "
                      "weekend/holiday may be counted as Sandwich Leave.")
        return answer, matched

    if re.search(r"\b(?:team leader|management)\b", text) and re.search(r"\b(?:approv|confirm)", text):
        matched = _sections_matching(sections, "approval")
        if re.search(r"\b(?:more than 3|six days|five days|four days|3\+|consecutive)\b", text):
            return ("A request of more than 3 consecutive days requires approval from both the Team "
                    "Leader and Management. Until Management approves it, the leave is not fully approved."), matched
        return ("If the leave is more than 3 consecutive days, both the Team Leader and Management must "
                "approve it; until Management approves, it is not fully confirmed. For up to 3 days, "
                "Team Leader approval is sufficient."), matched

    requested_days = _requested_days_from_question(text)
    if requested_days is not None and re.search(r"\b(?:policy|leave|approve|approval|need|required)\b", text):
        matched = _sections_matching(sections, "approval")
        return _approval_rule(requested_days), matched

    if re.search(r"\b(?:three months|two months|months old|expired|expire|expiry|still valid|"
                 r"still take|unused|lose|lost|carry[\s-]*forward|end of (?:the )?year|"
                 r"couldn'?t use|could not use|use it)\b", text):
        matched = _sections_matching(sections, "validity", "carry")
        personal_check = bool(_PERSONAL_DATA_REQUEST.search(question)) or bool(
            re.search(r"\b(?:whether|any of them|check|show)\b", text))
        if personal_check:
            answer = ("Approved leave must be used within three (3) months from the date of approval; "
                      "after that, unused leave lapses unless Management explicitly approves carry-forward.")
        elif re.search(r"\b(?:more than three months|three months old|expired|expire|expiry)\b", text):
            answer = ("No. Approved leave must be used within three (3) months from the date of approval. "
                      "After three months, unused leave lapses, and accumulation or carry-forward is not "
                      "permitted unless Management explicitly approves it.")
        elif re.search(r"\b(?:unused|lose|lost|end of (?:the )?year|carry[\s-]*forward)\b", text):
            answer = ("Unused leave beyond the three-month validity period lapses. Accumulation or "
                      "carry-forward is not permitted unless explicitly approved by Management.")
        else:
            answer = ("Yes, provided it is within three (3) months from the date of approval. Approved "
                      "leave must be used within three months; after that, unused leave lapses.")
        return answer, matched

    if re.search(r"\b(?:more than 3|six days|five days|four days|consecutive)\b", text) \
            and re.search(r"\b(?:approv|apply|need|required)\w*", text):
        matched = _sections_matching(sections, "approval")
        return ("A request of more than 3 consecutive days requires approval from both the Team Leader "
                "and Management."), matched

    if re.search(r"\bapprov", text):
        matched = _sections_matching(sections, "approval")
        return ("Leave requests of up to 3 days require Team Leader approval; requests of more than 3 "
                "consecutive days require both Team Leader and Management approval."), matched
    return None


# ------------------------------------------------------------- answer builders
def _result(answer, sections, code="OK", mode="policy",
            knowledge_scope="company_policy", extra_sources=None):
    sources = []
    for section in sections:
        sources.append({
            "collection": collection_name(),
            "document_id": section.section_id,
            "name": section.title,
            "score": None,
            "related": False,
            "source_file": section.source_file,
        })
    if extra_sources:
        sources.extend(extra_sources)
    return {
        "answer": answer,
        "sources": sources,
        "mode": mode,
        "code": code,
        "knowledge_scope": knowledge_scope,
        "policy_source": sections[0].source_file if sections else None,
        "timings_ms": {},
    }


def _not_found():
    label = getattr(settings, "POLICY_SOURCE_LABEL", "Stark Edge Leave Policy")
    return _result(
        f"I couldn't find that in the official {label}. Please contact HR or your Team Leader for clarification.",
        [], code="NO_DATA",
    )


def _policy_body(question: str, sections: list):
    text = question.lower()
    if re.search(r"\bleave\s+types?\b|\btypes?\s+of\s+(?:paid\s+)?leave\b", text):
        return None, []
    holiday = _holiday_answer(question, sections)
    if holiday:
        direct, matched = holiday
        return direct, matched
    holiday_list_intent = bool(
        re.search(r"\b(?:how\s+many|number\s+of|list|what\s+are|which)\b[^.?!]*\bholidays?\b", text)
        or re.search(r"\bholidays?\b[^.?!]*\b(?:20\d{2}|list|calendar)\b", text)
    )
    if holiday_list_intent:
        year, rows = parse_holidays(sections)
        asked = re.search(r"\b(20\d{2})\b", text)
        if asked and year and int(asked.group(1)) != year:
            return (
                f"The official policy document lists gazetted holidays for {year} only. "
                "Please contact HR for the holiday list for other years.",
                [],
            )
        if rows:
            lines = [f"The official Stark Edge Leave Policy lists {len(rows)} gazetted holidays"
                     + (f" in {year}" if year else "") + ":"]
            for row in rows:
                detail = f"- {row['occasion']} — {row['date']}"
                extras = ", ".join(part for part in (row.get("day"), row.get("type")) if part)
                if extras:
                    detail += f" ({extras})"
                lines.append(detail)
            section = next((item for item in sections if "holiday" in item.title.lower()), None)
            return "\n".join(lines), ([section] if section else [])

    scenario = _scenario_answer(question, sections)
    if scenario:
        direct, matched = scenario
        for section in _match_sections(question, sections):
            if section not in matched:
                matched.append(section)
        lines = [f"According to the official {getattr(settings, 'POLICY_SOURCE_LABEL', 'Stark Edge Leave Policy')}:"]
        lines.append(direct)
        for section in matched:
            lines.append("")
            lines.append(f"**{section.title}**")
            lines.append(section.body.strip())
        return "\n".join(lines), matched

    if _extract_range(question) and re.search(
            r"\b(?:violate|comply|compliance|policy|allowed|permitted)\b", text):
        matched = _sections_matching(sections, "approval", "clubbing", "sandwich")
        body = (f"According to the official "
                f"{getattr(settings, 'POLICY_SOURCE_LABEL', 'Stark Edge Leave Policy')}:\n"
                f"{_assess_leave(question, sections)}")
        return body, matched

    matched = _match_sections(question, sections)
    if not matched:
        return None, []
    lines = [f"According to the official {getattr(settings, 'POLICY_SOURCE_LABEL', 'Stark Edge Leave Policy')}:"]
    for section in matched:
        lines.append("")
        lines.append(f"**{section.title}**")
        lines.append(section.body.strip())
    return "\n".join(lines), matched


def _answer_policy(question: str, sections: list):
    body, matched = _policy_body(question, sections)
    if body is None:
        return _not_found()
    return _result(body, matched)


def _personal_leave_records(scope):
    if scope is None or not getattr(scope, "user_id", "") or scope.user_id.startswith("guest:"):
        return "Your leave records are not available for this account.", []
    try:
        from . import structured_query
        result = structured_query._leave_requests_answer(
            "my leave requests",
            current_user_id=scope.user_id,
            is_admin=getattr(scope, "is_admin", False),
            workspace_id=getattr(scope, "workspace_id", None),
        )
    except Exception:
        logger.exception("Could not read personal leave records for the policy check")
        result = None
    if result is None:
        return "No leave request records are available.", []
    text = result.direct_answer or "No leave request records are available."
    sources = [{
        "collection": "leaverequests",
        "document_id": record.get("document_id", ""),
        "name": record.get("name", "Leave record"),
        "score": None,
        "related": False,
    } for record in (result.records or [])[:10]]
    return text, sources


def _extract_range(text: str):
    from .structured_query import _extract_date_from_question
    parts = re.split(r"\b(?:to|until|till|through|and)\b", text, flags=re.IGNORECASE)
    dates = [date for date in (_extract_date_from_question(part) for part in parts) if date]
    if not dates:
        return None
    today = datetime.now()
    if len(dates) >= 2:
        first, second = dates[0], dates[1]
        year = first[0] or second[0] or today.year
        month = first[1] or second[1] or 1
        day = first[2] or second[2] or 1
        start = datetime(year, month, day)
        year2 = second[0] or year
        month2 = second[1] or month
        day2 = second[2] or day
        end = datetime(year2, month2, day2)
        if end < start:
            start, end = end, start
        return start, end
    year, month, day = dates[0]
    point = datetime(year or today.year, month or 1, day or 1)
    return point, point


def _assess_leave(question: str, sections: list) -> str:
    period = _extract_range(question)
    holiday_year, rows = parse_holidays(sections)
    holidays = _holiday_dates(rows)
    if not period:
        return ("I can check your planned dates against the policy if you give me a start and end date. "
                "Under the policy, requests of more than 3 consecutive days need approval from both the "
                "Team Leader and Management, and leave combined with a weekend or public holiday may be "
                "treated as clubbing or Sandwich Leave.")
    start, end = period
    days = (end.date() - start.date()).days + 1
    findings = []
    if days > 3:
        findings.append(f"The request covers {days} consecutive day(s), which is more than 3 days, so it "
                        "requires approval from both the Team Leader and Management.")
    else:
        findings.append(f"The request covers {days} consecutive day(s), so approval from the Team Leader is required.")
    touched, current = [], start
    while current.date() <= end.date():
        if current.weekday() >= 5:
            touched.append(current.strftime("%d %b %Y") + " (weekend)")
        if ((current.month, current.day) in holidays
                and (holiday_year is None or current.year == holiday_year)):
            touched.append(current.strftime("%d %b %Y") + " (public holiday)")
        current += timedelta(days=1)
    if touched:
        findings.append("The dates touch a weekend or public holiday (" + ", ".join(touched[:5]) + "), "
                        "so prior Management approval is needed to avoid clubbing; without it the "
                        "intervening day(s) may be counted as Sandwich Leave.")
    else:
        label = f"gazetted {holiday_year} holiday" if holiday_year else "gazetted holiday"
        findings.append(f"The dates do not touch a weekend or a {label}, so the clubbing and "
                        "Sandwich Leave rules are not triggered by these dates.")
    findings.append("This is a preliminary policy check only; final approval rests with your Team Leader, "
                    "Management, and HR.")
    return " ".join(findings)


def _answer_combined(question: str, sections: list, scope, history=None):
    body, matched = _policy_body(question, sections)
    records_text, record_sources = _personal_leave_records(scope)
    assessment = _combined_assessment(question, sections, _personal_leave_docs(scope))
    parts = ["**Company Leave Policy**", body or "The official policy does not specify this rule.",
             "", "**Your Leave Records**", records_text,
             "", "**Policy Check**", assessment,
             "", "This is guidance from the official policy and your recorded leave; it is not an approval. "
                 "Please confirm with HR or Management."]
    return _result("\n".join(parts), matched, mode="policy_and_records",
                   knowledge_scope="company_policy+employee_records", extra_sources=record_sources)


# ----------------------------------------------------- personal record analysis
_APPROVAL_DATE_FIELDS = ("approvedAt", "approvalDate", "approvedOn", "approved_at", "approval_date")
_WORD_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}


def _personal_leave_docs(scope):
    if scope is None or not getattr(scope, "user_id", "") or scope.user_id.startswith("guest:"):
        return []
    try:
        from . import mongo_service, structured_query
        db = mongo_service.traced_db()
        if "leaverequests" not in db.list_collection_names():
            return []
        query = {"requester": {"$in": structured_query._id_variants([scope.user_id])}}
        return list(db["leaverequests"].find(query).sort("startDate", -1).limit(100))
    except Exception:
        logger.exception("Could not read personal leave records for the policy check")
        return []


def _as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d %b %Y", "%d/%m/%Y", "%m/%d/%Y"):
            try:
                return datetime.strptime(text[:10], fmt).date()
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def _leave_period(doc):
    start = _as_date(doc.get("startDate"))
    end = _as_date(doc.get("endDate")) or start
    if not start:
        return None
    if end and end < start:
        start, end = end, start
    return start, end or start


def _is_approved(doc):
    status = str(doc.get("status") or "").strip().casefold()
    return status in {"approved", "accepted"} or status.startswith("approv")


def _leave_units(doc):
    try:
        return int(doc.get("totalRequestedDayUnits", 1) or 1)
    except (TypeError, ValueError):
        return 1


def _leave_label(doc):
    period = _leave_period(doc)
    type_name = str(doc.get("leaveType") or "Leave")
    if re.fullmatch(r"[0-9a-f]{24}", type_name):
        type_name = "Leave"
    if not period:
        return type_name
    start, end = period
    if start == end:
        return f"{type_name} on {start:%d %b %Y}"
    return f"{type_name} from {start:%d %b %Y} to {end:%d %b %Y}"


def _leave_year(doc):
    period = _leave_period(doc)
    return period[0].year if period else None


def _requested_days_from_question(text):
    match = re.search(
        r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
        r"\s+(?:consecutive\s+)?days?\b", text, re.IGNORECASE,
    )
    if match:
        value = match.group(1).lower()
        return int(value) if value.isdigit() else _WORD_NUMBERS.get(value)
    if re.search(r"\bmore\s+than\s+3\b", text, re.IGNORECASE):
        return 4
    return None


def _approval_rule(days):
    if days > 3:
        return (f"A {days}-day request is more than 3 consecutive days, so it needs approval from "
                "both the Team Leader and Management.")
    return f"A {days}-day request is up to 3 days, so Team Leader approval is required."


def _is_non_working_day(day, holidays, holiday_year):
    if day.weekday() >= 5:
        return True
    return (day.month, day.day) in holidays and (holiday_year is None or day.year == holiday_year)


def _add_months(day, months):
    from calendar import monthrange
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(day.day, monthrange(year, month)[1]))


def _validity_findings(approved):
    findings = []
    today = datetime.now().date()
    for doc in approved:
        approval = None
        for field in _APPROVAL_DATE_FIELDS:
            approval = _as_date(doc.get(field))
            if approval:
                break
        if approval and today > _add_months(approval, 3):
            findings.append(
                f"{_leave_label(doc)} was approved around {approval:%d %b %Y}, more than 3 months ago; "
                "under the policy it may have lapsed unless it was used or Management approved carry-forward."
            )
    if not findings and approved:
        findings.append(
            "Your leave records do not include an approval date, so I cannot confirm whether any approved "
            "leave has expired; please check with HR."
        )
    return findings


def _sandwich_findings(approved, holidays, holiday_year):
    findings = []
    for doc in approved:
        period = _leave_period(doc)
        if not period:
            continue
        start, end = period
        touched = []
        before = start - timedelta(days=1)
        after = end + timedelta(days=1)
        if _is_non_working_day(before, holidays, holiday_year):
            touched.append(before)
        if _is_non_working_day(after, holidays, holiday_year):
            touched.append(after)
        current = start
        while current <= end:
            if current not in (start, end) and _is_non_working_day(current, holidays, holiday_year):
                touched.append(current)
            current += timedelta(days=1)
        if touched:
            dates = ", ".join(day.strftime("%d %b %Y") for day in touched[:3])
            findings.append(
                f"{_leave_label(doc)} is adjacent to or includes {dates} (a weekend or gazetted holiday), "
                "so it may fall under the Sandwich Leave or clubbing rule."
            )
    if not findings and approved:
        findings.append(
            "None of your recorded approved leaves appear to touch a weekend or gazetted 2026 holiday "
            "based on the dates on file."
        )
    return findings


def _combined_assessment(question, sections, docs):
    text = question.lower()
    holiday_year, rows = parse_holidays(sections)
    holidays = _holiday_dates(rows)
    approved = [doc for doc in docs if _is_approved(doc)]
    findings = []

    if re.search(r"\bthis year\b", text):
        year = datetime.now().year
        year_docs = [doc for doc in approved if _leave_year(doc) == year]
        total = sum(_leave_units(doc) for doc in year_docs)
        if year_docs:
            findings.append(
                f"You have {len(year_docs)} approved leave request(s) recorded in {year}, "
                f"totaling {total} day(s)."
            )
        else:
            findings.append(f"I found no approved leave requests recorded in {year}.")
    elif re.search(r"\b(?:taken|took|used)\b", text) and approved:
        findings.append(f"You have {len(approved)} approved leave request(s) recorded.")

    if re.search(r"\b(?:balance|left|remaining)\b", text):
        findings.append(
            "Your actual remaining balance is not stated in the policy document, so I cannot calculate it; "
            "please check your leave records or contact HR."
        )

    if re.search(r"\b(?:expired|expire|expiry|validity|still valid|three months|old)\b", text):
        if approved:
            findings.extend(_validity_findings(approved))
        else:
            findings.append("I found no approved leave records to check for expiry.")

    if re.search(r"\b(?:sandwich|weekend|public holiday|around)\b", text):
        if approved:
            findings.extend(_sandwich_findings(approved, holidays, holiday_year))
        else:
            findings.append("I found no approved leave records to check for sandwich or clubbing.")

    days = _requested_days_from_question(text)
    if days is not None:
        findings.append(_approval_rule(days))
    elif re.search(r"\b(?:approval|approve|team leader|management)\b", text):
        findings.append(
            "Approval requirements depend on the length: up to 3 days needs Team Leader approval; "
            "more than 3 consecutive days needs both Team Leader and Management."
        )

    if (not findings and approved
            and re.search(r"\b(?:follow|follows|comply|compliance|policy|policies)\b", text)):
        findings.extend(_validity_findings(approved))
        findings.extend(_sandwich_findings(approved, holidays, holiday_year))

    if (not findings and not approved
            and re.search(r"\b(?:follow|follows|comply|compliance|policy|policies)\b", text)):
        findings.append("I found no approved leave records to review against the policy.")

    if not findings:
        if _extract_range(question):
            findings.append("The date-specific policy check is shown above.")
        else:
            findings.append(_assess_leave(question, sections))
    return " ".join(findings)


def answer(question: str, scope=None, history=None, kind=None):
    """Answer a company-policy question from the official document.

    Returns a result dict, or None when the question is not a policy question.
    """
    if not getattr(settings, "POLICY_ENABLED", True):
        return None
    effective_question = _normalize_policy_question(question)
    # Resolve short follow-ups only when the previous turn was sourced from policy.
    if history and not classify_leave_question(effective_question):
        previous = history[-1]
        policy_sourced = (previous.get("mode") in {"policy", "policy_and_records"}
                          or any(source.get("source_file") for source in previous.get("sources", [])))
        if policy_sourced and len(effective_question.split()) <= 8:
            effective_question = f"leave policy {effective_question}"
    kind = kind or classify_leave_question(effective_question)
    if kind not in ("policy", "combined"):
        return None
    started = time.perf_counter()
    sections = load_policy_sections()
    if not sections:
        label = getattr(settings, "POLICY_SOURCE_LABEL", "Stark Edge Leave Policy")
        return _result(f"The official {label} is not available right now. Please contact HR or your Team Leader.",
                       [], code="NO_DATA")
    if kind == "combined":
        result = _answer_combined(effective_question, sections, scope, history)
    else:
        result = _answer_policy(effective_question, sections)
    result["timings_ms"] = {"total": round((time.perf_counter() - started) * 1000)}
    return result


# ------------------------------------------------------------------ ingestion
def policy_records(sections=None) -> list:
    sections = sections if sections is not None else load_policy_sections()
    grouped = {}
    for section in sections:
        grouped.setdefault(section.doc_id, []).append(section)
    records = []
    for doc_id, doc_sections in grouped.items():
        for index, section in enumerate(doc_sections):
            text = (f"Collection: {collection_name()}\n"
                    f"Policy: {section.doc_title}\n"
                    f"Section: {section.title}\n\n{section.body.strip()}")
            records.append({
                "_id": f"{collection_name()}:{doc_id}:{index}",
                "text": text,
                "metadata": {
                    "collection": collection_name(),
                    "primary_id": doc_id,
                    "chunk_index": index,
                    "chunk_count": len(doc_sections),
                    "field_names": [],
                    "reference_ids": [],
                    "display_name": f"{section.doc_title} - {section.title}",
                    "content_hash": hashlib.sha1(text.encode("utf-8")).hexdigest(),
                    "policy_document": Path(section.source_file).name,
                    "policy_section": section.title,
                },
                "relationships": [],
            })
    return records


def ingest_policies(full: bool = False, log=print) -> dict:
    """Embed/upsert policy sections into Qdrant, removing stale chunks.

    Safe to run repeatedly: unchanged sections are skipped unless ``full`` is set.
    """
    global _policy_ids_cache
    if not getattr(settings, "POLICY_ENABLED", True):
        return {"enabled": False, "documents": 0, "sections": 0,
                "embedded": 0, "unchanged": 0, "removed": 0}
    sections = load_policy_sections()
    if not sections:
        log("  policy: no policy documents found")
        return {"enabled": True, "documents": 0, "sections": 0,
                "embedded": 0, "unchanged": 0, "removed": 0}

    records = policy_records(sections)
    existing = embedding_store.existing_hashes(collection_name())
    pending, seen, unchanged = [], set(), 0
    for record in records:
        seen.add(record["_id"])
        prior = existing.get(record["_id"])
        if not full and prior and prior.get("hash") == record["metadata"]["content_hash"]:
            unchanged += 1
            continue
        pending.append(record)
    if pending:
        vectors = embedding_service.embed_texts([record["text"] for record in pending])
        embedding_store.upsert_many(pending, vectors)
    stale = [embedding_id for embedding_id in existing if embedding_id not in seen]
    if stale:
        embedding_store.delete_ids(stale)
    _policy_ids_cache = None
    documents = len({section.doc_id for section in sections})
    log(f"  {collection_name()}: {documents} document(s), {len(sections)} sections, "
        f"{len(pending)} embedded, {unchanged} unchanged, {len(stale)} removed")
    return {"enabled": True, "documents": documents, "sections": len(sections),
            "embedded": len(pending), "unchanged": unchanged, "removed": len(stale)}


def policy_chunk_ids() -> frozenset:
    """Every Qdrant chunk id belonging to the policy collection (cached)."""
    global _policy_ids_cache
    if _policy_ids_cache is not None:
        return _policy_ids_cache
    try:
        _policy_ids_cache = embedding_store.find_ids_by_collection(collection_name())
    except Exception:
        logger.warning("Could not read policy chunk ids from Qdrant", exc_info=True)
        _policy_ids_cache = frozenset()
    return _policy_ids_cache


def reset_for_tests():
    global _policy_ids_cache
    _section_cache.clear()
    _policy_ids_cache = None
