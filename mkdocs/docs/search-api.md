# Search API

```bash
dots-api [--config local|staging|prod]
```

The Flask application listens on **port 5003**, on `localhost`, with debug enabled. On servers it is
served through uWSGI as `flask_app:flask_app`, and the `SERVER_ENV_CONFIG` environment variable
overrides `--config`.

Smoke test:

```
http://localhost:5003/api/1.0/search?query=*&index=dots_fragments
```

## The endpoint

A single route is exposed:

```
GET /api/1.0/search
```

Responses are `application/json; charset=utf-8` with `Access-Control-Allow-Origin: *`. Errors return
**HTTP 400** with the exception text as the body.

## Two modes

The `no-highlight` parameter is a **mode switch**:

=== "Full-text mode (default)"

    `no-highlight` absent. Runs in three requests, since passages only carry the `resource_id` of
    their resource:

    1. the text query on the passages lists the matching resources, with their number of matching
       passages and the score of their best passage (composite aggregation, not capped);
    2. `RESOURCE_INDEX` applies the facets, filters and date ranges to these resources, counts the
       facets, sorts and paginates; a resource scores as its best passage;
    3. the passages of the page's resources are collapsed by `resource_id` with `inner_hits` named
       `fragments`, and `content` is highlighted with the **`fvh`** highlighter (`<mark>` tags,
       `fragment_size: 80`, `number_of_fragments: 100`, `fragment_offset: 25`, `no_match_size: 50`).

    Response: `{buckets, facets, bucket_count, total_count, page, page_size, highlight_patterns, temporal}`.

=== "Notice mode"

    `no-highlight` present. Returns resource records rather than highlighted fragments.

    Response: `{data, total_count, facets, highlight_patterns, temporal}`, where each `data` item is a
    `resource_id` plus flattened `resource_metadata` and unflattened `temporal`.

!!! warning "Presence, not value"
    The switch tests whether the parameter is a string, so **`no-highlight=false` also enables notice
    mode**. Omit the parameter entirely to stay in full-text mode.

Both responses also carry `collection_indexed`, the `scope` used and a `duration` in seconds.

## Resource or fragment scope

Two parameters combine into four searches:

- **`scope`** sets the level: the documents searched, the metadata and dates used to filter, facet
  and sort, and the shape of the results;
- **`no-highlight`** only sets what the query reads: the description (notice mode) or the text
  (full-text mode).

| | `scope=resource` (default) | `scope=fragment` |
|---|---|---|
| **Notice** (`no-highlight`) | Resource records (above). | Fragments, queried on `title`, `fragment_metadata.dublincore.title`, `fragment_metadata.extensions.name`. |
| **Full-text** | Fragments grouped by resource (above). | Fragments, queried on `content` and `title`, highlighted, grouped by resource. |
| Metadata and dates | `resource_metadata`, `temporal` | `fragment_metadata`, `fragment_temporal` |
| Results | `data` (notice) or `buckets` (full-text) | `data` (notice), `buckets` (full-text with a query) |

The two levels never mix. A resource search uses no fragment metadata or date, and a fragment search
no resource metadata or date, whether for filtering, facets or sorting. The only resource data in a
fragment search is the collection perimeter (`collectionId`, `collections` facet) and the resource
title and collections returned for display.

At fragment scope:

- **full-text results with a query** are grouped by resource: the fragments are collapsed by
  `resource_id`, as at resource scope, but filtered by `citeType` and `level` and faceted on their
  own metadata. `buckets` holds one item per resource of the page (`resource_id`, flattened
  `resource_metadata`, `temporal`, `collection_ids`, `path_ids`) with its matching fragments in
  `hits` (at most 100, with `highlight.content`); `bucket_count` counts the resources and
  `total_count` the fragments. Not with `prefix` or `editByCiteType`, which have their own lists;
- **other results** are a flat list, so sorting and pagination apply to fragments: `sort=dublinCore.date`
  lists the acts from the oldest to the most recent, and `total_count` counts fragments. Each item
  carries `passage_id`, `title`, `level`, `citeType`, `ancestors`, its `metadata`
  (`fragment_metadata`), its unflattened `temporal`, `highlight.content`, and, for display,
  `resource_id`, `resource_title`, `path_ids`, `corpus_order` and `collection_facets`;
- **the default sort** is the score, then the corpus order (`corpus_order`), which also breaks ties
  after an explicit `sort`: without a query, fragments come in the order of the corpus;
- **metadata facets** are the same facets as at resource scope, read in `fragment_metadata` and
  counting fragments; `facets={"dublinCore.language": ["lat"]}` filters on the fragment's language.
  As at resource scope, a facet that no fragment of the perimeter carries is not returned.
  The `collections` facet also counts fragments;
