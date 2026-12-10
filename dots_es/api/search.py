import json
import pprint
import re
import time
from typing import Callable
from flask import Response, request, current_app

from dots_es.api.temporal import (
    TEMPORAL_ROOTS,
    foreign_range_fields,
    get_temporal_fields,
    get_iso_temporal_fields,
    temporal_key,
    build_temporal_aggs,
    extract_temporal_facets,
    build_open_range,
    unflatten_dict
)

from dots_es.api.highlight_patterns import extract_highlight_patterns
from dots_es.api.title_prefix import (
    NOTICE_QUERY_NAME,
    UNIT_FACET_KEYS,
    browse_edit_units,
    browse_facet_counts,
    count_units_by_facet,
    group_by_edit_unit,
    is_selected,
    scan,
    selected_ids,
    sort_edit_units,
    title_prefix_fragments,
)
from dots_es.api.search_fields import (
    FACET_SIZE,
    warn_truncated_facets,
    build_self_excluded_facet_aggs,
    build_facet_presence_agg,
    extract_searchfield_facets,
    present_facet_keys,
    get_facet_es_field,
    resolve_sort_field,
    resolve_fragment_sort_field
)

# Hard ceiling on page[size], whatever the client asks or the configuration says.
MAX_PAGE_SIZE = 200

# Old unified config kept for reference:
# "sentence" scanner starts at sentence start, often
# leaving <mark> at the edge (median: 4 chars before
# <mark> vs 20 with fvh).

# highlight_config = {
#     "type": "unified",
#     "require_field_match": True,
#     "pre_tags": ["<mark>"],
#     "post_tags": ["</mark>"],
#     "fields": {
#         "content": {
#             "fragment_size": 80,
#             "number_of_fragments": 100,
#             "boundary_scanner": "sentence",
#             "no_match_size": 50
#         }
#     }
# }

# fvh: more balanced context around the term.
# Requires "with_positions_offsets" term_vector on
# content (set in dots_fragments.conf.json).
# fragment_offset: context before the highlighted term (fvh only).
# No boundary_scanner: with fvh, it can stretch fragments
# far beyond fragment_size.

HIGHLIGHT_CONFIG = {
    "type": "fvh",
    "require_field_match": True,
    "pre_tags": ["<mark>"],
    "post_tags": ["</mark>"],
    "fields": {
        "content": {
            "fragment_size": 80,
            "number_of_fragments": 100,
            "fragment_offset": 25,
            "no_match_size": 50
        }
    }
}

# Title prefix search or no query: nothing matches the content, whose start previews each fragment
PREVIEW_SIZE = 300
PREVIEW_HIGHLIGHT_CONFIG = {
    **HIGHLIGHT_CONFIG,
    "fields": {"content": {**HIGHLIGHT_CONFIG["fields"]["content"], "no_match_size": PREVIEW_SIZE}},
}


def parse_query_param(query_param: str, searchType: str = "notice"):
    """
    Parser ES :
    - phrases exactes
    - AND / OR / NOT
    - wildcards (* ?)
    - field:value
    - recherche multi-fields
    """

    FIELD_ALIASES = {
        "notice": {
            "title": "resource_metadata.dublincore.title",
            "creator": "resource_metadata.dublincore.creator",
            "date": "resource_metadata.dublincore.created",
            "description": "resource_metadata.description",
        },
        "fulltext": {
            "content": "content",
            "title": "title",
        },
        # Same field as fulltext without content; required, or aliases fall back to resource-level notice
        "fragment_notice": {
            "title": "title",
        }
    }

    SEARCH_FIELDS = {
        "notice": [
            "resource_metadata.title",
            "resource_metadata.description",
            "resource_metadata.dublincore.title",
            "resource_metadata.dublincore.creator",
            "resource_metadata.dublincore.contributor",
            "resource_metadata.dublincore.subject",
            "resource_metadata.dublincore.publisher"
        ],
        "fulltext": [
            "content",
            "title"
        ],
        # Notice search at fragment level: the fragment's own description,
        # not its text (an act titled "Donation de Louis VII.").
        "fragment_notice": [
            "title",
            "fragment_metadata.dublincore.title",
            "fragment_metadata.dublincore.alternative",
            "fragment_metadata.extensions.name"
        ]
    }

    if not query_param:
        return []

    query_param = query_param.strip()

    fields_to_search = SEARCH_FIELDS.get(
        searchType,
        SEARCH_FIELDS["notice"]
    )

    field_aliases = FIELD_ALIASES.get(
        searchType,
        FIELD_ALIASES["notice"]
    )

    # ---------------------------------------------------
    # Remplacement des alias :
    # title:"xxx" -> vrai champ ES
    # ---------------------------------------------------
    for alias, es_field in field_aliases.items():
        query_param = re.sub(
            rf'(?<![\w.]){re.escape(alias)}:',
            f'{es_field}:',
            query_param
        )

    # ---------------------------------------------------
    # Cas optimisé :
    # uniquement une ou plusieurs phrases exactes
    # ---------------------------------------------------
    phrases = re.findall(r'"([^"]+)"', query_param)
    remaining = re.sub(r'"([^"]+)"', '', query_param).strip()

    if phrases and not remaining:

        return [
            {
                "bool": {
                    "should": [
                        {
                            "match_phrase": {
                                field: {
                                    "query": phrase
                                }
                            }
                        }
                        for phrase in phrases
                        for field in fields_to_search
                    ],
                    "minimum_should_match": 1
                }
            }
        ]

    # ---------------------------------------------------
    # Tout le reste est géré par Lucene/Elasticsearch
    # ---------------------------------------------------
    return [
        {
            "query_string": {
                "query": query_param,
                "fields": fields_to_search,
                "default_operator": "AND",
                "analyze_wildcard": True
            }
        }
    ]

def parse_filters_param(filters_param: str):
    es_filters = []

    if not filters_param:
        return es_filters

    for part in filters_param.split(","):
        if ":" not in part:
            continue

        field, raw_values = part.split(":", 1)
        field = field.strip()

        values = [v.strip() for v in raw_values.split("|") if v.strip()]
        if not values:
            continue

        # on reconstruit une query string OR
        query = " OR ".join(values)

        es_filters.append({
            "query_string": {
                "query": query,
                "fields": [field],
                "default_operator": "AND",
                "analyze_wildcard": True
            }
        })

    return es_filters

