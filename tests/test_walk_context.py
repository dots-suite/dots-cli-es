import asyncio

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


# ── crawl_collection gives each walk its context ─────────────────────────────


def test_crawl_collection_forwards_each_context_to_crawl_branch(monkeypatch):
    calls = []

    async def fake_crawl_branch(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(cli, "crawl_branch", fake_crawl_branch)
    contexts = {
        "cid": cli.walk_root_context([ROOT, "cid"], [ROOT_NAME, "CID"], {"cid": 2}),
        "other": cli.walk_root_context([ROOT, "other"], [ROOT_NAME, "Autre"], {"other": 1}),
    }

    asyncio.run(cli.crawl_collection(make_app(), contexts, {"cid", "other"}))

    assert [call["chain"] for call in calls] == [["cid"], ["other"]]
    for call, context in zip(calls, contexts.values()):
        assert {key: call[key] for key in context} == context
        assert call["target_collections"] == {"cid", "other"}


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
