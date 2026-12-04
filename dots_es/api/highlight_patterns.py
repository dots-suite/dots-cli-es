"""
Highlight patterns of a full-text query (query_string, Lucene syntax), for the client to mark
the reading text as Elasticsearch matched it.

Each searched term gives a pattern; negated clauses (NOT, -, !), ranges and fields other than
the text's give none:
- word: "abbatia"; a word with separators ("saint-denis") is matched as consecutive words
- phrase: "\"in feudum dare\""; with a proximity ("a b"~3), each of its words instead
- prefix: "feud*"
- wildcard: "fe?d*m", "*dum" (* any letters, ? one)
- fuzzy: "feudum~", "feudum~1", with its maximum edit distance
- regexp: "/feud.m/", matched against whole words
"""
import re

# Fields whose matches are in the reading text
TEXT_FIELDS = {"content", "title"}

OPERATORS = {"AND", "OR", "&&", "||"}
NEGATIONS = {"NOT", "!", "-"}

# Lucene's default edit distance for a bare "~"
DEFAULT_FUZZINESS = 2

# A term stops at whitespace or a group delimiter
TERM_END = re.compile(r"[\s()\"\[\]{}]")


def _unescape(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def _read_until(query: str, pos: int, closing: str) -> tuple[str, int]:
    """Text up to the unescaped closing character, and the position after it."""
    out = []
    while pos < len(query) and query[pos] != closing:
        if query[pos] == "\\" and pos + 1 < len(query):
            out.append(query[pos:pos + 2])
            pos += 2
        else:
            out.append(query[pos])
            pos += 1
    return "".join(out), pos + 1


def _read_term(query: str, pos: int) -> tuple[str, int]:
    """Raw term (escapes kept) and the position after it."""
    start = pos
    while pos < len(query):
        if query[pos] == "\\" and pos + 1 < len(query):
            pos += 2
            continue
        if TERM_END.match(query[pos]):
            break
        pos += 1
    return query[start:pos], pos


def _read_suffix(query: str, pos: int) -> tuple[str | None, int]:
    """A "~N" or "^N" right after a phrase, as the "~" part (None without), and the position after it."""
    proximity = None
    while True:
        match = re.match(r"([~^])(\d*(?:\.\d+)?)", query[pos:])
        if not match:
            return proximity, pos
        if match.group(1) == "~":
            proximity = match.group(2)
        pos += match.end()


def _term_pattern(raw: str) -> dict | None:
    """Pattern of a single term: boost dropped, fuzziness and wildcards read."""
    raw = re.sub(r"(?<!\\)\^\d*(?:\.\d+)?$", "", raw)

    fuzzy = re.search(r"(?<!\\)~(\d*(?:\.\d+)?)$", raw)
    if fuzzy:
        value = _unescape(raw[:fuzzy.start()])
        distance = min(int(float(fuzzy.group(1))), 2) if fuzzy.group(1) else DEFAULT_FUZZINESS
        return {"type": "fuzzy", "value": value, "distance": distance} if value else None

    wildcards = [m.start() for m in re.finditer(r"(?<!\\)[*?]", raw)]
    if wildcards:
        if wildcards == [len(raw) - 1] and raw.endswith("*") and len(raw) > 1:
            return {"type": "prefix", "value": _unescape(raw[:-1])}
        # Escapes kept: the client tells a literal "\*" from a wildcard
        return {"type": "wildcard", "value": raw} if raw.strip("*?") else None

    value = _unescape(raw)
    return {"type": "word", "value": value} if value else None


def extract_highlight_patterns(query: str, text_fields=TEXT_FIELDS) -> list[dict]:
    """Patterns of the terms a query_string query searches in the text, in query order, without repeats."""
    if not query or not query.strip():
        return []

    patterns = []

    def parse(pos: int, depth: int, keep: bool) -> int:
        negate = False
        field = None
        while pos < len(query):
            char = query[pos]
            if char.isspace():
                pos += 1
                continue
            if char == ")":
                if depth:
                    return pos + 1
                pos += 1
                continue

            clause_kept = keep and not negate and (field is None or field in text_fields)

            if char == "(":
                pos = parse(pos + 1, depth + 1, clause_kept)
            elif char == '"':
                phrase, pos = _read_until(query, pos + 1, '"')
                proximity, pos = _read_suffix(query, pos)
                phrase = _unescape(phrase).strip()
                if clause_kept and phrase:
                    if proximity is not None and proximity != "0":
                        patterns.extend({"type": "word", "value": word} for word in phrase.split())
                    else:
                        patterns.append({"type": "phrase", "value": phrase})
            elif char in "[{":
                # A range ([a TO b}, either bracket closing it) searches no term to mark
                end = re.compile(r"(?<!\\)[\]}]").search(query, pos + 1)
                pos = end.end() if end else len(query)
            elif char == "/":
                regexp, pos = _read_until(query, pos + 1, "/")
                _, pos = _read_suffix(query, pos)
                if clause_kept and regexp:
                    patterns.append({"type": "regexp", "value": regexp})
            else:
                raw, pos = _read_term(query, pos)
                upper = raw.upper()
                if raw in OPERATORS or upper in {"AND", "OR"}:
                    continue
                if raw in NEGATIONS or upper == "NOT":
                    negate = True
                    continue
                if raw.startswith(("-", "!")) and len(raw) > 1:
                    negate, raw = True, raw[1:]
                    clause_kept = False
                elif raw.startswith("+") and len(raw) > 1:
                    raw = raw[1:]

                # field:value, or field: before a group or a phrase
                field_match = re.match(r"((?:[^\s:\\]|\\.)+)(?<!\\):(.*)$", raw, re.S)
                if field_match:
                    field = _unescape(field_match.group(1))
                    raw = field_match.group(2)
                    if not raw:
                        continue
                    clause_kept = keep and not negate and field in text_fields

                if clause_kept:
                    pattern = _term_pattern(raw)
                    if pattern:
                        patterns.append(pattern)
            negate = False
            field = None
        return pos

    parse(0, 0, True)

    unique = []
    for pattern in patterns:
        if pattern not in unique:
            unique.append(pattern)
    return unique