- **temporal facets** are discovered under `fragment_temporal.*`, so their `start_field` /
  `end_field` point there and the front-end sends its ranges back on those fields;
- **undated fragments are kept, after the dated ones.** As at resource scope, a date range is open:
  a fragment without the date still matches, but each satisfied range adds to its score. Without a
  text query the order is strict; with one, a very relevant undated fragment can still rank above a
  weakly relevant dated one. An explicit `sort` replaces this order;
- **notice mode** has no match in `content`: `highlight.content` holds its first 50 characters as a
  preview (`no_match_size`), 300 with `prefix` (below) or without `query`.

A `range[...]` on the dates of the other level (`fragment_temporal.*` at resource scope,
`temporal.*` at fragment scope), a `sort` criterion that only exists for resources (`title`,
`resource_metadata.*`) at fragment scope, and an unknown `scope` return **HTTP 400**. The client
resets its date ranges and sort when the scope changes.

### Fragment types and levels

At fragment scope, `citeType` and `level` restrict the results to some fragment types and levels,
comma-separated for several (`citeType=partie,acte`, `level=1`). Both can be combined. They are
refused at resource scope (**HTTP 400**), as is a `level` that is not an integer.

Two facets describe the fragment structure, at fragment scope only:

- `citeType`, the fragment types of the results, always computed;
- `level`, their levels, computed when the `level` parameter restricts the search.

Like `resources`, their values are `value###value` facet keys, selected through `facets`
(`{"citeType": ["acte###acte"]}`) with OR logic, and each one is counted against every clause but its own
selection. A structure facet with a single value offers no choice and is not returned.

```json
"citeType": [
  {"id": "acte", "label": "acte", "count": 13255, "facet_key": "acte###acte"},
  {"id": "partie", "label": "partie", "count": 199, "facet_key": "partie###partie"}
]
```

### Title prefix and grouping by edited passage

At fragment scope, **`prefix`** (a flag, like `no-highlight`) reads `query` as the start of the
fragments' title or of one of their other forms (`dublinCore.alternative` of the DTS navigation,
indexed as `fragment_metadata.dublincore.alternative`: `forestu` finds the FORESTA sub-entry whose
forms are Foreste and Forestus), taken literally: no operator, no wildcard (`feu*` finds nothing). Titles and query
are compared once folded: lowercase, accents and ligatures folded (`Æ` as `ae`), the leading
numbering left out (`1. FODRA Plumbi` starts with `fodra`). `u`/`v` and `i`/`j` are not equivalent.
Elasticsearch gives the candidates, a title word starting with each query word, and the start of
the whole title is checked by the API (`dots_es/api/title_prefix.py`): no index field is needed.
The fragments are listed in corpus order, each with the first 300 characters of its content in
`highlight.content` as a preview, and its `ancestors` (Ducange: the entry of a sub-entry).

**`editByCiteType`** (comma-separated types, the reading setting of the same name)
groups the fragments under the passage they are read in: the fragment itself when of one of these
types, else its nearest such ancestor. The response then carries `buckets`, one per passage, in
corpus order and paged by `page[...]`: the passage (`matched` tells if its own title matches; a
passage found by its children only is described by their `ancestors`) and its matching children in
`hits`. `bucket_count` counts the passages, `total_count` the matching fragments, `data` is empty.

```
?query=feu&scope=fragment&collectionId=ducange&citeType=entry,sous-vedette&no-highlight&prefix&editByCiteType=entry
→ FELTRUM (matched: false, hits: Feutrum, Feutrum, Feutre), FEU (matched: true, hits: []), …
```

Without `query`, `editByCiteType` lists every passage of these types, paged by Elasticsearch, each
with all its children in `hits` (Ducange: 90,388 entries, about 0.1 s a page); a facet, filter or
date range then groups the fragments it keeps, as above.

Grouped, the `resources` and `collections` facets count passages read rather than fragments
(Ducange without query: 90,388 entries over the letters). The `citeType` and `level` facets are
neither returned nor applied: the passages are listed whatever the types of their children. Other
facets still count fragments.

With a full-text `query`, `editByCiteType` groups its fragments the same way. Each passage tells
where it is found at best in `matchedIn`: `notice` (its own title or forms, the fields of a notice
search of fragments), `children` (the title or forms of one of its children), `content` (the text
only); its `score` sums the scores of its matching fragments (`null` without query). Without `sort`,
the passages come by `matchedIn`, then by score, ties in corpus order; `sort=corpus_order` (or
`-corpus_order`) restores the corpus order. A `sort` criterion is read on the passage itself, a title
folded like the prefix search; a passage without its value comes last. `prefix` and
`editByCiteType` are refused at resource scope (**HTTP 400**). Every matching fragment is read on each request: a one-letter query reads
about 12,000 fragments of Ducange (about 1 s).