def parse_range_parameter():
    _range = None
    _parsed_ranges = []
    for f in request.args.keys():
        if f.startswith('range[') and f.endswith(']'):
            key, ops = (f[len('range['):-1], [op.split(':') for op in request.args[f].split(",")])
            print(key, ops)
            _range = {key: {}}
            for op, value in ops:
                _range[key][op] = value
            _parsed_ranges.append(_range)
    return _parsed_ranges


def build_facet_clause(es_field: str, values: list, match_any: bool = False) -> dict:
    """
    ES facet clause for several values on single facet, combined with AND

    `terms` is an OR logic: on a multivalued field as dublincore.creator,
    it would select docs pertaining to one or the other 'creator'
    We intend to restrict to docs where authors are co-authors :
    one term per value, all mandatory.

    `match_any` switches to that OR logic, for facets whose values are
    alternatives rather than cumulative properties: a resource belongs to a
    single collection (e.g. one annual volume), so selecting several
    collections widens the results instead of emptying them.
    """
    if len(values) == 1:
        return {"term": {es_field: values[0]}}

    if match_any:
        return {"terms": {es_field: values}}

    return {
        "bool": {
            "must": [
                {"term": {es_field: value}}
                for value in values
            ]
        }
    }


# Prefixes of the fields stored on resources (RESOURCE_INDEX), not on fragments
RESOURCE_FIELD_PREFIXES = ("resource_metadata.", "temporal.", "collections.", "collection_facets")

# Page size of the composite aggregation listing the resources hit by fragments
RESOURCE_HITS_PAGE = 10000


def is_resource_filter(clause: dict) -> bool:
    """
    True when a `filters` clause targets a resource field rather than a fragment field.
    """
    fields = clause.get("query_string", {}).get("fields", [])

    return any(field.startswith(RESOURCE_FIELD_PREFIXES) for field in fields)


def collect_resource_hits(index: str, fragment_query: dict) -> dict:
    """
    Resources having fragments that match: {resource_id: (fragment count, best fragment score)}.

    Paged with a composite aggregation, so the number of resources is not capped.
    """
    hits = {}
    composite = {
        "size": RESOURCE_HITS_PAGE,
        "sources": [{"resource_id": {"terms": {"field": "resource_id"}}}]
    }

    while True:
        result = current_app.elasticsearch.search(index=index, body={
            "size": 0,
            "query": fragment_query,
            "aggregations": {
                "resources": {
                    "composite": composite,
                    "aggs": {"score": {"max": {"script": "_score"}}}
                }
            }
        })

        aggregation = result["aggregations"]["resources"]

        for bucket in aggregation["buckets"]:
            hits[bucket["key"]["resource_id"]] = (bucket["doc_count"], bucket["score"]["value"])

        if len(aggregation["buckets"]) < RESOURCE_HITS_PAGE or "after_key" not in aggregation:
            return hits

        composite = {**composite, "after": aggregation["after_key"]}


def get_resource_titles(resource_index: str, resource_ids) -> dict:
    """
    Titles of the given resources, read from RESOURCE_INDEX.
    """
    if not resource_ids:
        return {}

    result = current_app.elasticsearch.mget(
        index=resource_index,
        ids=list(resource_ids),
        source=["resource_metadata.title"]
    )

    return {
        doc["_id"]: doc["_source"].get("resource_metadata", {}).get("title")
        for doc in result["docs"]
        if doc.get("found")
    }


# Corpus order, the last resort of every sort
CORPUS_ORDER_SORT = {"corpus_order": {"order": "asc", "missing": "_last", "unmapped_type": "keyword"}}

# Smallest corpus_order of the documents carrying a facet value: where it first appears in the corpus
FIRST_CORPUS_ORDER_AGG = {"first": {"top_hits": {"size": 1, "sort": [CORPUS_ORDER_SORT], "_source": ["corpus_order"]}}}


def first_corpus_order(bucket: dict):
    hits = bucket.get("first", {}).get("hits", {}).get("hits", [])
    return hits[0]["_source"].get("corpus_order") if hits else None


# Facet of the resources: values "id###title", like the collections facet
RESOURCES_FACET = "resources"

# Facets of the fragment structure, at fragment scope: their key and the field they count
STRUCTURE_FACETS = {"citeType": "citeType", "level": "level"}


def build_resource_facet_clause(values) -> dict:
    """
    Filter on the selected resources ("id###title" facet keys): any of them.
    """
    return {"terms": {"resource_id": [value.partition("###")[0] for value in values]}}


def build_resources_facet_agg(must: list, filters: list) -> dict:
    """
    Resources facet, counted on the documents of the searched index (resources or fragments).
    """
    return {
        "global": {},
        "aggs": {
            "filtered": {
                "filter": {"bool": {"must": must, "filter": filters}},
                "aggs": {
                    "values": {
                        "terms": {"field": "resource_id", "size": FACET_SIZE},
                        "aggs": FIRST_CORPUS_ORDER_AGG
                    }
                }
            }
        }
    }


def extract_resources_facet(aggregations: dict, resource_index: str) -> list:
    """
    Resources facet values with their titles, read from RESOURCE_INDEX.
    """
    buckets = aggregations["resources_fac"]["filtered"]["values"]["buckets"]
    titles = get_resource_titles(resource_index, [bucket["key"] for bucket in buckets])

    values = []

    for bucket in buckets:
        label = titles.get(bucket["key"]) or bucket["key"]

        values.append({
            "id": bucket["key"],
            "label": label,
            "count": bucket["doc_count"],
            "facet_key": f"{bucket['key']}###{label}",
            "corpus_order": first_corpus_order(bucket)
        })

    return values


def build_structure_facet_clause(field: str, values) -> dict:
    """
    Filter on the selected values ("value###label" facet keys) of a structure facet: any of them.
    """
    return {"terms": {field: [value.partition("###")[0] for value in values]}}


def build_structure_facet_agg(field: str, must: list, filters: list) -> dict:
    """
    Structure facet counted against every clause but its own selection.
    """
    return {
        "global": {},
        "aggs": {
            "filtered": {
                "filter": {"bool": {"must": must, "filter": filters}},
                "aggs": {"values": {"terms": {"field": field, "size": FACET_SIZE}}}
            }
        }
    }


def extract_structure_facet(aggregation: dict) -> list:
    """
    Values of a structure facet; a single value offers no choice and returns none.
    """
    buckets = aggregation["filtered"]["values"]["buckets"]

    if len(buckets) < 2:
        return []

    return [
        {
            "id": str(bucket["key"]),
            "label": str(bucket["key"]),
            "count": bucket["doc_count"],
            "facet_key": f"{bucket['key']}###{bucket['key']}"
        }
        for bucket in buckets
    ]


