# Indexing

```bash
dots-es-cli [--config local|staging|prod] index [--collections id1,id2]
```

## What a run does

1. **Build the ThunderDots graph.** `ThunderDots` is instantiated with the configured `DTS_URL` and
   a walk root — the [targeted branch's root](#targeted-indexing) when `--collections` is given,
   `TARGET_COLLECTION` otherwise — then `fetch()` walks that subtree in one pass. Its `results()` give
   `collection_results` and `resource_results`; `to_elastic_documents()` additionally yields the
   `temporal` block of each resource.
2. **Crawl from memory.** The crawler resolves each collection and resource from the dictionaries
   built at step 1 instead of issuing an HTTP request per node. Records are normalised and written as
   JSONL under `out/`.
3. **Ensure the indexes exist.** For each of `FRAGMENT_INDEX` and `RESOURCE_INDEX`: if missing, it
   is created from the [mapping files](elasticsearch.md); if present, a
   [mapping-drift warning](elasticsearch.md#mapping-drift) is printed when the live `dynamic` setting
   differs from the conf.
4. **Purge the reindexed collections** (only with `--collections`). Before indexing, every passage
   and resource of the given collections is deleted from both indexes, at any depth (a prefix
   `{id}###` on `collection_facets`, the filter the search API applies; a resource id matches
   through `resource_id`). Indexing only adds or overwrites documents, so without this purge a
   resource removed or renamed in DTS would stay searchable and its links would answer a DTS 400.
   The purge is skipped if the crawl failed, and nothing is purged nor indexed if the crawl wrote
   no JSONL file.
5. **Bulk-index passages** into `FRAGMENT_INDEX`, with `_id = "{resource_id}::{passage_id}"`.
6. **Index resource documents** into `RESOURCE_INDEX`, one by one.
7. **Print a summary** and write the [CSV reports](reporting.md).

!!! info "Fragments come from ThunderDots, not from TEI parsing here"
    Passages are built **only** from the pre-normalised `fragments` returned by ThunderDots
    (`fragment_mode="navigation"`): no TEI parsing and no navigation index are performed in this
    project. For a resource without navigation, ThunderDots returns a single `__DOCUMENT__` fragment
    holding its whole text: it is indexed at level 1 with the `text` citeType, and takes the title,
    metadata and dates of its resource. A resource with no fragment at all falls back to a single
    `__fulltext__` passage built from its plain text.

    A fragment carries `id`, `level`, `head`, `content`, `citeType`, `parent`, its own `metadata`
    (`dublincore` and `extensions` from the DTS navigation member, `tei` from
    [`FRAGMENT_TEMPORAL_XPATH`](configuration.md)) and its own `temporal` index.

## Resource and fragment metadata

Resource and fragment metadata are stored in two indexes:

| Field | Index | Source |
|---|---|---|
| `resource_metadata`, `temporal`, `collections` | `RESOURCE_INDEX` | The resource, stored once. A passage only carries its `resource_id`, plus `path_ids` and `collection_facets` for scoping. |
| `fragment_metadata`, `fragment_temporal` | `FRAGMENT_INDEX` | The fragment itself. Empty when the DTS server describes nothing at that level. |

ThunderDots never copies resource metadata or dates into fragments, and neither does this project:
a cartulaire act dated March 1241 has `fragment_temporal` 1241, while its `temporal` holds the
coverage of the whole cartulaire (1204–1715) and the date of the edition.

`fragment_metadata.dublincore` and `fragment_metadata.extensions` follow the same
[SEARCH_FIELDS contract](search-fields.md) as the resource metadata; `fragment_temporal` goes through
the same `build_filtered_temporal_metadata()`.

## Options

| Option | Default | Effect |
|---|---|---|
| `--collections` / `-c` | *none* | Comma-separated collection ids, **case-sensitive** (`ENCPOS`, not `encpos`). Without it, the whole tree under `TARGET_COLLECTION` is walked. With it, the [walk itself is reduced](#targeted-indexing) to the targeted branch. The documents already indexed for these collections are **purged** before indexing (step 4). |

## Targeted indexing

`--collections` reduces the walk itself, not just the indexing. Instead of crawling the whole tree
from `TARGET_COLLECTION`, the CLI resolves a **walk root** — the highest ancestor shared by the
targeted collections that stays strictly below the root — and ThunderDots fetches only that subtree:

- a single target starts the walk at its **parent** (the shallowest point below the root from which
  it is reachable); a target that is a direct child of the root is its own walk root;
- several targets on the same branch share their common ancestor below the root;
- two targets on **distinct branches** under the root share no ancestor below the root, so the walk
  falls back to `TARGET_COLLECTION` — a full walk. This is the planned fallback, and the only case
  where `--collections` does not reduce the fetch.

The ancestors of the walk root are still part of every document: the walk root's ancestry is
resolved, and that chain — with each ancestor's position among its parent's members — is passed to the
crawl as its starting context. The `path`, `path_ids`, `corpus_order` and `collection_facets` of a
targeted run are therefore identical to those of a full run, as if the crawl had descended from the
root.

A collection id unknown to the DTS has no place in the tree: it is reported and skipped, and the
remaining targets are still indexed.

## Examples

```bash
# full local run
dots-es-cli --config=local index

# production, with ES security
ES_PASSWORD=your_password dots-es-cli --config=prod index

# only two collections
dots-es-cli --config=staging index --collections=theater,ENCPOS
```

## Excluded collections

Two sources are merged into a single case-insensitive exclusion set:

- `ADDITIONAL_EXCLUDED_COLLECTIONS` from the [YAML file](configuration.md);
- every `excludeCollectionIds` entry found in the `*.conf.json` files under `CUSTOM_SETTINGS_PATH`.

The merged set is passed to ThunderDots as `excluded_ids`: an excluded collection is not walked, and
never appears in the graph. The end-of-crawl summary reports how many collections were skipped this
way.

## Residual direct DTS calls

ThunderDots covers the corpus walk, but a few HTTP calls to the DTS endpoint remain:

- resolving the root collection and its title at the start of the run;
- resolving the [walk root](#targeted-indexing) when `--collections` is used: the parent chain of
  each targeted collection and its ancestors' member lists (for their positions).

They are the reason `DTS_URL` must stay reachable even though the graph is prefetched.

## After the run

Refresh and count:

```bash
curl -X POST "http://localhost:9200/dots_fragments/_refresh?pretty"
curl "http://localhost:9200/_cat/indices?v"
```

Then read the [indexing reports](reporting.md) — a run that prints no fatal error can still have
dropped documents, and only the CSV files will tell you.
