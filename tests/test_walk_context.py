import asyncio

import pytest
import thunderdots

from dots_es import cli

ROOT = "elec"
ROOT_NAME = "Électricité"


def collection(cid, title, members=()):
    return {
        "@id": cid,
        "@type": "Collection",
        "title": title,
        "member": [
            m if isinstance(m, dict) else {"@id": m, "@type": "Collection", "title": m}
            for m in members
        ],
    }


# elec has another child ("other") so a targeted walk of cid1983 must not be given
# the rank of cid copied from elsewhere: its real rank among elec members is 2.
TREE = {
    ROOT: collection(ROOT, ROOT_NAME, ["other", "cid"]),
    "other": collection("other", "Autre", []),
    "cid": collection("cid", "CID", ["cid1983"]),
    "cid1983": collection(
        "cid1983", "CID 1983", [{"@id": "res", "@type": "Resource", "title": "Res"}]
    ),
    "res": {"@id": "res", "@type": "Resource", "title": "Res"},
}


def make_app():
    app = type("App", (), {})()
    app.config = {
        "TARGET_COLLECTION": ROOT,
        "TARGET_COLLECTION_NAME": ROOT_NAME,
        "MAX_CONCURRENT_REQUESTS": 5,
        "RESOURCE_INDEX": "resources",
    }
    app.excluded_collections = set()
    app.index_stats = {
        "projects": 0,
        "collections": 0,
        "excluded_collections": 0,
        "resources": 0,
        "passages": 0,
        "bulk_es_errors": 0,
    }
    return app


# ── crawl_collection forwards the walk root context to crawl_branch ──────────


@pytest.fixture
def branch_calls(monkeypatch):
    calls = []

    async def fake_crawl_branch(*args, **kwargs):
        calls.append(kwargs)

    async def fake_build_parent_chain(app, collection_id, **kwargs):
        return [[ROOT, "cid", "cid1983"], [ROOT_NAME, "CID", "CID 1983"]]

    monkeypatch.setattr(cli, "crawl_branch", fake_crawl_branch)
    monkeypatch.setattr(cli, "build_parent_chain", fake_build_parent_chain)
    return calls


def test_crawl_collection_forwards_the_walk_context_to_crawl_branch(branch_calls):
    asyncio.run(
        cli.crawl_collection(
            make_app(),
            ROOT,
            target_collections={"cid1983"},
            parent_id=ROOT,
            parent_path=ROOT_NAME,
            parent_path_ids=[ROOT],
            position=2,
        )
    )

    assert len(branch_calls) == 1
    # ancestors above the walk root are dropped: the crawl starts at cid
    assert branch_calls[0]["chain"] == ["cid", "cid1983"]
    assert branch_calls[0]["parent_id"] == ROOT
    assert branch_calls[0]["parent_path"] == ROOT_NAME
    assert branch_calls[0]["parent_path_ids"] == [ROOT]
    assert branch_calls[0]["parent_corpus_order"] is None
    assert branch_calls[0]["position"] == 2


def test_crawl_collection_defaults_keep_the_current_behavior(branch_calls):
    asyncio.run(cli.crawl_collection(make_app(), ROOT, target_collections={"cid1983"}))

    assert branch_calls[0]["chain"] == [ROOT, "cid", "cid1983"]
    assert branch_calls[0]["parent_id"] is None
    assert branch_calls[0]["parent_path"] is None
    assert branch_calls[0]["parent_path_ids"] is None
    assert branch_calls[0]["parent_corpus_order"] is None
    assert branch_calls[0]["position"] == 1


# ── dotsplorer computes the context of the walk root ─────────────────────────


def run_dotsplorer(monkeypatch, tmp_path, collections, walk_root, tree, positions=None):
    """Run dotsplorer with every DTS / ThunderDots call faked; capture the context."""
    collected = {"crawl_args": None, "exceptions": []}

    async def fake_fetch_collection(app, collection_id, nav=None):
        return {"@id": collection_id, "title": collection_id}

    async def fake_fetch_walk_root(app, collection_ids, root_id, *, client, cache):
        return walk_root

    async def fake_build_parent_chain(app, collection_id, **kwargs):
        return tree[collection_id]

    async def fake_fetch_ancestor_positions(app, chain, *, client, cache):
        return positions or {}

    async def fake_crawl_collection(
        app, collection_id, target_collections=None, **context
    ):
        collected["crawl_args"] = (collection_id, target_collections, context)

    monkeypatch.setattr(cli, "fetch_collection", fake_fetch_collection)
    monkeypatch.setattr(cli, "fetch_walk_root", fake_fetch_walk_root)
    monkeypatch.setattr(cli, "build_parent_chain", fake_build_parent_chain)
    monkeypatch.setattr(cli, "fetch_ancestor_positions", fake_fetch_ancestor_positions)
    monkeypatch.setattr(cli, "crawl_collection", fake_crawl_collection)
    monkeypatch.setattr(
        cli,
        "report_collection_exception",
        lambda app, collection_id, error, context: collected["exceptions"].append(
            (collection_id, context)
        ),
    )

    class FakeThunderDots:
        def __init__(self, **kwargs):
            pass

        def fetch(self):
            pass

        def results(self):
            return {"collection_results": [], "resource_results": []}

        def to_elastic_documents(self, include_fragments=False):
            return []

    monkeypatch.setattr(thunderdots, "ThunderDots", FakeThunderDots)

    app = make_app()
    app.config.update(
        {
            "DTS_URL": "http://dts",
            "FRAGMENT_INDEX": "fragments",
            "CUSTOM_SETTINGS_PATH": None,
            "ADDITIONAL_EXCLUDED_COLLECTIONS": set(),
        }
    )
    monkeypatch.chdir(tmp_path)
    asyncio.run(cli.dotsplorer(app, collections))
    return collected