def build_scope_filter(collection_id: str) -> dict:
    """
    Restrict a search to a collection subtree.

    `collection_facets` holds every branch of a resource with several parents,
    `path_ids` only the branch it was indexed with last: a play filed under both
    "moliere" and "comedie" must be found from either.

    Without a collection id nothing matches: a search endpoint scopes by
    collection and must not return the whole corpus.
    """
    if not collection_id:
        return {"match_none": {}}

    return {"prefix": {"collection_facets": f"{collection_id}###"}}


def get_collection_and_ancestors(index: str, collection_id: str) -> set[str]:
    """
    The collection and the collections above it, read from the path of one of its fragments.
    """
    result = current_app.elasticsearch.search(index=index, body={
        "size": 1,
        "query": build_scope_filter(collection_id),
        "_source": ["path_ids"]
    })
    hits = result["hits"]["hits"]
    path_ids = hits[0]["_source"].get("path_ids") or [] if hits else []

    if collection_id not in path_ids:
        return {collection_id}

    return set(path_ids[:path_ids.index(collection_id) + 1])


def without_collection_ancestors(values: list, excluded: set[str]) -> list:
    """
    Collections facet values minus the searched collection and the ones above it.
    """
    return [value for value in values if value["id"] not in excluded]


def is_collection_indexed(index: str, collection_id: str) -> bool:
    """
    Check if there is at least one resource indexed for the scope collection
    Identify difference between "has not yet been indexed" vs. "ho results for a search"
    which the frontend can't efficiently resolve
    """
    result = current_app.elasticsearch.count(
        index=index,
        body={
            "query": build_scope_filter(collection_id)
        }
    )

    return result["count"] > 0


def fragment_hit(source: dict, resource_titles: dict) -> dict:
    """A fragment as the fragment search returns it, without its highlight."""
    return {
        "resource_id": source.get("resource_id"),
        "resource_title": resource_titles.get(source.get("resource_id")),
        "corpus_order": source.get("corpus_order"),
        "collection_facets": source.get("collection_facets", []),
        "path_ids": source.get("path_ids", []),
        "passage_id": source.get("passage_id"),
        "title": source.get("title"),
        "level": source.get("level", 1),
        "citeType": source.get("citeType"),
        "ancestors": source.get("ancestors", []),
        "metadata": source.get("fragment_metadata", {}),
        "temporal": unflatten_dict({
            key.removeprefix("temporal."): value
            for key, value in source.get("fragment_temporal", {}).items()
        }),
    }


# Matching fragments of a resource in a full-text search grouped by resource, as the resource search lists them
RESOURCE_INNER_HITS = {
    "name": "fragments",
    "size": 100,
    "sort": [{"_score": "desc"}],
    "_source": ["passage_id", "title", "level", "ancestors", "citeType"],
    "highlight": HIGHLIGHT_CONFIG
}


def resource_bucket(source: dict, inner_hits: list) -> dict:
    """A resource of a full-text search grouped by resource, with its matching fragments in "hits"."""
    return {
        "resource_id": source.get("resource_id"),
        **source.get("resource_metadata", {}),
        "temporal": unflatten_dict({
            key.removeprefix("temporal."): value
            for key, value in source.get("temporal", {}).items()
        }),
        "collection_ids": list({
            c.get("collection_id")
            for c in source.get("collections", [])
            if c.get("collection_id")
        }),
        "hits": [
            {
                "passage_id": h["_source"].get("passage_id"),
                "title": h["_source"].get("title"),
                "level": h["_source"].get("level", 1),
                "ancestors": h["_source"].get("ancestors", []),
                "citeType": h["_source"].get("citeType"),
                "highlight": {
                    "content": h.get("highlight", {}).get("content") or []
                }
            }
            for h in inner_hits
        ]
    }


