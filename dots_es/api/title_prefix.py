"""
Title prefix search (`prefix` parameter of the search endpoint, fragment scope).

A fragment matches when its title, or one of its other forms (dublinCore
alternative), starts with the query, compared once folded: lowercase, accents
and ligatures folded, the leading numbering ("1.", "2. ") left out. The query
is taken literally: no operator, no wildcard.

Elasticsearch narrows the candidates (a word of a form starts with the query's
last word), then the start of each whole form is checked here, so no index
field is needed.
"""
import re
import unicodedata

# Ligatures and letters that Unicode decomposition does not fold, as the index's icu_folding does
LETTER_FOLDS = str.maketrans({
    "æ": "ae", "œ": "oe", "ß": "ss", "ø": "o", "đ": "d", "ð": "d", "ł": "l", "þ": "th", "ı": "i",
    "ꜳ": "aa", "ꜵ": "ao", "ꜷ": "au", "ꜹ": "av", "ꜻ": "av", "ꜽ": "ay", "ꝏ": "oo", "ᵫ": "ue", "ꝡ": "vy", "ꝛ": "r",
})

# Leading numbering and punctuation: "1. FODRA", "3. QUATERNUM", "« Feeudare »"
LEADING_NOISE = re.compile(r"^[\W\d_]+")

SPACES = re.compile(r"\s+")

# The fields of a fragment's forms: its title, then its other forms
ALTERNATIVE_FIELD = "fragment_metadata.dublincore.alternative"
FORM_FIELDS = ("title", ALTERNATIVE_FIELD)

# Candidates read per request
SCAN_PAGE = 10000

SCAN_SOURCE = [
    "resource_id",
    "passage_id",
    "title",
    "level",
    "citeType",
    "ancestors",
    "path_ids",
    "corpus_order",
    "collection_facets",
    "fragment_metadata",
]

SCAN_SORT = [
    {"corpus_order": {"order": "asc", "missing": "_last", "unmapped_type": "keyword"}},
    {"resource_id": "asc"},
    {"passage_id": "asc"},
]


def fold_title(text: str) -> str:
    """Comparable form of a title or a query: no case, accents, ligatures nor leading numbering."""
    decomposed = unicodedata.normalize("NFKD", (text or "").casefold().translate(LETTER_FOLDS))
    folded = "".join(char for char in decomposed if not unicodedata.combining(char))
    return SPACES.sub(" ", LEADING_NOISE.sub("", folded)).strip()


def forms_of(fragment: dict) -> list[str]:
    """The title of a fragment, then its other forms."""
    alternatives = ((fragment.get("fragment_metadata") or {}).get("dublincore") or {}).get("alternative") or []
    if isinstance(alternatives, str):
        alternatives = [alternatives]
    return [form for form in [fragment.get("title"), *alternatives] if form]


def candidates_query(es, index: str, folded_query: str) -> dict | None:
    """
    Fragments with, in one of their forms, a word for each query word, the last one
    as a prefix; None without a word.
    """
    tokens = [
        token["token"]
        for token in es.indices.analyze(index=index, body={"field": "title", "text": folded_query})["tokens"]
    ]
    if not tokens:
        return None
    return {
        "bool": {
            "should": [
                {"bool": {"must": [{"term": {field: token}} for token in tokens[:-1]] + [{"prefix": {field: tokens[-1]}}]}}
                for field in FORM_FIELDS
            ],
            "minimum_should_match": 1,
        }
    }


def scan(es, index: str, query: dict) -> list[dict]:
    """Every fragment of the query, in corpus order, with its id, score and named queries matched."""
    body = {"query": query, "_source": SCAN_SOURCE, "sort": SCAN_SORT, "size": SCAN_PAGE, "track_scores": True}
    found = []
    while True:
        hits = es.search(index=index, body=body)["hits"]["hits"]
        found.extend({
            **hit["_source"], "_id": hit["_id"], "_score": hit.get("_score"),
            "_matched_queries": hit.get("matched_queries") or []
        } for hit in hits)
        if len(hits) < SCAN_PAGE:
            return found
        body["search_after"] = hits[-1]["sort"]


