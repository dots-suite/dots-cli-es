import asyncio

import pytest
import thunderdots

from dots_es import cli

ROOT = "root"


def build_tree(order):
    """Two branches under the root, "a" with more resources than the crawl queue holds."""
    tree = {
        ROOT: [(branch, "Collection") for branch in order],
        "a": [(f"a_{n}", "Resource") for n in range(300)],
        "b": [("b1", "Collection")],
        "b1": [(f"b1_{n}", "Resource") for n in range(5)],
    }
    return {
        cid: {
            "@id": cid,
            "@type": "Collection",
            "title": cid,
            "member": [{"@id": m, "@type": t, "title": m} for m, t in members],
        }
        for cid, members in tree.items()
    }


CHAINS = {"a": [ROOT, "a"], "b": [ROOT, "b"], "b1": [ROOT, "b", "b1"]}


def run(monkeypatch, tmp_path, order, collections):
    """Run dotsplorer on the tree; returns the crawled metadata by resource id and the walk starts."""
    tree = build_tree(order)
    crawled = {}
    walks = []

    class FakeThunderDots:
        def __init__(self, collection_params, **kwargs):
            self.start = collection_params["collection_id"]
            walks.append(self.start)

        def fetch(self):
            pass

        def results(self):
            collections, resources = [], []

            def walk(cid):
                collections.append(tree[cid])
                for member in tree[cid]["member"]:
                    if member["@type"] == "Collection":
                        walk(member["@id"])
                    else:
                        resources.append(member)

            walk(self.start)
            return {"collection_results": collections, "resource_results": resources}

        def to_elastic_documents(self, include_fragments=False):
            return []

    async def fake_fetch_collection(app, collection_id):
        return tree[collection_id]

    async def fake_build_parent_chain(app, collection_id, *args, **kwargs):
        return [CHAINS[collection_id], CHAINS[collection_id]]

    async def fake_get_collection_members(app, collection_id, client=None, cache=None):
        return tree[collection_id]["member"]

    async def fake_resource_worker(queue, app, client):
        while True:
            item = await queue.get()
            queue.task_done()
            if item is None:
                return
            await asyncio.sleep(0)
            crawled[item["resource_id"]] = item["resource_metadata"]

    monkeypatch.setattr(thunderdots, "ThunderDots", FakeThunderDots)
    monkeypatch.setattr(cli, "fetch_collection", fake_fetch_collection)
    monkeypatch.setattr(cli, "build_parent_chain", fake_build_parent_chain)
    monkeypatch.setattr(cli, "get_collection_members", fake_get_collection_members)
    monkeypatch.setattr(cli, "resource_worker", fake_resource_worker)

    app = type("App", (), {})()
    app.config = {
        "DTS_URL": "http://dts",
        "TARGET_COLLECTION": ROOT,
        "FRAGMENT_INDEX": "fragments",
        "RESOURCE_INDEX": "resources",
        "CUSTOM_SETTINGS_PATH": None,
        "ADDITIONAL_EXCLUDED_COLLECTIONS": [],
    }
    monkeypatch.chdir(tmp_path)
    asyncio.run(asyncio.wait_for(cli.dotsplorer(app, collections), 20))
    return crawled, walks


@pytest.mark.parametrize("order", [["a", "b"], ["b", "a"]])
def test_targets_on_two_branches_are_crawled_as_by_a_full_run(monkeypatch, tmp_path, order):
    full, _ = run(monkeypatch, tmp_path, order, None)
    targeted, _ = run(monkeypatch, tmp_path, order, "a,b")

    assert len(targeted) == 305
    for resource_id, metadata in full.items():
        for key in ("path", "path_ids", "corpus_order", "level", "parent_id"):
            assert targeted[resource_id][key] == metadata[key], (resource_id, key)


def test_each_target_is_its_own_walk(monkeypatch, tmp_path):
    crawled, walks = run(monkeypatch, tmp_path, ["a", "b"], "a,b1")

    assert walks == ["a", "b1"]
    assert crawled["b1_0"]["path_ids"] == [ROOT, "b", "b1", "b1_0"]
    assert crawled["b1_0"]["corpus_order"] == "000001/000002/000001/000001"