def register_search_endpoint(
    app,
    api_version="1.0",
    compose_result_func: Callable[[str], list] = lambda s: [],
    compose_result_grouped_by_resource: Callable[[str], list] = lambda s: []
):
    @app.route(f"/api/{api_version}/search", methods=["GET"])
    def api_search_endpoint():
        start_time: float = time.time()

        index: str = request.args.get("index", None)
        if index is None or len(index) == 0:
            index = current_app.config["FRAGMENT_INDEX"]

        # Resource metadata and dates are only stored in their own index
        resource_index: str = request.args.get("resourceIndex") or current_app.config["RESOURCE_INDEX"]

        # Dates filtered and faceted: resource (temporal) or fragment (fragment_temporal)
        scope = request.args.get("scope") or "resource"

        if scope not in TEMPORAL_ROOTS:
            return Response(
                f"Invalid scope {scope!r}: expected one of {', '.join(TEMPORAL_ROOTS)}",
                status=400
            )

        temporal_root = TEMPORAL_ROOTS[scope]

        # Resource dates are mapped in RESOURCE_INDEX, fragment dates in the fragment index
        temporal_index = index if scope == "fragment" else resource_index

        temporal_fields = get_temporal_fields(
            current_app.elasticsearch,
            temporal_index,
            temporal_root
        )

        iso_fields = get_iso_temporal_fields(
            current_app.elasticsearch,
            temporal_index,
            temporal_root
        )

        # Temporal facets explicitly disabled by the client
        # (searchConfig.temporalFacets, entries with "enabled": false),
        # designated by their canonical key -- `dublinCore.created`.
        # Same declarative semantics as excludeFacets below: a facet that
        # is not declared is still computed and returned, and the front
        # displays it with its default label. Declaring an entry therefore
        # only serves to customise it (label, order) or to exclude it.
        # Filtering happens HERE, after get_temporal_fields, so that its
        # lru_cache -- keyed on (es, index) -- stays effective.
        excluded_temporal_param = request.args.get("excludeTemporalFacets")

        if excluded_temporal_param:
            excluded_temporal = {
                t.strip()
                for t in excluded_temporal_param.split(",")
                if t.strip()
            }

            temporal_fields = [
                f for f in temporal_fields
                if temporal_key(f) not in excluded_temporal
            ]

        # Metadata facets (searchConfig.facets on the front side),
        # designated by their canonical key -- `dublinCore.creator`.
        # This mirrors the exact semantics of the front rendering, which is
        # an explicit EXCLUSION: a facet missing from the config is still
        # displayed. The client therefore sends the disabled facets, not
        # the enabled ones -- otherwise a partial config (e.g. cid.conf,
        # which only declares "collections": false) would make every other
        # facet disappear.
        excluded_param = request.args.get("excludeFacets")

        excluded_facets = set()

        if excluded_param:
            excluded_facets = {
                f.strip()
                for f in excluded_param.split(",")
                if f.strip()
            }

        # The "collections" facet does not come from SEARCH_FIELDS: it has
        # its own aggregation (global + terms), built further down.
        with_collections = "collections" not in excluded_facets

        # Same for the "resources" facet
        with_resources = RESOURCES_FACET not in excluded_facets

        # Fragment types and levels a fragment search is restricted to
        cite_types = [c.strip() for c in (request.args.get("citeType") or "").split(",") if c.strip()]

        try:
            levels = [int(l) for l in (request.args.get("level") or "").split(",") if l.strip()]
        except ValueError:
            return Response("level must be a comma-separated list of integers", status=400)

        if (cite_types or levels) and scope != "fragment":
            return Response("citeType and level require scope=fragment", status=400)

        # The query is the start of the fragments' title, taken literally (title_prefix.py)
        prefix = isinstance(request.args.get("prefix", False), str)

        # Fragments grouped under the passage they are read in, of these types (reading settings)
        edit_by_cite_type = [c.strip() for c in (request.args.get("editByCiteType") or "").split(",") if c.strip()]

        if (prefix or edit_by_cite_type) and scope != "fragment":
            return Response("prefix and editByCiteType require scope=fragment", status=400)


        query_param: str = request.args.get("query", None)
        if prefix:
            patterns = [{"type": "prefix", "value": query_param.strip()}] if (query_param or "").strip() else []
        else:
            patterns = extract_highlight_patterns(query_param)

        ranges: list[dict] = parse_range_parameter()

        foreign_fields = foreign_range_fields(ranges, scope)

        if foreign_fields:
            return Response(
                f"Range on {', '.join(foreign_fields)} not allowed at {scope} scope",
                status=400
            )

        filters_param = request.args.get("filters")
        collection_id: str = request.args.get("collectionId")

        collection_facet = []
        collections_param = request.args.get("collections")

        after_key = request.args.get("after")

        if collections_param:
            collection_facet = [
                c for c in collections_param.strip("[]").split(",")
                if c
            ]

        facets_param = request.args.get("facets")

        selected_facets = {}

        if facets_param:
            try:
                selected_facets = json.loads(facets_param)
            except json.JSONDecodeError:
                selected_facets = {}

        # Structure facets only exist at fragment scope, and not for passages read, which are listed
        # whatever the types of their children
        if scope != "fragment" or edit_by_cite_type:
            selected_facets = {k: v for k, v in selected_facets.items() if k not in STRUCTURE_FACETS}


        no_highlight = isinstance(request.args.get("no-highlight", False), str)

        # Pagination
        default_page_size = current_app.config["SEARCH_RESULT_PER_PAGE"]
        num_page = max(int(request.args.get('page[number]', 1)), 1)
        page_size = min(max(int(request.args.get('page[size]', default_page_size)), 1), MAX_PAGE_SIZE)

        # Tri

        default_sort = [
            {
                "temporal.temporal.dublincore.created_start": {
                    "order": "asc",
                    "missing": "_last",
                    # No document with dc:created in the index: sort on score instead of failing
                    "unmapped_type": "integer"
                }
            },
            {"_score": "desc"}
        ]


        sort_criteriae: list[dict] = []
        if "sort" in request.args:
            for criteria in request.args["sort"].split(','):
                sort_order = "asc"
                criteria = criteria.strip()
                if criteria.startswith('-'):
                    sort_order = "desc"
                    criteria = criteria[1:]
                if not criteria:
                    continue
                # Sort criteria mapped to sortable ES field
                # ES `.sort` order accented chars with their based letters
                # Dates are sorted against normalized temporal (start) bound, not the raw value
                try:
                    es_sort_field = (
                        resolve_fragment_sort_field(criteria)
                        if scope == "fragment"
                        else resolve_sort_field(criteria)
                    )
                except ValueError as e:
                    return Response(str(e), status=400)

                sort_criteriae.append({
                    es_sort_field: {
                        "order": sort_order,
                        # Missing metadata pushed to the end of sorted results
                        "missing": "_last"
                    }
                })

        r = {}

        collection_filters = []
        resource_facet_filters = []
        other_filters = []

        # Selected clause per metadata facet (canonical key), so a facet's own
        # aggregation can exclude it and count what each value would add.
        facet_clauses = {}

        try:

            # === CAS 3 : Fragment search, notice or full-text, one hit per fragment, or per resource
            # in full text grouped by resource. Facets on the fragment's own metadata and dates
            if scope == "fragment":
                print('\nFRAGMENT SEARCH')

                # A fragment carries the collections of its resource
                scope_filter = build_scope_filter(collection_id)

                body_query = {
                    "query": {
                        "bool": {
                            "must": [{"term": {"type.keyword": "fragment"}}],
                            "filter": [scope_filter]
                        }
                    },
                    "_source": [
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
                        "fragment_temporal"
                    ],
                    # Notice mode: no match on content, no_match_size gives a preview
                    "highlight": PREVIEW_HIGHLIGHT_CONFIG if prefix or not query_param else HIGHLIGHT_CONFIG,
                    # Ties (no query, equal scores) keep the document order
                    "sort": (sort_criteriae or [{"_score": "desc"}]) + [
                        CORPUS_ORDER_SORT,
                        {"resource_id": "asc"},
                        {"passage_id": "asc"}
                    ],
                    "from": (num_page - 1) * page_size,
                    "size": page_size,
                    "track_total_hits": True,
                    "track_scores": True,
                    "aggregations": {}
                }

                query_type = "fragment_notice" if no_highlight else "fulltext"

                level_filters = []
                if cite_types:
                    level_filters.append({"terms": {"citeType": cite_types}})
                if levels:
                    level_filters.append({"terms": {"level": levels}})

                prefix_fragments = []

                if prefix and query_param:
                    prefix_fragments = title_prefix_fragments(
                        current_app.elasticsearch,
                        index,
                        query_param,
                        [{"term": {"type.keyword": "fragment"}}, scope_filter] + level_filters
                    )
                    body_query["query"]["bool"]["must"].append(
                        {"ids": {"values": [f["_id"] for f in prefix_fragments]}}
                        if prefix_fragments
                        else {"match_none": {}}
                    )
                elif query_param:
                    body_query["query"]["bool"]["must"].extend(parse_query_param(query_param, query_type))
                else:
                    body_query["query"]["bool"]["must"].append({"match_all": {}})

                body_query["query"]["bool"]["filter"].extend(level_filters)

                # Facets without any value on these fragments are not returned
                body_query["aggregations"]["facet_presence"] = build_facet_presence_agg(
                    [{"term": {"type.keyword": "fragment"}}, scope_filter] + level_filters,
                    excluded_facets,
                    scope
                )

                if filters_param:
                    es_filters = parse_filters_param(filters_param)
                    if es_filters:
                        body_query["query"]["bool"]["filter"].extend(es_filters)

                structure_clauses = {}

                for facet_field, values in selected_facets.items():
                    if not values:
                        continue

                    if facet_field == RESOURCES_FACET:
                        clause = build_resource_facet_clause(values)
                        resource_facet_filters.append(clause)
                    elif facet_field in STRUCTURE_FACETS:
                        clause = build_structure_facet_clause(STRUCTURE_FACETS[facet_field], values)
                        structure_clauses[facet_field] = clause
                        other_filters.append(clause)
                    else:
                        clause = build_facet_clause(
                            get_facet_es_field(facet_field, scope),
                            values,
                            match_any=facet_field == "collections"
                        )

                        facet_clauses[facet_field] = clause

                        if facet_field == "collections":
                            collection_filters.append(clause)
                        else:
                            other_filters.append(clause)

                    body_query["query"]["bool"]["filter"].append(clause)

                base_must = body_query["query"]["bool"]["must"]
                base_filters = body_query["query"]["bool"]["filter"]

                body_query["aggregations"].update(
                    build_self_excluded_facet_aggs(
                        base_must, base_filters, facet_clauses, excluded_facets, scope
                    )
                )

                # citeType always, level when the search is restricted to some levels
                structure_facets = [
                    key for key in STRUCTURE_FACETS
                    if key not in excluded_facets and (key != "level" or levels) and not edit_by_cite_type
                ]

                for key in structure_facets:
                    own = structure_clauses.get(key)
                    body_query["aggregations"][f"{key}_fac"] = build_structure_facet_agg(
                        STRUCTURE_FACETS[key],
                        list(base_must),
                        [c for c in base_filters if c is not own]
                    )

                if with_resources:
                    # Counts fragments; the selected resources do not narrow their own facet
                    body_query["aggregations"]["resources_fac"] = build_resources_facet_agg(
                        list(base_must),
                        [scope_filter] + level_filters + other_filters + collection_filters
                    )

                if with_collections:
                    # Counts fragments; the selected collections do not narrow their own facet
                    body_query["aggregations"]["collections_fac"] = {
                        "global": {},
                        "aggs": {
                            "filtered": {
                                "filter": {
                                    "bool": {
                                        "must": list(base_must),
                                        "filter": [scope_filter] + level_filters + other_filters + resource_facet_filters
                                    }
                                },
                                "aggs": {
                                    "values": {
                                        "terms": {
                                            "field": "collection_facets",
                                            "size": FACET_SIZE
                                        },
                                        "aggs": FIRST_CORPUS_ORDER_AGG
                                    }
                                }
                            }
                        }
                    }

                body_query["aggregations"].update(
                    build_temporal_aggs(
                        temporal_fields,
                        base_must,
                        base_filters,
                        ranges,
                        iso_fields
                    )
                )

                # Undated fragments stay in the results, scored below dated ones
                if ranges:
                    body_query["query"]["bool"]["must"].extend(
                        [build_open_range(r) for r in ranges]
                    )

                # Grouped: the groups are paged here, the search only gives the facets
                if edit_by_cite_type:
                    body_query["size"] = 0

                # Full text with a term: the page lists resources, each with its matching fragments of
                # these types; the passages read (editByCiteType) keep their own grouping
                group_by_resource = bool(query_param) and not no_highlight and not prefix and not edit_by_cite_type

                if group_by_resource:
                    del body_query["highlight"]
                    body_query["collapse"] = {"field": "resource_id", "inner_hits": RESOURCE_INNER_HITS}
                    body_query["aggregations"]["resource_count"] = {
                        "cardinality": {"field": "resource_id", "precision_threshold": 40000}
                    }

                search_result = current_app.elasticsearch.search(index=index, body=body_query)

                warn_truncated_facets(search_result.get("aggregations"))

                groups = []
                page_groups = []
                group_count = 0

                # Grouped: the facets count passages read, {key: {id: count}}
                unit_counts = {}
                selections = selected_ids(selected_facets) if edit_by_cite_type else {}

                if edit_by_cite_type:
                    unit_clauses = resource_facet_filters + collection_filters
                    # Narrowed by more than the facets counted here
                    is_narrowed = bool(filters_param or ranges or any(
                        values for key, values in selected_facets.items() if key not in UNIT_FACET_KEYS
                    ))

                    # A resource or collection holds its passages read with their children
                    if not query_param and not is_narrowed:
                        # Every passage read, paged by Elasticsearch, with all its children
                        page_groups, group_count = browse_edit_units(
                            current_app.elasticsearch, index, body_query["query"], edit_by_cite_type, num_page, page_size
                        )
                        unit_counts = browse_facet_counts(
                            current_app.elasticsearch, index, body_query["query"], edit_by_cite_type
                        )
                        # A selected facet is counted without its own selection
                        for key, own_clauses in ((RESOURCES_FACET, resource_facet_filters), ("collections", collection_filters)):
                            if key in selections:
                                unit_counts[key] = browse_facet_counts(
                                    current_app.elasticsearch, index, {"bool": {
                                        "must": body_query["query"]["bool"]["must"],
                                        "filter": [
                                            clause for clause in body_query["query"]["bool"]["filter"]
                                            if not any(clause is own for own in own_clauses)
                                        ]
                                    }}, edit_by_cite_type, [key]
                                )[key]
                    else:
                        # The fragments of the query but the selections of the facets counted here; a full-text
                        # query tells, without scoring it, which fragments it finds in their own description
                        notice_clauses = [{"constant_score": {
                            "filter": {"bool": {"must": parse_query_param(query_param, "fragment_notice")}},
                            "boost": 0,
                            "_name": NOTICE_QUERY_NAME
                        }}] if query_param and not prefix else []
                        candidates = prefix_fragments if prefix and query_param and not is_narrowed else scan(
                            current_app.elasticsearch, index, {"bool": {
                                "must": body_query["query"]["bool"]["must"],
                                "filter": [
                                    clause for clause in body_query["query"]["bool"]["filter"]
                                    if not any(clause is own for own in unit_clauses)
                                ],
                                "should": notice_clauses
                            }}
                        )
                        groups = sort_edit_units(group_by_edit_unit(
                            [fragment for fragment in candidates if is_selected(fragment, selections)], edit_by_cite_type
                        ), sort_criteriae)
                        page_groups = groups[(num_page - 1) * page_size: num_page * page_size]
                        group_count = len(groups)
                        unit_counts = count_units_by_facet(candidates, edit_by_cite_type, selections, UNIT_FACET_KEYS)

                # Grouped full text: the passages of the page are asked again for their highlight
                group_highlights = {}
                if page_groups and not no_highlight:
                    page_ids = [
                        fragment["_id"]
                        for group in page_groups
                        for fragment in ([group["unit"]] if group["matched"] else []) + group["children"]
                        if fragment.get("_id")
                    ]
                    highlighted = current_app.elasticsearch.search(index=index, body={
                        "query": {"bool": {
                            "must": body_query["query"]["bool"]["must"],
                            "filter": [{"ids": {"values": page_ids}}]
                        }},
                        "_source": False,
                        "size": len(page_ids),
                        "highlight": body_query["highlight"],
                    })
                    group_highlights = {
                        hit["_id"]: hit.get("highlight", {}).get("content") or []
                        for hit in highlighted["hits"]["hits"]
                    }

                def group_hit(fragment):
                    hit = fragment_hit(fragment, resource_titles)
                    if group_highlights:
                        hit["highlight"] = {"content": group_highlights.get(fragment.get("_id")) or []}
                    return hit

                resource_titles = get_resource_titles(
                    resource_index,
                    {hit["_source"].get("resource_id") for hit in search_result["hits"]["hits"]}
                    | {group["unit"].get("resource_id") for group in page_groups}
                )

                results = [
                    {
                        **fragment_hit(hit["_source"], resource_titles),
                        "highlight": {
                            "content": hit.get("highlight", {}).get("content") or []
                        }
                    }
                    for hit in search_result["hits"]["hits"]
                ]

                facets = extract_searchfield_facets(
                    search_result["aggregations"],
                    excluded_facets,
                    scope
                )

                present_facets = present_facet_keys(search_result["aggregations"]["facet_presence"])
                facets = {key: values for key, values in facets.items() if key in present_facets}

                if with_resources:
                    facets[RESOURCES_FACET] = extract_resources_facet(search_result["aggregations"], resource_index)

                for key in structure_facets:
                    values = extract_structure_facet(search_result["aggregations"][f"{key}_fac"])
                    if values:
                        facets[key] = values

                if with_collections:
                    facets["collections"] = []

                    for bucket in search_result["aggregations"]["collections_fac"]["filtered"]["values"]["buckets"]:
                        coll_id, _, label = bucket["key"].partition("###")

                        facets["collections"].append({
                            "id": coll_id,
                            "label": label or coll_id,
                            "count": bucket["doc_count"],
                            "facet_key": bucket["key"],
                            "corpus_order": first_corpus_order(bucket)
                        })

                # Grouped: passages read instead of fragments, a selected value kept at 0
                for key, counts in unit_counts.items():
                    if key in facets:
                        facets[key] = [
                            {**value, "count": counts.get(value["id"], 0)}
                            for value in facets[key]
                            if counts.get(value["id"]) or value["id"] in selections.get(key, set())
                        ]

                r = {
                    "data": results,
                    "total_count": search_result["hits"]["total"]["value"],
                    "facets": facets,
                    "page": num_page,
                    "page_size": page_size,
                    "highlight_patterns": patterns,
                    "temporal": extract_temporal_facets(
                        search_result["aggregations"],
                        temporal_fields,
                        iso_fields
                    )
                }

                if edit_by_cite_type:
                    # A group: the passage read, its score and where it is found, and its matching children in "hits"
                    r["buckets"] = [
                        {
                            **group_hit(group["unit"]),
                            "matched": group["matched"],
                            "score": group.get("score"),
                            "matchedIn": group.get("matchedIn"),
                            "hits": [group_hit(child) for child in group["children"]]
                        }
                        for group in page_groups
                    ]
                    r["bucket_count"] = group_count

                if group_by_resource:
                    page_hits = search_result["hits"]["hits"]
                    resources = {}

                    if page_hits:
                        resource_result = current_app.elasticsearch.search(index=resource_index, body={
                            "query": {"ids": {"values": [hit["_source"]["resource_id"] for hit in page_hits]}},
                            "_source": ["resource_id", "resource_metadata", "temporal", "collections"],
                            "size": len(page_hits)
                        })
                        resources = {
                            hit["_source"]["resource_id"]: hit["_source"]
                            for hit in resource_result["hits"]["hits"]
                        }

                    r["buckets"] = [
                        {
                            **resource_bucket(
                                resources.get(hit["_source"]["resource_id"], {"resource_id": hit["_source"]["resource_id"]}),
                                hit["inner_hits"]["fragments"]["hits"]["hits"]
                            ),
                            "path_ids": hit["_source"].get("path_ids", [])
                        }
                        for hit in page_hits
                    ]
                    r["bucket_count"] = int(search_result["aggregations"]["resource_count"]["value"])

            # === CAS 1 : Recherche simple sur ressources filtrée par collection ===
            elif no_highlight:
                print('\nRESOURCE SEARCH')

                scope_filter = build_scope_filter(collection_id)

                body_query = {
                    "query": {
                        "bool": {
                            "must": [{"term": {"type.keyword": "Resource"}}],
                            "filter": [scope_filter]
                        }
                    },
                    "_source": [
                        "resource_metadata",
                        "temporal"
                    ],
                    "sort": (sort_criteriae or [{"_score": "desc"}]) + [CORPUS_ORDER_SORT],
                    "from": (num_page - 1) * page_size,
                    "size": page_size,
                    "track_total_hits": True,
                    "aggregations": {
                    }
                }

                # Facets without any value on the resources of the collection are not returned
                body_query["aggregations"]["facet_presence"] = build_facet_presence_agg(
                    [{"term": {"type.keyword": "Resource"}}, scope_filter],
                    excluded_facets
                )

                # Ajouter la clause terme de la notice
                if query_param:
                    body_query["query"]["bool"]["must"].extend(parse_query_param(query_param, "notice"))
                else:
                    body_query["query"]["bool"]["must"].append({"match_all": {}})

                # Ajouter les filtres
                if filters_param:
                    es_filters = parse_filters_param(filters_param)
                    if es_filters:
                        body_query["query"]["bool"].setdefault("filter", []).extend(es_filters)

                if selected_facets:
                    for facet_field, values in selected_facets.items():
                        if not values:
                            continue

                        if facet_field == RESOURCES_FACET:
                            clause = build_resource_facet_clause(values)
                            resource_facet_filters.append(clause)
                            body_query["query"]["bool"].setdefault("filter", []).append(clause)
                            continue

                        es_field = get_facet_es_field(facet_field)
                        clause = build_facet_clause(
                            es_field,
                            values,
                            match_any=facet_field == "collections"
                        )

                        facet_clauses[facet_field] = clause

                        if facet_field == "collections":
                            collection_filters.append(clause)
                            body_query["query"]["bool"].setdefault("filter", []).append(clause)
                        else:
                            other_filters.append(clause)
                            body_query["query"]["bool"].setdefault("filter", []).append(clause)

                coll_agg = {
                    "collections_fac": {
                        "global": {},
                        "aggs": {
                            "filtered": {
                                "filter": {
                                    "bool": {
                                        "must": body_query["query"]["bool"]["must"],
                                        "filter": [scope_filter] + other_filters + resource_facet_filters
                                    }
                                },
                                "aggs": {
                                    "values": {
                                        "terms": {
                                            "field": "collection_facets",
                                            "size": FACET_SIZE
                                        },
                                        "aggs": FIRST_CORPUS_ORDER_AGG
                                    }
                                }
                            }
                        }
                    }
                }
                base_must = body_query["query"]["bool"]["must"]
                base_filters = body_query["query"]["bool"]["filter"]

                body_query["aggregations"].update(
                    build_self_excluded_facet_aggs(
                        base_must, base_filters, facet_clauses, excluded_facets
                    )
                )

                if with_collections:
                    body_query["aggregations"].update(coll_agg)

                if with_resources:
                    # The selected resources do not narrow their own facet
                    body_query["aggregations"]["resources_fac"] = build_resources_facet_agg(
                        body_query["query"]["bool"]["must"],
                        [scope_filter] + other_filters + collection_filters
                    )

                body_query["aggregations"].update(
                    build_temporal_aggs(
                        temporal_fields,
                        base_must,
                        base_filters,
                        ranges,
                        iso_fields
                    )
                )

                if ranges:
                    body_query["query"]["bool"]["must"].extend(
                        [build_open_range(r) for r in ranges]
                    )

                search_result = current_app.elasticsearch.search(index=resource_index, body=body_query)

                warn_truncated_facets(search_result.get("aggregations"))
                print('\nbody_query')
                print(body_query)


                print('\nsearch_result["aggregations"]')
                #print(search_result)
                collection_facets = []

                collections_buckets = []

                if with_collections:
                    collections_buckets = (
                        search_result["aggregations"]["collections_fac"]
                        ["filtered"]["values"]["buckets"]
                    )

                for bucket in collections_buckets:
                    try:
                        coll_id, label = bucket["key"].split("###", 1)
                    except ValueError:
                        coll_id = bucket["key"]
                        label = bucket["key"]

                    collection_facets.append({
                        "id": coll_id,
                        "label": label,
                        "count": bucket["doc_count"],
                        "facet_key": bucket["key"],
                        "corpus_order": first_corpus_order(bucket)
                    })

                temporal_facets = extract_temporal_facets(
                    search_result["aggregations"],
                    temporal_fields,
                    iso_fields
                )


                results = [
                    {
                        "resource_id": hit["_id"],
                        **hit["_source"].get("resource_metadata", {}),
                        "temporal": unflatten_dict({
                            key.removeprefix("temporal."): value
                            for key, value in hit["_source"].get("temporal", {}).items()
                        }),
                    }
                    for hit in search_result["hits"]["hits"]
                ]

                facets = {
                    **extract_searchfield_facets(
                        search_result["aggregations"],
                        excluded_facets
                    )
                }

                present_facets = present_facet_keys(search_result["aggregations"]["facet_presence"])
                facets = {key: values for key, values in facets.items() if key in present_facets}

                if with_collections:
                    facets["collections"] = collection_facets

                if with_resources:
                    facets[RESOURCES_FACET] = extract_resources_facet(search_result["aggregations"], resource_index)

                r = {
                    "data": results,
                    "total_count": search_result["hits"]["total"]["value"],
                    "facets": facets,
                    "highlight_patterns": patterns,
                    "temporal": temporal_facets
                }

            # === CAS 2 : Full-text search grouped by resource ===
            # Fragments only carry resource_id: the text query runs on the
            # fragments, facets, filters, sort and pagination on RESOURCE_INDEX
            else:
                print('\nHIGHLIGHTS SEARCH')

                fragment_query = {
                    "bool": {
                        "must": [{"term": {"type.keyword": "fragment"}}] + (
                            parse_query_param(query_param, "fulltext")
                            if query_param
                            else [{"match_all": {}}]
                        ),
                        # A fragment carries the collections of its resource: the scope
                        # needs no lookup in RESOURCE_INDEX
                        "filter": [build_scope_filter(collection_id)]
                    }
                }

                resource_filters = []

                if filters_param:
                    for clause in parse_filters_param(filters_param):
                        if is_resource_filter(clause):
                            resource_filters.append(clause)
                        else:
                            fragment_query["bool"]["filter"].append(clause)

                for facet_field, values in selected_facets.items():
                    if not values:
                        continue

                    if facet_field == RESOURCES_FACET:
                        clause = build_resource_facet_clause(values)
                        resource_facet_filters.append(clause)
                        resource_filters.append(clause)
                        continue

                    clause = build_facet_clause(
                        get_facet_es_field(facet_field),
                        values,
                        match_any=facet_field == "collections"
                    )

                    facet_clauses[facet_field] = clause

                    if facet_field == "collections":
                        collection_filters.append(clause)
                    else:
                        other_filters.append(clause)

                    resource_filters.append(clause)

                # 1. Resources having matching fragments
                resource_hits = collect_resource_hits(index, fragment_query)
                hit_ids = {"ids": {"values": list(resource_hits)}}

                # 2. Resources: facets, sort and pagination
                body_query = {
                    "query": {
                        # Relevance of a resource = score of its best fragment, as with collapse
                        "script_score": {
                            "query": {
                                "bool": {
                                    "filter": [hit_ids] + resource_filters,
                                    # Undated resources stay in the results, scored below dated ones
                                    "must": [build_open_range(r) for r in ranges]
                                }
                            },
                            "script": {
                                "source": "params.scores[doc['resource_id'].value] + _score",
                                "params": {
                                    "scores": {rid: score for rid, (_, score) in resource_hits.items()}
                                }
                            }
                        }
                    },
                    "_source": [
                        "resource_id",
                        "resource_metadata",
                        "temporal",
                        "collections"
                    ],
                    # tri par défaut = date puis score ; sinon les critères demandés
                    "sort": (sort_criteriae if sort_criteriae else default_sort) + [CORPUS_ORDER_SORT],
                    "from": (num_page - 1) * page_size,
                    "size": page_size,
                    "track_total_hits": True,
                    "track_scores": True,
                    "aggregations": {
                        # Fragments of the resources kept by the filters
                        "fragment_count": {
                            "sum": {
                                "script": {
                                    "source": "params.counts[doc['resource_id'].value]",
                                    "params": {
                                        "counts": {rid: count for rid, (count, _) in resource_hits.items()}
                                    }
                                }
                            }
                        },
                        # Facets without any value on the resources of the collection are not returned
                        "facet_presence": build_facet_presence_agg(
                            [{"term": {"type.keyword": "Resource"}}, build_scope_filter(collection_id)],
                            excluded_facets
                        )
                    }
                }

                body_query["aggregations"].update(
                    build_self_excluded_facet_aggs(
                        [build_open_range(r) for r in ranges],
                        [hit_ids] + resource_filters,
                        facet_clauses,
                        excluded_facets
                    )
                )

                if with_collections:
                    # The selected collections do not narrow their own facet
                    body_query["aggregations"]["collections"] = {
                        "global": {},
                        "aggs": {
                            "filtered": {
                                "filter": {
                                    "bool": {
                                        "filter": [hit_ids] + other_filters + resource_facet_filters
                                    }
                                },
                                "aggs": {
                                    "values": {
                                        "terms": {
                                            "field": "collection_facets",
                                            "size": FACET_SIZE
                                        },
                                        "aggs": FIRST_CORPUS_ORDER_AGG
                                    }
                                }
                            }
                        }
                    }

                if with_resources:
                    # The selected resources do not narrow their own facet
                    body_query["aggregations"]["resources_fac"] = build_resources_facet_agg(
                        [],
                        [hit_ids] + other_filters + collection_filters
                    )

                body_query["aggregations"].update(
                    build_temporal_aggs(
                        temporal_fields,
                        [],
                        [hit_ids] + resource_filters,
                        ranges,
                        iso_fields
                    )
                )

                search_result = current_app.elasticsearch.search(index=resource_index, body=body_query)

                warn_truncated_facets(search_result.get("aggregations"))

                # 3. Highlighted fragments of the page's resources
                page_ids = [hit["_source"]["resource_id"] for hit in search_result["hits"]["hits"]]
                fragments_by_resource = {}

                if page_ids:
                    fragment_result = current_app.elasticsearch.search(index=index, body={
                        "query": {
                            "bool": {
                                "must": fragment_query["bool"]["must"],
                                "filter": fragment_query["bool"]["filter"] + [{"terms": {"resource_id": page_ids}}]
                            }
                        },
                        "_source": ["resource_id"],
                        "collapse": {
                            "field": "resource_id",
                            "inner_hits": RESOURCE_INNER_HITS
                        },
                        "size": len(page_ids)
                    })

                    for hit in fragment_result["hits"]["hits"]:
                        fragments_by_resource[hit["_source"]["resource_id"]] = (
                            hit["inner_hits"]["fragments"]["hits"]["hits"]
                        )

                collection_facets = []

                collections_buckets = []

                if with_collections:
                    collections_buckets = (
                        search_result["aggregations"]["collections"]
                        ["filtered"]["values"]["buckets"]
                    )

                for bucket in collections_buckets:
                    try:
                        coll_id, label = bucket["key"].split("###", 1)
                    except ValueError:
                        coll_id = bucket["key"]
                        label = bucket["key"]
                    collection_facets.append({
                        "id": coll_id,
                        "label": label,
                        "count": bucket["doc_count"],
                        "facet_key": bucket["key"],
                        "corpus_order": first_corpus_order(bucket)
                    })

                if collection_facet:
                    collection_facets = [
                        f for f in collection_facets if f["facet_key"] not in collection_facet
                    ]

                grouped_results = []

                for hit in search_result["hits"]["hits"]:
                    rep_source = hit["_source"]
                    inner_hits_list = fragments_by_resource.get(rep_source.get("resource_id"))
                    if not inner_hits_list:
                        continue

                    grouped_results.append(resource_bucket(rep_source, inner_hits_list))

                temporal_facets = extract_temporal_facets(
                    search_result["aggregations"],
                    temporal_fields,
                    iso_fields
                )

                facets = {
                    **extract_searchfield_facets(
                        search_result["aggregations"],
                        excluded_facets
                    )
                }

                present_facets = present_facet_keys(search_result["aggregations"]["facet_presence"])
                facets = {key: values for key, values in facets.items() if key in present_facets}

                if with_collections:
                    facets["collections"] = collection_facets

                if with_resources:
                    # A resource counts its matching fragments, not itself
                    facets[RESOURCES_FACET] = [
                        {**value, "count": resource_hits.get(value["id"], (value["count"], None))[0]}
                        for value in extract_resources_facet(search_result["aggregations"], resource_index)
                    ]

                r = {
                    "buckets": grouped_results,
                    "facets": facets,
                    "bucket_count": search_result["hits"]["total"]["value"],
                    "total_count": int(search_result["aggregations"]["fragment_count"]["value"]),
                    "page": num_page,
                    "page_size": page_size,
                    "highlight_patterns": patterns,
                    "temporal": temporal_facets
                }

            # Collection index check common to 3 possible responses:
            # None when no collection_id has been provided, which is irrelevant
            r["collection_indexed"] = (
                is_collection_indexed(resource_index, collection_id)
                if collection_id
                else None
            )

            # The collections facet only offers the sub-collections of the searched one
            collections_facet = r.get("facets", {}).get("collections")
            if collection_id and collections_facet is not None:
                sub_collections = without_collection_ancestors(
                    collections_facet, get_collection_and_ancestors(index, collection_id)
                )
                if sub_collections:
                    r["facets"]["collections"] = sub_collections
                else:
                    del r["facets"]["collections"]

            r["scope"] = scope
            r["duration"] = float('%.4f' % (time.time() - start_time))

        except Exception as e:
            return Response(str(e), status=400)

        return Response(
            json.dumps(r, indent=2, ensure_ascii=False),
            status=200,
            content_type="application/json; charset=utf-8",
            headers={"Access-Control-Allow-Origin": "*"}
        )