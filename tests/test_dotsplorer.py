import asyncio

import thunderdots

from dots_es import cli

ROOT = "elec"
ROOT_NAME = "Électricité"
ROOT_NODE = {"@id": ROOT, "title": ROOT_NAME, "@type": ["Collection"]}


class FakeThunderDots:
    """Stand-in for ThunderDots: records its arguments and returns canned results."""

    def __init__(self, results, **kwargs):
        self.kwargs = kwargs
        self.fake_results = results

    def fetch(self):
        pass

    def results(self):
        return self.fake_results

    def to_elastic_documents(self, include_fragments=False):
        return []


def run_dotsplorer(
    monkeypatch,
    tmp_path,
    collections,
    walk_roots=(),
    existing=(),
    missing=(),
    config=None,
):
    """Run dotsplorer once with every DTS call faked; returns the app and what it saw."""
    collected = {}
    collected["fetch_calls"] = []
    collected["exceptions"] = []
    collected["walks"] = []

    async def fake_fetch_collection(app, collection_id):
        collected["fetch_calls"].append(collection_id)
        return {**ROOT_NODE, "@id": collection_id}

    async def fake_fetch_walk_contexts(app, collection_ids, root_id, *, client, cache):
        collected["walk_args"] = (sorted(collection_ids), root_id)
        return {cid: cli.root_walk_context(ROOT) for cid in walk_roots}

    async def fake_crawl_collection(app, walk_contexts, target_collections=None):
        collected["crawl_args"] = (list(walk_contexts), target_collections)

    def fake_report_collection_exception(app, collection_id, error, context):
        collected["exceptions"].append((collection_id, context))

    def make_fake_thunderdots(**kwargs):
        start = kwargs["collection_params"]["collection_id"]
        nodes = list(existing) if start == ROOT else [{"@id": start, "@type": "Collection"}]
        if start in missing:
            nodes = []
        td = FakeThunderDots({"collection_results": nodes, "resource_results": []}, **kwargs)
        collected["walks"].append(td)
        return td

    # dotsplorer imports ThunderDots inside the function: patch it at the source
    monkeypatch.setattr(thunderdots, "ThunderDots", make_fake_thunderdots)
    monkeypatch.setattr(cli, "fetch_collection", fake_fetch_collection)
    monkeypatch.setattr(cli, "fetch_walk_contexts", fake_fetch_walk_contexts)
    monkeypatch.setattr(cli, "crawl_collection", fake_crawl_collection)
    monkeypatch.setattr(
        cli, "report_collection_exception", fake_report_collection_exception
    )

    app = type("App", (), {})()
    app.config = {
        "DTS_URL": "http://dts",
        "TARGET_COLLECTION": ROOT,
        "TARGET_COLLECTION_NAME": ROOT_NAME,
        "FRAGMENT_INDEX": "fragments",
        "RESOURCE_INDEX": "resources",
        "CUSTOM_SETTINGS_PATH": None,
        "ADDITIONAL_EXCLUDED_COLLECTIONS": set(),
        **(config or {}),
    }
    monkeypatch.chdir(tmp_path)
    collected["crawled"] = asyncio.run(cli.dotsplorer(app, collections))

    return app, collected


def walk_starts(collected):
    return [td.kwargs["collection_params"]["collection_id"] for td in collected["walks"]]


def test_each_target_is_walked_and_returned(monkeypatch, tmp_path):
    app, collected = run_dotsplorer(monkeypatch, tmp_path, "cid, encpos", ["cid", "encpos"])

    assert collected["walk_args"] == (["cid", "encpos"], ROOT)
    assert walk_starts(collected) == ["cid", "encpos"]
    assert collected["crawl_args"] == (["cid", "encpos"], {"cid", "encpos"})
    assert collected["crawled"] == ["cid", "encpos"]
    assert [c["@id"] for c in app.thunderdots_results["collection_results"]] == ["cid", "encpos"]
    assert collected["fetch_calls"] == [ROOT]


def test_no_walk_when_every_target_is_skipped(monkeypatch, tmp_path):
    _, collected = run_dotsplorer(monkeypatch, tmp_path, "unknown", [])

    assert collected["walks"] == []
    assert collected["crawled"] == []


def test_target_absent_from_the_walk_is_reported_and_not_returned(monkeypatch, tmp_path):
    _, collected = run_dotsplorer(
        monkeypatch, tmp_path, "cid,res", ["cid", "res"], missing={"res"}
    )

    assert collected["crawled"] == ["cid"]
    assert collected["exceptions"] == [("res", "target_collection_not_walked")]


def test_without_collections_the_walk_starts_at_the_root(monkeypatch, tmp_path):
    _, collected = run_dotsplorer(monkeypatch, tmp_path, None)

    assert walk_starts(collected) == [ROOT]
    assert collected["crawl_args"] == ([ROOT], None)


def test_excluded_collections_are_passed_verbatim(monkeypatch, tmp_path):
    config = {"ADDITIONAL_EXCLUDED_COLLECTIONS": {"MiXeD"}}
    app, collected = run_dotsplorer(monkeypatch, tmp_path, "cid", ["cid"], config=config)

    assert collected["walks"][0].kwargs["collection_params"]["excluded_ids"] == {"MiXeD"}
    assert app.excluded_collections == {"mixed"}


def test_settings_exclusions_are_passed_verbatim(monkeypatch, tmp_path):
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "a.conf.json").write_text('{"excludeCollectionIds": ["MiXeD"]}')

    app, collected = run_dotsplorer(
        monkeypatch, tmp_path, "cid", ["cid"], config={"CUSTOM_SETTINGS_PATH": str(settings)}
    )

    assert collected["walks"][0].kwargs["collection_params"]["excluded_ids"] == {"MiXeD"}
    assert app.excluded_collections == {"mixed"}


def test_root_collection_is_not_duplicated_when_already_present(monkeypatch, tmp_path):
    existing = [{"id": ROOT, "title": ROOT_NAME, "@type": ["Collection"]}]

    app, _ = run_dotsplorer(monkeypatch, tmp_path, None, existing=existing)

    assert app.thunderdots_results["collection_results"] == existing


def test_root_collection_is_injected_when_absent_from_a_full_walk(monkeypatch, tmp_path):
    app, collected = run_dotsplorer(monkeypatch, tmp_path, None)

    assert app.thunderdots_results["collection_results"] == [ROOT_NODE]
    assert collected["fetch_calls"] == [ROOT, ROOT]