def test_dotsplorer_passes_the_walk_root_context(monkeypatch, tmp_path):
    # walk root cid, direct child of elec: the crawl keeps elec as its parent context.
    tree = {"cid": [[ROOT, "cid"], [ROOT_NAME, "CID"]]}
    collected = run_dotsplorer(
        monkeypatch, tmp_path, "cid1983", "cid", tree, positions={"cid": 2}
    )

    assert collected["crawl_args"] == (
        ROOT,
        {"cid1983"},
        {
            "parent_id": ROOT,
            "parent_path": ROOT_NAME,
            "parent_path_ids": [ROOT],
            "parent_corpus_order": "000001",
            "position": 2,  # real rank of cid in elec's member list
        },
    ), collected["exceptions"]


def test_dotsplorer_two_level_walk_root_gets_its_parent_corpus_order(
    monkeypatch, tmp_path
):
    tree = {"cid1983": [[ROOT, "cid", "cid1983"], [ROOT_NAME, "CID", "CID 1983"]]}
    collected = run_dotsplorer(
        monkeypatch,
        tmp_path,
        "deep",
        "cid1983",
        tree,
        positions={"cid": 2, "cid1983": 1},
    )

    assert collected["crawl_args"][2] == {
        "parent_id": "cid",
        "parent_path": f"{ROOT_NAME} > CID",
        "parent_path_ids": [ROOT, "cid"],
        # corpus order of cid as a full walk builds it: root at 1, cid at its rank 2
        "parent_corpus_order": "000001/000002",
        "position": 1,
    }


def test_dotsplorer_without_collections_keeps_the_default_context(
    monkeypatch, tmp_path
):
    collected = run_dotsplorer(monkeypatch, tmp_path, None, ROOT, {})

    assert collected["crawl_args"] == (
        ROOT,
        None,
        {
            "parent_id": None,
            "parent_path": None,
            "parent_path_ids": None,
            "parent_corpus_order": None,
            "position": 1,
        },
    )


# ── a targeted crawl indexes the same metadata as a full crawl ───────────────


def crawl_from(monkeypatch, walk_root, context):
    """Crawl `walk_root`'s subtree with `context`; return cid1983's collection metadata."""
    indexed = []

    async def fake_index(app, resource_id, collections, resource_metadata, **kw):
        indexed.append(collections)

    monkeypatch.setattr(cli, "index_resource_passages_async", fake_index)
    app = make_app()
    app.thunderdots_results = {
        "collection_results": list(TREE.values()),
        "resource_results": [TREE["res"]],
    }

    asyncio.run(
        cli.crawl_branch(
            app=app,
            chain=[walk_root],
            chain_label=[walk_root],
            target_collections=None,
            visited=set(),
            semaphore=asyncio.Semaphore(5),
            resource_queue=None,
            **context,
        )
    )

    cid1983 = [
        coll for colls in indexed for coll in colls if coll.get("id") == "cid1983"
    ]
    assert cid1983, "the crawl never indexed cid1983"
    return cid1983[0]


def test_targeted_crawl_indexes_the_same_metadata_as_a_full_crawl(monkeypatch):
    full = crawl_from(
        monkeypatch,
        ROOT,
        {"parent_id": ROOT, "position": 1},
    )
    targeted = crawl_from(
        monkeypatch,
        "cid",
        cli.walk_root_context(["elec", "cid"], [ROOT_NAME, "CID"], {"cid": 2}),
    )

    assert targeted == full
    for doc in (full, targeted):
        assert doc["path_ids"] == [ROOT, "cid", "cid1983"]
        assert doc["corpus_order"] == "000001/000002/000001"
        assert doc["level"] == 2
        assert cli.build_collection_facets(doc) == [
            f"{ROOT}###{ROOT_NAME}",
            "cid###CID",
            "cid1983###CID 1983",
        ]
