"""General-purpose deterministic NLU layer (no DB, no LLM, no network).

Pipeline: raw -> normalize (unicode, informal abbreviations, repeated chars,
missing spaces, leading greeting) -> spelling correction (corpus vocab +
built-in lexicon, name/entity preserving) -> semantic canonicalization
(paraphrase -> phrases existing structured detectors recognise, plus bounded
retrieval synonym expansion) -> intent classification -> entity extraction
-> context/follow-up resolution -> ambiguity detection.

Output is a :class:`ParsedQuery`.  The LLM is never called here; ``needs_llm``
flags questions the deterministic layer could not confidently interpret so
callers can fall back to the existing semantic-RAG/LLM path.  Permissions and
data access are untouched: this module only rewrites the question text.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Lexicon: common English + this app's domain.  Words here are never altered.
# --------------------------------------------------------------------------
_COMMON = """
a about above across after again all almost alone along already also although always am an and
another any anyone anything around as ask asked at attend available away be because been before
begin between both but by call can cannot could did do does doing done down each early employee
employees every explain find first for from get give given go going gone got have has had he
hello her here hi his how however i if in incomplete include information is it its just know last
latest leave leaves list many may me mean member members mine more most much must my name need
never new next no not now number of off on once only or other our out over own person please
project projects put question record records same say see several should show since so some
something still such take tell than that the their them then there these they this those though
time to today together too top total under until up upon us use used user users very want was
way we week well were what when where which while who whom whose why will with within without
work worked working works would year years yesterday tomorrow week weeks month months quarter
quarters day days today tonight morning afternoon evening hello hey greetings namaste hola
thanks thank welcome bye goodbye please kindly sir madam team folks people someone somebody
anybody everyone everybody else also too as well really actually basically just simply kindly
"""
_DOMAIN = """
attendance absent absence present presence late punctual punctuality wfh
checkin checkout punch punched office hours hour hrs minutes minute logged logging timesheet
timesheets timelog worklog billable spent duration entries entry tasks task cards card boards
board projects project subtasks subtask lists list columns column stages stage departments
department users user employees employee members member staff teams team workspaces workspace
companies company organizations organisation organization roles role leaves leave vacation
holiday holidays accrual credited credit allowance balance balance entitlement quota policy
policies requests request pending approval approved rejected cancelled canceled status state
progress planning blocked completed complete completed unfinished uncompleted incomplete
inprogress in progress done finished open overdue priority high medium low urgent assigned
assignees assignee contributors contributor managers manager owners owner created updated
deadline estimate estimation estimates tracked tracking spent duration billable sales leads
lead deals deal announcements announcement notices milestones milestone deliverables payments
comments comment attachments attachment notifications notification profiles profile accounts
account email emails contact contacts designation title titles joining joined tenure salary
pays payroll onboarding onboarding records documents document files file reports report
dashboard analytics summary overview performance performances productivity utilization
utilisation workload capacity availability available unavailable on leave absent present halfday
shortleave fullleave holidays festivals sick casual earned privilege maternity paternity
overtime extras extra shift shifts schedule schedules roster rosters meetings meeting zoom
google gsheet sheets docs drive slack teams whatsapp integration integrations seo hr it
engineer engineers developer developers designer designers tester testers analyst analysts
support operations finance marketing sales client clients customer customers vendor vendors
"""
_MORE_WORDS = """
compare contrast versus difference differences summarize summary recap recommend suggest suggests
explain why because calculate compute total sum average mean count counts counting list lists show
display enumerate give gives get gets find finds tell tells name names highest lowest maximum
minimum largest smallest longest shortest greatest least most more less fewer fewest earliest
latest best worst bigger smaller longer shorter higher lower greater top bottom first second
third last recent recently currently still yet already never always often present absent working
worked works working put puts putting finish finishes finished complete completes completed
pending assign assigned assigns role roles department departments manager managers details detail
information status progress overview report reports analytics performance productivity workload
breakdown grouped sorted sort filter filters search find look looking check checks verify confirm
provide provides provided providing owned owns owning owner needs wanted wants owns owning generate generates generated generating
retrieve retrieves retrieved fetch fetches fetched display displays displayed identify identifies
identified allocate allocated allocating allocation allocations responsibilities responsibility
workload workloads handling handles handled belonging belongs belong mentioned mentions mention
listed responsible regardless either primary secondary associated overall across every currently
present presents present presentee allocated under name names including deadline deadlines
current currents ongoing underway assigned assigns assigning list lists listing show shows showing
""".split()
_MONTHS = ("january jan february feb march mar april apr may june jun july jul august aug "
           "september sep sept october oct november nov december dec").split()
_STATUS_WORDS = """
pending incomplete uncompleted unfinished progress progress done completed complete finished
closed blocked open overdue planned planning todo started progress ongoing underway wrapped
""".split()
_LEXICON_FREQ = {}
for _w in _COMMON.split():
    _LEXICON_FREQ[_w] = 30
for _w in _DOMAIN.split():
    _LEXICON_FREQ[_w] = 60
for _w in _MORE_WORDS:
    _LEXICON_FREQ[_w] = max(_LEXICON_FREQ.get(_w, 0), 45)
# General-world vocabulary: recognised as-is (and flagged out-of-scope by
# intent rules) instead of being spelling-"corrected" into domain words.
for _w in ("weather forecast temperature raining sunny cloudy rain snow stock stocks share "
           "shares price prices market markets news sports sport score scores goal goals movie "
           "movies music song songs book books recipe recipes flight flights hotel hotels "
           "crypto bitcoin lottery horoscope headlines headline").split():
    _LEXICON_FREQ[_w] = max(_LEXICON_FREQ.get(_w, 0), 40)
for _w in _MONTHS:
    _LEXICON_FREQ[_w] = 40
_LEXICON = set(_LEXICON_FREQ)
# Negation-bearing status words must never be "corrected" down to their root.
_NEG_PREFIXES = ("un", "in", "non", "not")
_PROTECTED = set(_LEXICON_FREQ) | {
    "uncompleted", "uncomplete", "incomplete", "unfinished", "inprogress",
    "notcompleted", "notcomplete", "halfday", "shopease", "google", "whatsapp",
    "sabse", "jyada", "zyada", "kitna", "kitne", "kitni", "ghante", "ghanta",
    "batao", "dikhao", "kaun", "kiska", "kiske", "kisne", "adhiktam", "nyuntam",
}
# Greeting words get a frequency edge so "helo" resolves to hello, not help.
_LEXICON_FREQ["hello"] = 120
_LEXICON_FREQ["help"] = 40

_INFORMAL = {
    "plz": "please", "pls": "please", "plzz": "please", "thx": "thanks",
    "thanx": "thanks", "u": "you", "ur": "your", "abt": "about",
    "coz": "because", "cuz": "because", "wat": "what", "wats": "what is",
    "hru": "how are you", "gonna": "going to", "wanna": "want to",
    "gimme": "give me", "dept": "department", "proj": "project",
    "mgr": "manager", "emp": "employee", "hr": "hours",
    "info": "information", "skipped": "skipped",
}
_INFORMAL.pop("skipped")
# Short (<=4) unambiguous corrections, incl. transpositions.
_SHORT_FIXES = {
    "wht": "what", "wat": "what", "hwo": "who", "hw": "how", "aho": "who",
    "sho": "show", "lst": "list", "taks": "tasks", "wrok": "work",
    "lev": "leave", "leav": "leave", "tme": "time", "da": "day",
    "hii": "hi", "heyy": "hey", "hiii": "hi", "helllo": "hello",
}
_TOKEN = re.compile(r"[A-Za-z][A-Za-z'-]*")
_MASKED = re.compile(r"(?<!\w)([A-Za-z0-9][A-Za-z0-9*#?•]{2,})(?!\w)")
_REPEAT_RUN = re.compile(r"(.)\1{2,}")
_GREETING_STRIP = re.compile(
    r"^(?:hello|hi|hey|hiya|greetings|namaste|good\s+(?:morning|afternoon|evening))\b"
    r"(?:\s+(?:there|bot|chatbot|team|friend|everyone|all))?[\s,!:\.\-]*", re.IGNORECASE)


def _soundex(word: str) -> str:
    codes = {**dict.fromkeys("bfpv", "1"), **dict.fromkeys("cgjkqsxz", "2"),
             **dict.fromkeys("dt", "3"), "l": "4", **dict.fromkeys("mn", "5"), "r": "6"}
    if not word:
        return ""
    out = [word[0].upper()]
    prev = codes.get(word[0].lower(), "")
    for ch in word[1:].lower():
        c = codes.get(ch, "")
        if c and c != prev:
            out.append(c)
        if ch not in "aeiouy":
            prev = c
        if len(out) == 4:
            break
    return "".join(out).ljust(4, "0")[:4]


def _dl_distance(left: str, right: str, limit: int):
    """Damerau-Levenshtein distance up to ``limit`` (transposition = 1 edit)."""
    if abs(len(left) - len(right)) > limit:
        return None
    prev_prev = None
    prev = list(range(len(right) + 1))
    for i, lc in enumerate(left, 1):
        cur = [i]
        for j, rc in enumerate(right, 1):
            val = min(cur[-1] + 1, prev[j] + 1, prev[j - 1] + (lc != rc))
            if prev_prev is not None and i > 1 and j > 1 and left[i - 1] == right[j - 2] and left[i - 2] == right[j - 1]:
                val = min(val, prev_prev[j - 2] + 1)
            cur.append(val)
        prev_prev, prev = prev, cur
    return prev[-1] if prev[-1] <= limit else None


# --------------------------------------------------------------------------
# Stage 1+2: normalization and spelling
# --------------------------------------------------------------------------

def _collapse_repeats(token: str, vocab: set) -> str:
    if not _REPEAT_RUN.search(token):
        return token

    import itertools
    runs = [(m.start(), m.end(), m.group(1)) for m in _REPEAT_RUN.finditer(token)]
    lower = token.lower()
    variants = []
    for combo in itertools.product((1, 2), repeat=len(runs)):
        out, pos = [], 0
        for (start, end, ch), keep in zip(runs, combo):
            out.append(lower[pos:start])
            out.append(ch * keep)
            pos = end
        out.append(lower[pos:])
        variants.append("".join(out))
    in_vocab = [v for v in variants if v in vocab]
    # product order puts the all-singles variant first: prefer it when in vocab.
    fixed = in_vocab[0] if in_vocab else variants[0]
    return fixed.capitalize() if token[:1].isupper() else fixed


def _split_glued(token: str, vocab: set):
    """Split a missing-space token into lexicon words via DP, or return None."""
    word = token.lower()
    if len(word) < 8 or len(word) > 42 or word in vocab:
        return None
    n = len(word)
    best = [None] * (n + 1)
    best[0] = []
    for i in range(n):
        if best[i] is None:
            continue
        for j in range(i + 2, min(n, i + 12) + 1):
            piece = word[i:j]
            if piece in vocab or piece in _INFORMAL:
                cand = best[i] + [_INFORMAL.get(piece, piece)]
                if best[j] is None or len(cand) < len(best[j]):
                    best[j] = cand
    parts = best[n]
    if parts and len(parts) >= 2:
        return parts
    return None


def _best_spelling(word: str, freq: Counter, by_len, by_prefix, by_sound, context: str = ""):
    limit = 2 if len(word) >= 7 else 1
    pools = [by_prefix.get(word[:2], ()), by_sound.get(_soundex(word), ()),
             [c for size in range(len(word) - limit, len(word) + limit + 1) for c in by_len.get(size, ())]]
    candidates, seen = [], set()
    for pool in pools:
        for cand in pool:
            if cand in seen or cand == word:
                continue
            seen.add(cand)
            # Never strip a negation prefix down to the positive root.
            if any(word.startswith(p) and cand == word[len(p):] for p in _NEG_PREFIXES):
                continue
            dist = _dl_distance(word, cand, limit)
            if dist is not None:
                # Distance-2 rewrites of OOV words are how real words get
                # corrupted (weather->either): require a shared prefix or
                # phonetic code for those, never length-bucket matches alone.
                if dist == 2 and cand[:2] != word[:2] and _soundex(cand) != _soundex(word):
                    continue
                candidates.append((dist, cand))
        if candidates and min(d for d, _ in candidates) == 1 and len(word) < 7:
            break
    if not candidates:
        return None
    nearest = min(d for d, _ in candidates)
    best = [c for d, c in candidates if d == nearest]
    if len(best) == 1:
        return best[0]
    # A candidate that has the typo as a prefix ("statu"->status, "workd"->worked)
    # is a missing-suffix typo, not a substitution: prefer it over same-distance rivals.
    prefixed = [c for c in best if c.startswith(word)]
    if len(prefixed) == 1:
        return prefixed[0]
    ranked = sorted(((freq.get(c, 0), c) for c in best), reverse=True)
    if ranked[0][0] >= max(3, ranked[1][0] * 2):
        return ranked[0][1]
    # Morphological tie (work/worked/works): let tense context decide.
    if re.search(r"\b(last|yesterday|ago|previous|did|was|were)\b", context, re.I):
        past = [c for c in best if c.endswith("ed")]
        if len(past) == 1:
            return past[0]
    return None


def _is_proper_name(token: str, index: int) -> bool:
    """Capitalized non-initial, camelCase and acronym tokens are names: keep them."""
    if len(token) > 1 and token.isupper():
        return True  # acronym, e.g. HR, SEO
    if any(c.isupper() for c in token[1:]):
        return True  # camelCase project/entity names, e.g. ShopEase
    if token[:1].isupper() and index > 0:
        return token.lower().rstrip("'s") not in _LEXICON
    return False


_INDEX_CACHE: dict = {}


def _spelling_index(extra_vocab):
    """(freq, by_len, by_prefix, by_sound), cached per extra-vocab identity."""
    key = id(extra_vocab) if extra_vocab is not None else None
    hit = _INDEX_CACHE.get(key)
    if hit is not None and (key is None or hit[4] is extra_vocab):
        return hit[0], hit[1], hit[2], hit[3]
    freq = Counter(_LEXICON_FREQ)
    if extra_vocab:
        for w, c in (extra_vocab.items() if hasattr(extra_vocab, "items") else [(w, 50) for w in extra_vocab]):
            freq[str(w).lower()] = max(freq.get(str(w).lower(), 0), int(c) if isinstance(c, (int, float)) else 50)
    vocab = set(freq) | _PROTECTED
    by_len, by_prefix, by_sound = defaultdict(list), defaultdict(list), defaultdict(list)
    for w in vocab:
        if len(w) >= 3:
            by_len[len(w)].append(w)
            by_prefix[w[:2]].append(w)
            by_sound[_soundex(w)].append(w)
    if len(_INDEX_CACHE) > 4:
        _INDEX_CACHE.pop(next(iter(_INDEX_CACHE)))
    _INDEX_CACHE[key] = (freq, dict(by_len), dict(by_prefix), dict(by_sound), extra_vocab)
    return freq, _INDEX_CACHE[key][1], _INDEX_CACHE[key][2], _INDEX_CACHE[key][3]


def correct_spelling(text: str, extra_vocab=None) -> tuple[str, dict]:
    """Spelling-correct using corpus vocab (optional) + built-in lexicon.

    Preserves proper names, camelCase project names, acronyms and correctly
    spelled words.  Returns ``(corrected_text, {original_lower: replacement})``.
    """
    freq, by_len, by_prefix, by_sound = _spelling_index(extra_vocab)
    vocab = set(freq) | _PROTECTED
    corrections = {}

    # Masked fragments like "log***d" -> corpus/lexicon completions.
    def repair_mask(m):
        token = m.group(1)
        if not re.search(r"[*#?•]", token):
            return token
        pieces = re.split(r"[*#?•]+", token.lower())
        visible = "".join(pieces)
        if len(visible) < 2 or (len(pieces) == 2 and pieces[1] == "" and "*" not in token and "#" not in token):
            return token
        matches = [w for w in vocab if w.startswith(pieces[0]) and w.endswith(pieces[-1]) and len(w) >= len(visible)]
        if not matches:
            return token
        matches.sort(key=lambda w: (-freq.get(w, 0), w))
        return " ".join(matches[:3])

    text = _MASKED.sub(repair_mask, text)

    def repair(m, idx=[0]):
        original = m.group(0)
        i = idx[0]
        idx[0] += 1
        word = original.lower()
        base = word[:-2] if word.endswith("'s") else word
        suffix = "'s" if word.endswith("'s") else ""
        if _is_proper_name(original.rstrip("'s"), i):
            return original
        if base in _INFORMAL:
            out = _INFORMAL[base]
            corrections[word] = out + suffix
            return (out.capitalize() if original[:1].isupper() else out) + suffix
        if len(base) >= 3 and _REPEAT_RUN.search(base):
            collapsed = _collapse_repeats(base, vocab)
            if collapsed != base and collapsed in vocab:
                corrections[word] = collapsed + suffix
                return (collapsed.capitalize() if original[:1].isupper() else collapsed) + suffix
        if base in vocab:
            return original
        if len(base) <= 4 and base in _SHORT_FIXES:
            fixed = _SHORT_FIXES[base]
            corrections[word] = fixed + suffix
            return (fixed.capitalize() if original[:1].isupper() else fixed) + suffix
        if len(base) < 4:
            return original
        parts = _split_glued(base, vocab)
        if parts:
            joined = " ".join(parts)
            corrections[word] = joined + suffix
            return joined + suffix
        fixed = _best_spelling(base, freq, by_len, by_prefix, by_sound,
                               context=text[max(0, m.start() - 40):m.end() + 40])
        if not fixed:
            return original
        corrections[word] = fixed + suffix
        return (fixed.capitalize() if original[:1].isupper() else fixed) + suffix

    return _TOKEN.sub(repair, text), corrections


def normalize_text(text: str) -> str:
    """Unicode cleanup + informal abbreviations + leading-greeting strip."""
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"[\u200b-\u200d\ufeff]", "", text)
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')

    def hr_repl(m):
        window = text[max(0, m.start() - 30):m.end() + 30].lower()
        if re.search(r"\b(employees?|department|team|staff|people|headcount)\b", window):
            return "HR"
        return "hours" if re.search(r"\b(work|worked|logging|logged)\b", window) else "HR"

    # "hrs" is kept verbatim: structured detectors have hrs-specific patterns.
    text = re.sub(r"\bhr\b", hr_repl, text, flags=re.IGNORECASE)
    stripped = _GREETING_STRIP.sub("", text.strip())
    if stripped and stripped != text.strip() and _TOKEN.search(stripped):
        text = stripped
    return " ".join(text.split())


# --------------------------------------------------------------------------
# Stage 3: semantic canonicalization & retrieval expansion
# --------------------------------------------------------------------------
# Paraphrase -> canonical phrase understood by structured_query detectors.
_CANONICAL_RULES = [
    # "putting in / puts in the most hours" -> "worked the most"
    (re.compile(r"\b(?:putting|puts|put)\s+in\b(?=\s+(?:the\s+)?(?:most|least|maximum|minimum))", re.I), "worked"),
    # hasn't finished/done yet -> pending uncompleted
    (re.compile(r"\b(?:hasn'?t|haven'?t|has\s+not|have\s+not|didn'?t|not)\s+(?:yet\s+)?(?:finished|completed|done)\b", re.I), "pending uncompleted"),
    (re.compile(r"\bnot\s+(?:finished|completed|done)\b", re.I), "pending uncompleted"),
    (re.compile(r"\bstill\s+(?:pending|open|unfinished|incomplete)\b", re.I), "pending uncompleted"),
    (re.compile(r"\bwho\s+else\b", re.I), "who"),
    # "complete work/task list/overview" = ALL of them, not the completed-status filter.
    (re.compile(r"\bcomplete\b(?=\s+(?:work|overview|list|allocation|report|details?|task\s+list)\b)", re.I), "all"),
    # Ownership phrasing for assignment questions.
    (re.compile(r"\b(tasks?|cards?|work(?:\s+items?)?)\s+owned\s+by\b", re.I), r"\1 assigned to"),
    # "details of all tasks assigned to X" is a task-list request, not a person profile.
    (re.compile(r"\bdetails?\s+of\s+(all\s+)?(tasks?|cards?|work\s+items?|assigned\s+work)\b", re.I), r"\2"),
    # "needs to complete/finish" = incomplete work still to do.
    (re.compile(r"\bneeds?\s+to\s+(?:complete|finish)\b", re.I), "incomplete tasks"),
    # Display/scope clauses are not entity filters: records already carry
    # project/status/deadline fields, and "names"/"workspaces" otherwise get
    # mistaken for a project/workspace name by structured extraction.
    (re.compile(r"\bwith\s+(?:their|the)\s+project\s+names?\b", re.I), ""),
    (re.compile(r",?\s*including\s+(?:deadlines?\s+and\s+)?(?:their\s+)?project\s+names?\b", re.I), ""),
    (re.compile(r"\bacross\s+(?:all\s+)?(?:accessible\s+|available\s+)?workspaces?\b", re.I), ""),
    (re.compile(r"\bacross\s+every\s+project\b", re.I), ""),
    # Possessive/assigned "work" in a task-list question means tasks.
    (re.compile(r"'s\s+work\b", re.I), "'s tasks"),
    (re.compile(r"\bassigned\s+work\b", re.I), "assigned tasks"),
]

# Concept -> extra retrieval terms (appended, bounded; never replaces text).
_SYNONYM_GROUPS = [
    (r"\b(tasks?|tickets?|cards?|to[\s-]?dos?|assignments?)\b", "task card ticket"),
    (r"\b(employees?|staff|folks|teammates?|members?|people|personnel)\b", "employee user member"),
    (r"\b(off|day\s+off|away|out\s+today)\b", "leave absent"),
    (r"\b(vacation|holiday|time\s+off)\b", "leave holiday"),
    (r"\b(projects?|boards?)\b", "project board"),
    (r"\b(departments?|dept)\b", "department"),
    (r"\b(hours?|hrs|time\s+logged|logged\s+time)\b", "logged time hours worked"),
    (r"\b(who|name|names)\b.*\b(employees?|team|members?)\b", "employee user"),
    (r"\b(absent|absence)\b", "attendance absent"),
    (r"\b(unfinished|incomplete|uncompleted|pending)\b", "pending incomplete uncompleted"),
    (r"\b(done|finished|completed)\b", "completed done"),
]
_SYNONYM_RES = [(re.compile(p, re.I), extra) for p, extra in _SYNONYM_GROUPS]


def canonicalize(text: str) -> str:
    out = text
    for pattern, repl in _CANONICAL_RULES:
        out = pattern.sub(repl, out)
    # Front an incomplete-status filter ("tasks assigned to X that are
    # currently incomplete" -> "incomplete tasks assigned to X"): trailing
    # status clauses break downstream person-name extraction.
    if (re.search(r"\b(incomplete|uncompleted|unfinished)\b", out, re.I)
            and not re.search(r"\b(completed|done|finished)\b", out, re.I)):
        out = re.sub(r"\b(tasks?|cards?)\s+((?:assigned|allocated)\s+to\b)",
                     r"incomplete \1 \2", out, count=1, flags=re.I)
        out = re.sub(r"\s+that\s+are\s+currently\s+(?:incomplete|uncompleted|unfinished)\b", "", out, flags=re.I)
    out = re.sub(r"\s+([?.!,])", r"\1", out)
    return " ".join(out.split())


def retrieval_expansion(text: str) -> str:
    low = text.lower()
    adds = []
    for pattern, extra in _SYNONYM_RES:
        if pattern.search(text) and extra not in adds:
            adds.append(extra)
    return " ".join(adds)


# --------------------------------------------------------------------------
# Stage 5: entities
# --------------------------------------------------------------------------
_PERIOD_RE = re.compile(
    r"\b(?:this|last|previous|prev|past|next|upcoming|current)\s+(?:week|month|quarter|semester|year|half[\s-]?year)\b"
    r"|\b(?:today|yesterday|tomorrow|tonight)\b"
    r"|\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?:\s+\d{4})?\b"
    r"|\b\d{4}\b", re.IGNORECASE)
_STATUS_RES = [
    (re.compile(r"\b(uncompleted|unfinished|incomplete|not\s+completed|pending|still\s+open|open\s+tasks?|haven'?t|hasn'?t|not\s+(?:finished|done))\b.*\btasks?\b|\btasks?\b.*\b(pending|uncompleted|unfinished|incomplete)\b|\b(uncompleted|unfinished|incomplete)\b", re.I), "pending"),
    (re.compile(r"\b(in\s+progress|inprogress|ongoing|underway|currently\s+(?:working|doing))\b", re.I), "in-progress"),
    (re.compile(r"\b(completed|complete|done|finished|closed|wrapped\s+up)\b", re.I), "done"),
    (re.compile(r"\b(blocked|stuck)\b", re.I), "blocked"),
    (re.compile(r"\b(planning|not\s+started|to\s+do)\b", re.I), "planning"),
]
_SUPERLATIVES = {"most": "max", "highest": "max", "maximum": "max", "max": "max", "largest": "max",
                 "longest": "max", "biggest": "max", "best": "max", "top": "max",
                 "least": "min", "lowest": "min", "minimum": "min", "min": "min", "smallest": "min",
                 "shortest": "min", "fewest": "min", "worst": "min", "bottom": "min"}
_DEFAULT_ALIASES = {
    "project": "boards", "projects": "boards", "board": "boards", "boards": "boards",
    "task": "cards", "tasks": "cards", "card": "cards", "cards": "cards",
    "employee": "users", "employees": "users", "member": "users", "members": "users",
    "user": "users", "users": "users", "staff": "users", "people": "users",
    "department": "departments", "departments": "departments",
    "workspace": "workspaces", "workspaces": "workspaces", "company": "workspaces",
    "team": "teams", "teams": "teams", "leave": "leaverequests", "leaves": "leaverequests",
    "vacation": "cards", "attendance": "attendancedays", "absence": "attendancedays",
    "present": "attendancedays", "absent": "attendancedays", "timesheet": "cards",
    "loggedtime": "cards", "hours": "cards", "announcement": "announcements",
    "milestone": "milestones", "holiday": "holidays",
}


def extract_entities(text: str, aliases=None) -> dict:
    aliases = aliases or _DEFAULT_ALIASES
    periods = [{"text": m.group(0), "kind": "span"} for m in _PERIOD_RE.finditer(text)]
    statuses = []
    for pattern, value in _STATUS_RES:
        if pattern.search(text) and value not in statuses:
            statuses.append(value)
    if re.search(r"\b(?:hasn'?t|haven'?t|has\s+not|have\s+not)\b[^.]{0,40}\b(?:finished|finish|completed|done)\b", text, re.I):
        if "pending" not in statuses:
            statuses.insert(0, "pending")
    collections = []
    for token in re.findall(r"[a-z]+", text.lower()):
        target = aliases.get(token)
        if target and target not in collections:
            collections.append(target)
    superlatives = [(_SUPERLATIVES[w], w) for w in re.findall(r"[a-z]+", text.lower()) if w in _SUPERLATIVES]
    name_candidates = []
    words = _TOKEN.findall(text)
    for idx, word in enumerate(words):
        if word[:1].isupper() and not word.isupper() and word.lower() not in _LEXICON:
            name_candidates.append(word)
    top_n = None
    m = re.search(r"\b(?:top|first|latest|recent)\s+(\d{1,3})\b", text, re.I)
    if m:
        top_n = int(m.group(1))
    return {"periods": periods, "statuses": statuses, "collections": collections,
            "superlatives": superlatives, "name_candidates": name_candidates, "top_n": top_n}


# --------------------------------------------------------------------------
# Stage 4: intent classification (scored, precedence-ordered)
# --------------------------------------------------------------------------
_GREETING_TOKENS = {"hello", "hi", "hey", "hiya", "yo", "namaste", "hola", "greetings",
                    "good", "morning", "afternoon", "evening", "day", "there", "bot",
                    "chatbot", "team", "friend", "everyone", "all", "sir", "madam"}
_INTENT_RULES = [
    ("compare", re.compile(r"\b(compare|comparing|comparison|contrast|versus|vs\.?)\b|\bdifference\s+between\b", re.I), 9),
    ("summarize", re.compile(r"\b(summari[sz]e|summary|recap|overview|in\s+short|brief\s+me)\b", re.I), 7),
    ("recommend", re.compile(r"\b(recommend|suggest|should\s+i|who\s+(?:is|would\s+be)\s+(?:best|good|right|suitable)|best\s+(?:person|employee)?\s*for)\b", re.I), 7),
    ("count", re.compile(r"\bhow\s+many\b|\bnumber\s+of\b|\bcount\s+of\b|\btotal\s+(?:number|count)\b", re.I), 6),
    ("attendance", re.compile(r"\b(attendance|absen\w*|present|presence|check[-\s]?in|punched?\s+in|on\s+time|punctual\w*|who\s+(?:is|was)\s+on\s+leave|anyone\s+off|anybody\s+(?:off|absent)|who'?s\s+off|is\s+\w+\s+(?:absent|present|late)|worked\s+(?:the\s+)?(?:most|least|highest|lowest)|login\s+time|log\s*in\s+time|when\s+did\s+(?:i|you|he|she|they)\s+(?:login|log\s*in|check[-\s]?in|come|came|arrive)|what\s+time\s+did\s+(?:i|you|he|she|they)\s+(?:login|log\s*in|check[-\s]?in|come|came|arrive|reach))\b", re.I), 8),
    ("logged_time", re.compile(r"\b(logged\s*time|logs?\s*time|time\s+logged|timesheets?|work\s*log|hours?\s+(?:logged|worked|tracked|spent)|hrs?\s+(?:i\s+)?worked|(?:logged|worked|spent)\s+(?:hours?|hrs)|logged\s+(?:the\s+)?(?:fewest|most|least|highest|lowest|maximum|minimum|more|less)\b|logged\s+\w{0,12}\s+hours?|billable\s+(?:hours?|time)|how\s+(?:much|many)\s+(?:time|hours?|hrs?)\b.*\b(?:work(?:ed|ing)?|put\s+in))\b", re.I), 8),
    ("leave", re.compile(r"\b(leaves?|vacation|time\s+off|day\s+off|on\s+leave|leave\s+balance|leave\s+types?)\b", re.I), 7),
    ("team_lookup", re.compile(r"\b(who\s+(?:works|is\s+working|is\s+assigned)|team\s+(?:members?|of|for|on)|members?\s+of|assigned\s+to|working\s+on|works?\s+on)\b", re.I), 8),
    ("personal_work", re.compile(r"\bmy\s+(tasks?|cards?|work|logged\s*time|leaves?|attendance|hours?|assigned|pending)\b|\btasks?\s+(?:assigned\s+to\s+)?me\b|\bshow\s+me\s+my\b", re.I), 6),
    ("person_attribute", re.compile(r"\b(email|phone|role|designation|department|manager|company|workspace)\s+(?:of|is)\b|\bwh(?:o|at)\s+is\s+.*?\b(email|role|department|manager)\b", re.I), 6),
    ("person_lookup", re.compile(r"\b(who\s+is|details?\s+about|about\s+[A-Z]\w+|profile\s+of)\b", re.I), 5),
    ("project_status", re.compile(r"\b(status\s+of|progress\s+of|how\s+is\s+.*?(?:project|board)|uncompleted\s+projects?|active\s+projects?)\b", re.I), 6),
    ("explain", re.compile(r"\b(why|explain|how\s+(?:does|do|can|to)|what\s+does\b.*\bmean|meaning\s+of)\b", re.I), 4),
    ("list", re.compile(r"\b(list|show|enumerate|display|give\s+me|all\s+(?:the\s+)?(?:tasks?|projects?|employees?|boards?|departments?|members?|users?))\b", re.I), 5),
]
_UNSUPPORTED = re.compile(
    r"\b(weather|forecast|temperature\s+(?:in|outside)|rain\s+today|stock\s+price|crypto\s+price|"
    r"share\s+price|sports?\s+score|match\s+score|horoscope|lottery|news\s+headlines?)\b", re.I)


def _conversational_intent(text: str):
    cleaned = " ".join(re.sub(r"[^a-z0-9\s]", "", text.lower()).split())
    tokens = cleaned.split()
    if not tokens:
        return None
    if len(tokens) <= 5 and all(t in _GREETING_TOKENS for t in tokens):
        return "greeting"
    if cleaned in {"thanks", "thank you", "thank you so much", "thanks a lot", "thx", "many thanks", "appreciate it"}:
        return "thanks"
    if cleaned in {"bye", "goodbye", "see you", "see ya", "take care", "cya", "good night", "have a good day"}:
        return "goodbye"
    if cleaned in {"how are you", "how are you doing", "how is it going", "hows it going", "how do you do",
                   "what is up", "whats up", "wassup", "how is your day"}:
        return "conversational_general"
    if cleaned in {"who are you", "what are you", "what can you do", "help", "help me", "what do you do",
                   "what is this", "what is this app"}:
        return "capabilities"
    return None


def classify_intent(text: str) -> tuple[str, list]:
    conv = _conversational_intent(text)
    if conv:
        return conv, [(conv, 10)]
    if _UNSUPPORTED.search(text):
        return "unsupported", [("unsupported", 8)]
    scores = {}
    for name, pattern, weight in _INTENT_RULES:
        if pattern.search(text):
            scores[name] = max(scores.get(name, 0), weight)
    # Domain intent beats generic list/show when both fire.
    if "count" in scores and ("list" in scores):
        scores["list"] = 0
    ranked = sorted(((s, n) for n, s in scores.items() if s > 0), reverse=True)
    if not ranked:
        return "general_question", []
    top = ranked[0][1]
    return top, [(n, s) for s, n in ranked[:3]]


# --------------------------------------------------------------------------
# Stage 6+7: follow-up resolution & ambiguity
# --------------------------------------------------------------------------
_REFERENCE_RE = re.compile(r"\b(it|its|that|this|those|these|them|they|their|the\s+same|previous|above|earlier)\b", re.I)
_PERSON_PRONOUN_RE = re.compile(r"\b(he|him|his|she|her|hers)\b", re.I)
_DETAIL_RE = re.compile(r"\b(more\s+details?|elaborate|explain\s+(?:more|further|in\s+detail)|tell\s+me\s+more|in\s+detail|expand|more\s+about\s+(?:it|that|this)|go\s+on)\b", re.I)
_COMPARE_BOTH_RE = re.compile(r"^\s*(?:please\s+)?(?:compare|contrast)\b.*\b(both|them|those|it|each\s+other|two)\b", re.I)


@dataclass
class ParsedQuery:
    original: str = ""
    normalized: str = ""
    corrected: str = ""
    canonical: str = ""
    retrieval_expansion: str = ""
    intent: str = "general_question"
    secondary_intents: list = field(default_factory=list)
    entities: dict = field(default_factory=dict)
    is_followup: bool = False
    resolved_query: str | None = None
    ambiguous: bool = False
    clarification: str | None = None
    corrections: dict = field(default_factory=dict)
    confidence: float = 0.0
    needs_llm: bool = True
    prefer_semantic: bool = False

    @property
    def effective_query(self) -> str:
        return self.resolved_query or self.canonical or self.corrected


def _period_span(text: str):
    m = _PERIOD_RE.search(text)
    return m


def _person_referents(history: list) -> list:
    names = []
    for turn in history or []:
        for source in turn.get("sources") or []:
            if str(source.get("collection") or "").casefold() == "users" and source.get("name"):
                name = " ".join(str(source["name"]).split())
                if name.casefold() not in {n.casefold() for n in names}:
                    names.append(name)
    if not names and history:
        for name in extract_entities(history[-1].get("question", ""))["name_candidates"]:
            if name not in names:
                names.append(name)
    return names


def _resolve(parsed: ParsedQuery, history: list) -> None:
    text = parsed.canonical
    low = text.lower().strip()
    has_history = bool(history)
    prior_q = " ".join(str(history[-1].get("question", "")).split()) if has_history else ""
    prior_corrected = canonicalize(correct_spelling(normalize_text(prior_q))[0]) if prior_q else ""

    # --- compare -----------------------------------------------------------
    is_compare = bool(re.search(r"\bcompare|contrast\b", text, re.I)) or parsed.intent == "compare"
    if is_compare:
        parsed.is_followup = True
        parsed.prefer_semantic = True
        periods_now = [p["text"] for p in parsed.entities.get("periods", [])]
        prior_periods = [p["text"] for p in extract_entities(prior_corrected)["periods"]] if prior_corrected else []
        two_turns = ([h.get("question", "") for h in history[-2:]] if history else [])
        turn_periods = []
        for t in two_turns:
            ps = extract_entities(t)["periods"]
            if ps:
                turn_periods.append(ps[0]["text"])
        topic_src = prior_corrected or text
        m = _period_span(topic_src)
        topic = (topic_src[:m.start()] + topic_src[m.end():]).strip(" ?") if m else topic_src
        if len(periods_now) >= 2:
            topic_now = _PERIOD_RE.sub("", text)
            topic_now = re.sub(r"\b(?:compare|contrast|versus|vs\.?)\b", "", topic_now, flags=re.I)
            topic_now = " ".join(topic_now.split()).strip(" ?") or topic
            parsed.resolved_query = f"Compare {topic_now} for {periods_now[0]} and {periods_now[1]}"[:500]
        elif periods_now and prior_periods and periods_now[0].lower() != prior_periods[0].lower():
            parsed.resolved_query = f"Compare {topic} for {prior_periods[0]} and {periods_now[0]}"[:500]
        elif len(set(p.lower() for p in turn_periods)) >= 2:
            parsed.resolved_query = f"Compare {topic} for {turn_periods[0]} and {turn_periods[1]}"[:500]
        elif has_history and _COMPARE_BOTH_RE.search(text):
            names = _person_referents(history)
            if len(names) >= 2:
                parsed.resolved_query = f"Compare {names[0]} and {names[1]}: {topic}"[:500]
            else:
                parsed.resolved_query = f"Compare both periods and groups for: {topic}"[:500]
        elif not has_history and len(periods_now) < 2:
            parsed.ambiguous = True
            parsed.clarification = "Compare what with what? Please name the two periods, people, or projects."
        parsed.confidence = max(parsed.confidence, 0.75 if parsed.resolved_query else 0.4)
        return

    # --- bare period follow-up --------------------------------------------
    m_period_only = re.fullmatch(
        r"(?:what\s+about|how\s+about|and|also|same\s+for)?\s*(" + _PERIOD_RE.pattern + r")[?.!]*",
        low)
    if m_period_only:
        parsed.is_followup = True
        new_period = m_period_only.group(1)
        if not has_history or not prior_corrected:
            parsed.ambiguous = True
            parsed.clarification = (f"Which question should I apply “{new_period}” to? "
                                    "Please repeat the full question.")
            return
        span = _period_span(prior_corrected)
        if span:
            parsed.resolved_query = (prior_corrected[:span.start()] + new_period + prior_corrected[span.end():])[:500]
        else:
            parsed.resolved_query = f"{prior_corrected.rstrip('?')} {new_period}"[:500]
        parsed.intent = classify_intent(parsed.resolved_query)[0]
        parsed.confidence = 0.85
        return

    # --- detail follow-up ---------------------------------------------------
    if has_history and _DETAIL_RE.search(text) and len(text.split()) <= 8:
        parsed.is_followup = True
        parsed.intent = "followup_detail"
        parsed.resolved_query = prior_corrected[:500]
        parsed.prefer_semantic = True
        parsed.confidence = 0.85
        return

    # --- person follow-up / pronoun ----------------------------------------
    m_person_only = re.fullmatch(
        r"(?:what\s+about|how\s+about|and|also|same\s+for)\s+(?:for\s+)?([A-Z][A-Za-z'-]+(?:\s+[A-Z][A-Za-z'-]+)?)[?.!]*", text.strip(), re.IGNORECASE)
    pronoun = _PERSON_PRONOUN_RE.search(text)
    if m_person_only and has_history and prior_corrected:
        parsed.is_followup = True
        new_name = m_person_only.group(1).strip()
        prior_names = extract_entities(prior_corrected)["name_candidates"]
        if prior_names:
            parsed.resolved_query = prior_corrected.replace(prior_names[0], new_name, 1)[:500]
        else:
            parsed.resolved_query = f"{prior_corrected.rstrip('?')} for {new_name}"[:500]
        parsed.confidence = 0.85
        return
    if pronoun and not m_person_only:
        referents = _person_referents(history) if has_history else []
        needs_person = bool(re.search(r"\b(email|role|department|manager|tasks?|work|leave|attendance|company|workspace|name)\b", text, re.I))
        if len(referents) == 1 and needs_person:
            name = referents[0]

            def _replace_pronoun(m):
                w = m.group(0).lower()
                rest = text[m.end():m.end() + 1]
                return f"{name}'s" if w in {"his", "her"} and rest == " " else name

            parsed.resolved_query = _PERSON_PRONOUN_RE.sub(_replace_pronoun, text)[:500]
            parsed.is_followup = True
            parsed.confidence = 0.8
            return
        if needs_person and len(referents) != 1:
            parsed.is_followup = True
            parsed.ambiguous = True
            parsed.clarification = "Which person do you mean? Please give me their name."
            return

    # --- filter follow-up ----------------------------------------------------
    m_filter = re.fullmatch(r"(?:only|just|filter(?:ed)?(?:\s+to)?|show\s+only)\s+(.+?)[?.!]*", text.strip(), re.I)
    if m_filter and has_history and prior_corrected:
        parsed.is_followup = True
        parsed.resolved_query = f"{prior_corrected.rstrip('? ')} {m_filter.group(1)}"[:500]
        parsed.confidence = 0.8
        return

    # --- generic elliptical reference ---------------------------------------
    if has_history and prior_corrected and _REFERENCE_RE.search(text) and len(text.split()) <= 6:
        parsed.is_followup = True
        cleaned = re.sub(r"^(?:and\s+|also\s+|what\s+about\s+|how\s+about\s+)", "", text.strip(), flags=re.I)
        parsed.resolved_query = f"{prior_corrected.rstrip('?')} {cleaned}"[:500] if cleaned else prior_corrected[:500]
        parsed.confidence = 0.7
        return

    # --- pure follow-up shapes with no history are ambiguous ------------------
    if not has_history:
        if re.fullmatch(r"(?:what\s+about|how\s+about|and\s+for|same\s+for)\b.*", low) or _DETAIL_RE.search(text) and len(text.split()) <= 6:
            parsed.is_followup = True
            parsed.ambiguous = True
            parsed.clarification = "I don't have a previous question to apply that to. Please ask the full question."
            return
        if re.search(r"\b(for|of|by|about|in|to|on)\s*[?.!]*$", low) and not parsed.entities.get("name_candidates"):
            parsed.ambiguous = True
            parsed.clarification = "Your question looks incomplete — could you tell me for whom or what?"
            return


def understand(question: str, history=None, aliases=None, extra_vocab=None) -> ParsedQuery:
    """Run the full deterministic NLU pipeline on one user utterance."""
    original = question or ""
    normalized = normalize_text(original)
    corrected, corrections = correct_spelling(normalized, extra_vocab=extra_vocab)
    canonical = canonicalize(corrected)
    intent, ranked = classify_intent(canonical)
    entities = extract_entities(canonical, aliases=aliases)
    parsed = ParsedQuery(
        original=original, normalized=normalized, corrected=corrected, canonical=canonical,
        retrieval_expansion=retrieval_expansion(canonical), intent=intent,
        secondary_intents=[n for n, _ in ranked[1:]],
        entities=entities, corrections=corrections,
        confidence=0.9 if ranked else 0.45,
        needs_llm=not ranked,
    )
    _resolve(parsed, [h for h in (history[-2:] if history else []) if isinstance(h, dict)])
    if parsed.resolved_query:
        parsed.needs_llm = False
        parsed.entities = extract_entities(parsed.effective_query, aliases=aliases)
        ri, _ = classify_intent(parsed.effective_query)
        if parsed.intent in {"general_question", "followup_detail"} or parsed.is_followup:
            if parsed.intent != "followup_detail":
                parsed.intent = ri
        parsed.canonical = canonical
    elif parsed.intent == "general_question":
        parsed.needs_llm = True
    else:
        parsed.needs_llm = parsed.intent in {"general_question"}
    if parsed.intent in {"greeting", "thanks", "goodbye", "capabilities", "conversational_general"}:
        parsed.confidence = 0.99
        parsed.needs_llm = False
    return parsed