def title_prefix_fragments(es, index: str, query: str, filters: list[dict]) -> list[dict]:
    """Fragments of the filters whose title or another form starts with the query, in corpus order."""
    folded_query = fold_title(query)
    if not folded_query:
        return []
    candidates = candidates_query(es, index, folded_query)
    if candidates is None:
        return []
    candidates["bool"]["filter"] = filters
    return [
        fragment for fragment in scan(es, index, candidates)
        if any(fold_title(form).startswith(folded_query) for form in forms_of(fragment))
    ]


def edit_unit_of(fragment: dict, cite_types: list[str]) -> dict:
    """
    The passage a fragment is read in (editByCiteType of the reading settings):
    itself when of one of these types, else its nearest such ancestor, else itself.
    """
    if fragment.get("citeType") in cite_types:
        return {"passage_id": fragment.get("passage_id"), "ancestors": fragment.get("ancestors") or []}
    ancestors = fragment.get("ancestors") or []
    for index in range(len(ancestors) - 1, -1, -1):
        ancestor = ancestors[index]
        if ancestor.get("citeType") in cite_types:
            return {
                "passage_id": ancestor.get("id"),
                "title": ancestor.get("title"),
                "level": ancestor.get("level"),
                "citeType": ancestor.get("citeType"),
                "ancestors": ancestors[:index],
            }
    return {"passage_id": fragment.get("passage_id"), "ancestors": ancestors}


# Named query of a full-text search on the fragment's own description (title and forms)
NOTICE_QUERY_NAME = "notice"

# Where a passage read is found, best first: its own description, a child's, the text only
MATCHED_IN = ("notice", "children", "content")


def group_by_edit_unit(fragments: list[dict], cite_types: list[str]) -> list[dict]:
    """
    Fragments grouped under the passage they are read in, in corpus order (fragments sorted):
    [{ "unit": the passage (the matching fragment itself, or what its children know of it),
       "matched": the passage itself matches, "children": the other matching fragments,
       "score": the sum of the scores of its matching fragments,
       "matchedIn": where it is found at best (MATCHED_IN) }]
    """
    groups = {}
    for fragment in fragments:
        unit = edit_unit_of(fragment, cite_types)
        key = (fragment.get("resource_id"), unit["passage_id"])
        group = groups.get(key)
        if group is None:
            # Until the passage itself is met: what its child knows of it, and its child's place
            known = {key: fragment.get(key) for key in ("resource_id", "path_ids", "collection_facets", "corpus_order")}
            group = groups[key] = {
                "unit": {**known, **unit}, "matched": False, "children": [], "score": 0, "matchedIn": MATCHED_IN[-1]
            }
        group["score"] += fragment.get("_score") or 0
        is_unit = unit["passage_id"] == fragment.get("passage_id")
        if NOTICE_QUERY_NAME in (fragment.get("_matched_queries") or []):
            found_in = MATCHED_IN[0] if is_unit else MATCHED_IN[1]
            group["matchedIn"] = min(group["matchedIn"], found_in, key=MATCHED_IN.index)
        if is_unit:
            group["unit"] = fragment
            group["matched"] = True
        else:
            group["children"].append(fragment)
    return list(groups.values())


def unit_sort_value(unit: dict, field: str):
    """Value of a passage read for an ES sort field, or None: its own field, the title folded."""
    if field == "fragment_metadata.dublincore.title.sort":
        title = unit.get("title") or (unit.get("fragment_metadata") or {}).get("dublincore", {}).get("title")
        return fold_title(title) if isinstance(title, str) else None
    value = unit
    for part in field.removesuffix(".sort").split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def sort_edit_units(groups: list[dict], sort_criteria: list[dict]) -> list[dict]:
    """
    Passages read (group_by_edit_unit, in corpus order) by the sort criteria of the search
    ([{es_field: {"order": ...}}], values missing last), else by where they are found (matchedIn),
    then by score; ties keep corpus order.
    """
    if not sort_criteria:
        return sorted(groups, key=lambda group: (MATCHED_IN.index(group["matchedIn"]), -group["score"]))
    for criterion in reversed(sort_criteria):
        [(field, options)] = criterion.items()
        valued = [(unit_sort_value(group["unit"], field), group) for group in groups]
        present = [pair for pair in valued if pair[0] is not None]
        present.sort(key=lambda pair: pair[0], reverse=options.get("order") == "desc")
        groups = [group for _, group in present] + [group for value, group in valued if value is None]
    return groups