### Corpus order

Resources and fragments carry `corpus_order`, the position of each collection in its parent, then of
the resource, then, on fragments, of the fragment in its resource, as six-digit segments
(`000001/000003/000024/000001`). Sorting on it (`sort=corpus_order`) lists them in the order of the
corpus, as the tables of contents show it; it is also the last resort of every sort.

The values of the `collections` and `resources` facets carry the smallest `corpus_order` of their
documents, so that a client can list them in corpus order.

## Highlight patterns

`highlight_patterns` lists the terms the query searches in the text, for the client to mark the
passage it opens (`dots_es/api/highlight_patterns.py`). They follow the `query_string` syntax:

| Query | Pattern |
|---|---|
| `abbatia`, `+abbatia`, `content:abbatia` | `{"type": "word", "value": "abbatia"}` |
| `"in feudum dare"` | `{"type": "phrase", ...}`; with a proximity (`"feudum dare"~3`), one `word` per word |
| `feud*` | `{"type": "prefix", "value": "feud"}` |
| `fe?d*m`, `*dum` | `{"type": "wildcard", "value": "fe?d*m"}` |
| `feudum~`, `feudum~1` | `{"type": "fuzzy", "value": "feudum", "distance": 2}` (1) |
| `/feud.m/` | `{"type": "regexp", "value": "feud.m"}`, matched against whole words |

`AND`, `OR`, `&&`, `||`, groups and boosts (`^2`) give no pattern of their own. A negated clause
(`NOT x`, `-x`, `!x`, `NOT (x OR y)`), a range and a field other than `content` and `title` give
none. A title prefix search gives a single `prefix` pattern, the query as typed. The client compares
folded forms, as the index: case, accents and ligatures do not count.

## Query parameters

| Parameter | Default | Effect |
|---|---|---|
| `index` | `FRAGMENT_INDEX` | Elasticsearch index of the passages. |
| `resourceIndex` | `RESOURCE_INDEX` | Elasticsearch index of the resources. |
| `query` | `match_all` | Supports exact phrases, `AND`/`OR`/`NOT`, `*` and `?` wildcards, and `field:value` with aliases. Default operator is `AND`, wildcards are analyzed. The available field aliases differ between the two modes. |
| `no-highlight` | absent | Mode switch, see above. |
| `scope` | `resource` | `resource` or `fragment`, see [above](#resource-or-fragment-scope). |
| `collectionId` | none | Scopes the search to a collection subtree; also drives `collection_indexed` in the response. |
| `collections` | none | `[a,b]` list of collection keys to **remove** from the returned collection facets. |
| `facets` | none | JSON object `{canonical_key: [values]}` of selected facet values. `collections`, `resources`, `citeType` and `level` use OR logic; every other facet uses AND. |
| `citeType` | none | Fragment types listed at fragment scope, see [Fragment types and levels](#fragment-types-and-levels). |
| `level` | none | Fragment levels listed at fragment scope, same section. |
| `prefix` | absent | At fragment scope, `query` is the start of the title, see [Title prefix](#title-prefix-and-grouping-by-edited-passage). |
| `editByCiteType` | none | With `prefix` or without `query`, fragments grouped under the passage they are read in, same section. |
| `excludeFacets` <sup>*</sup> | none | Comma-separated canonical keys not to compute or return. `collections`, `resources`, `citeType` and `level` are valid values. |
| `excludeTemporalFacets` <sup>*</sup> | none | Same, for temporal range facets. |
| `range[<field>]` | none | Repeated-key syntax, e.g. `range[temporal.temporal.dublincore.created_start]=gte:1200,lte:1300`. Operators: `gt`, `gte`, `lt`, `lte`. See [Date ranges](#date-ranges). |
| `filters` | none | `field:value1\|value2,field2:value3` — one clause per comma, values within a field joined with `OR`. Each clause becomes a `query_string` restricted to that field. |
| `page[number]` | `1` | Offset pagination. |
| `page[size]` | `SEARCH_RESULT_PER_PAGE` (200) | From 1 to `MAX_PAGE_SIZE` (200); a value outside is brought back within these bounds. |
| `sort` | `dublinCore.created` ascending, then `_score` descending (resource full text); `_score` elsewhere, passages grouped by `editByCiteType` by `matchedIn` then by the sum of their fragments' scores; `corpus_order` last | Comma-separated criteria; a `-` prefix means descending. Missing values sort last. |

<sup>*</sup> These two parameters exist mainly for the
[dots-vue](https://github.com/dots-suite/dots-vue) front-end and the per-collection settings it
reads. You rarely build them by hand: see [Using custom settings](custom-settings.md), and the
example repository [dots-vue-demo-settings](https://github.com/dots-suite/dots-vue-demo-settings).

!!! tip "`filters` versus `facets`"
    Both narrow the result set, but they are not interchangeable. `facets` takes a JSON object keyed
    by **canonical** metadata keys and is what the front-end sends when a user ticks a facet value;
    `filters` is a compact string form resolved directly against **Elasticsearch field names**, which
    makes it handy for hand-written queries and debugging.

    ```
    filters=resource_metadata.dublincore.creator:Molière|Racine
    ```

## Date ranges

Each temporal facet in the `temporal` part of the response gives the fields to filter on:

```json
{
  "key": "dublinCore.date",
  "start_field": "fragment_temporal.temporal.dublincore.date_start",
  "end_field": "fragment_temporal.temporal.dublincore.date_end",
  "min": 528,
  "max": 1715,
  "start_field_iso": "fragment_temporal.temporal.dublincore.date_start_iso",
  "end_field_iso": "fragment_temporal.temporal.dublincore.date_end_iso",
  "min_iso": "0528-01-01",
  "max_iso": "1715-07-22"
}
```

The `*_iso` keys are only present when the index holds ISO bounds for that facet.

- **Year bounds** (`start_field`, `end_field`) take integers.
- **ISO bounds** (`start_field_iso`, `end_field_iso`) take `YYYY`, `YYYY-MM` or `YYYY-MM-DD`, with a
  leading `-` before year 1. Each value is rounded to its own precision, so `lte:1241-03` reaches
  31 March 1241 and `gte:1241` starts on 1 January. Any other value returns **HTTP 400**.

A period is matched by **overlap**: send `lte` on the start field and `gte` on the end field.

```
range[fragment_temporal.temporal.dublincore.date_start_iso]=lte:1241-03
range[fragment_temporal.temporal.dublincore.date_end_iso]=gte:1241-03
```

This matches the acts of March 1241, and also an act dated only "1241", whose year overlaps March.

## Facets

Facet aggregations are generated from the [search field registry](search-fields.md): one `terms`
aggregation per non-range `KEYWORD` field declared with `facet=True`. At resource scope it runs on
`RESOURCE_INDEX`, one document per resource, so its `doc_count` is the **exact number of resources**;
at fragment scope it counts fragments.

Every facet counts, for each of its values, the documents matching the query and the other selected
facets, **ignoring its own selection**: a value never narrows its own facet, so the values it could
add stay visible. A metadata facet is therefore a `global` aggregation wrapping a `filter` that
applies every clause except its own.

A registry facet is only returned when at least one document of the perimeter carries it: the
resources of the collection at resource scope, the fragments of the collection and of the requested
`citeType` at fragment scope. A query or a selection can empty a facet, never remove it, so a
collection only shows the facets its data fills.

A facet returns all its values, up to `FACET_SIZE` (15 000) per facet, collections and resources
included. A facet that reaches it is logged as truncated by the API: raise `FACET_SIZE` then.

Buckets are computed under the field `id` and republished to clients under the canonical `key`
(`dct:creator` → `dublinCore.creator`).

Four facets do not come from the registry and filter with OR logic:

- **`collections`**: the collections of the results, keyed `id###title`. With a `collectionId`, it
  only offers the collections below the searched one: the searched collection and the ones above it,
  which every result belongs to, are removed, and the facet is not returned when nothing is left;
- **`resources`**: the resources of the results, keyed `id###title` too (`MAUB-AB-01###Cartulaire de
  l’abbaye de Maubuisson, première partie`), with their title read from `RESOURCE_INDEX`. It counts
  resources in notice mode and fragments otherwise (the matching fragments of each resource in
  full-text mode). Selecting a value filters on its `resource_id`;
- **`citeType`** and **`level`**: the fragment structure, at fragment scope only, see
  [Fragment types and levels](#fragment-types-and-levels).

None narrows its own values when a value is selected, so the other values stay available — the
same rule as the registry facets.

## Sorting

- Temporal fields sort on their `temporal.{range_start}` bound.
- Text, keyword and URL fields sort on the `.sort` sub-field produced by the `sortable` normalizer —
  never on `.keyword`. That normalizer strips leading punctuation, lowercases and folds accents, which
  is what makes `« Tragédie »` sort next to `Tragédie`.