def browse_edit_units(es, index: str, query: dict, cite_types: list[str], page: int, page_size: int) -> tuple[list[dict], int]:
    """
    Without a query: a page of the passages read (of these types) in corpus order, each with
    all its children of the query, and the number of passages read.
    """
    filters = query["bool"].get("filter", [])
    result = es.search(index=index, body={
        "query": {"bool": {**query["bool"], "filter": filters + [{"terms": {"citeType": cite_types}}]}},
        "_source": SCAN_SOURCE,
        "sort": SCAN_SORT,
        "from": (page - 1) * page_size,
        "size": page_size,
        "track_total_hits": True,
    })
    units = [{**hit["_source"], "_id": hit["_id"]} for hit in result["hits"]["hits"]]
    groups = [{"unit": unit, "matched": True, "children": []} for unit in units]

    if units:
        by_unit = {(group["unit"].get("resource_id"), group["unit"].get("passage_id")): group for group in groups}
        children = scan(es, index, {"bool": {**query["bool"], "filter": filters + [
            {"terms": {"resource_id": sorted({unit.get("resource_id") for unit in units})}},
            {"nested": {"path": "ancestors", "query": {"terms": {"ancestors.id": [unit.get("passage_id") for unit in units]}}}},
        ]}})
        for child in children:
            group = by_unit.get((child.get("resource_id"), edit_unit_of(child, cite_types)["passage_id"]))
            if group is not None and group["unit"] is not child:
                group["children"].append(child)

    return groups, result["hits"]["total"]["value"]



# Facets counted in passages read when the fragments are grouped: a passage and its children share them
UNIT_FACET_KEYS = ("resources", "collections")

# Facet values asked for, as many as the search facets
UNIT_FACET_SIZE = 1000


def facet_ids(fragment: dict, key: str) -> set[str]:
    """Ids of the values a fragment carries for a facet (the part before "###" of their facet key)."""
    if key == "resources":
        return {fragment.get("resource_id")}
    return {value.partition("###")[0] for value in fragment.get("collection_facets") or []}


def selected_ids(selected_facets: dict) -> dict[str, set[str]]:
    """Selected values of the facets counted in passages read, by facet."""
    return {
        key: {value.partition("###")[0] for value in values}
        for key, values in selected_facets.items()
        if key in UNIT_FACET_KEYS and values
    }


def is_selected(fragment: dict, selections: dict[str, set[str]], skip: str | None = None) -> bool:
    """The fragment carries a selected value of each facet but `skip`."""
    return all(facet_ids(fragment, key) & ids for key, ids in selections.items() if key != skip)


def count_units_by_facet(fragments: list[dict], cite_types: list[str], selections: dict, keys) -> dict:
    """
    For each facet, the passages read holding a fragment of each value, the fragments
    narrowed by every selection but the facet's own: {key: {id: count}}.
    """
    unit_of = [(fragment.get("resource_id"), edit_unit_of(fragment, cite_types)["passage_id"]) for fragment in fragments]
    counts = {}
    for key in keys:
        units = {}
        for fragment, unit in zip(fragments, unit_of):
            if not is_selected(fragment, selections, key):
                continue
            for value in facet_ids(fragment, key):
                units.setdefault(value, set()).add(unit)
        counts[key] = {value: len(members) for value, members in units.items()}
    return counts


def browse_facet_counts(es, index: str, query: dict, cite_types: list[str], keys=UNIT_FACET_KEYS) -> dict:
    """Without a query, every passage read of the query is listed: the facets count these passages."""
    aggregations = es.search(index=index, body={"query": query, "size": 0, "aggs": {
        "units": {"filter": {"terms": {"citeType": cite_types}}, "aggs": {
            "resources": {"terms": {"field": "resource_id", "size": UNIT_FACET_SIZE}},
            "collections": {"terms": {"field": "collection_facets", "size": UNIT_FACET_SIZE}},
        }},
    }})["aggregations"]

    counts = {key: {} for key in keys}
    for key in keys:
        for bucket in aggregations["units"][key]["buckets"]:
            value = str(bucket["key"]).partition("###")[0]
            counts[key][value] = counts[key].get(value, 0) + bucket["doc_count"]
    return counts
