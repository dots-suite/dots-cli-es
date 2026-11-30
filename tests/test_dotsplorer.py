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
    walk_root,
    existing=(),
    config=None,
):
    """Run dotsplorer once with every DTS call faked; returns the app and what it saw."""
    collected = {}
    collected["fetch_calls"] = []
    collected["exceptions"] = []

    async def fake_fetch_collection(app, collection_id):
        collected["fetch_calls"].append(collection_id)
        return {**ROOT_NODE, "@id": collection_id}

    async def fake_fetch_walk_root(app, collection_ids, root_id, *, client, cache):
        collected["walk_root_args"] = (list(collection_ids), root_id)
        return walk_root

    async def fake_build_parent_chain(app, collection_id, **kwargs):
        return [[ROOT, collection_id], [ROOT_NAME, collection_id]]

    async def fake_fetch_ancestor_positions(app, chain, *, client, cache):
        return {chain[-1]: 1}

    async def fake_crawl_collection(
        app, collection_id, target_collections=None, **context
    ):
        collected["crawl_args"] = (collection_id, target_collections)

    def fake_report_collection_exception(app, collection_id, error, context):
        collected["exceptions"].append((collection_id, context))

    def make_fake_thunderdots(**kwargs):
        td = FakeThunderDots(
            {"collection_results": list(existing), "resource_results": []}, **kwargs
        )
        collected["td"] = td
        return td

    # dotsplorer imports ThunderDots inside the function: patch it at the source
    monkeypatch.setattr(thunderdots, "ThunderDots", make_fake_thunderdots)
    monkeypatch.setattr(cli, "fetch_collection", fake_fetch_collection)
    monkeypatch.setattr(cli, "fetch_walk_root", fake_fetch_walk_root)
    monkeypatch.setattr(cli, "build_parent_chain", fake_build_parent_chain)
    monkeypatch.setattr(cli, "fetch_ancestor_positions", fake_fetch_ancestor_positions)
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
    asyncio.run(cli.dotsplorer(app, collections))

    return app, collected


def test_nested_target_walks_from_the_shared_ancestor(monkeypatch, tmp_path):
    _, collected = run_dotsplorer(monkeypatch, tmp_path, "cid1983", "cid")

    assert collected["td"].kwargs["collection_params"]["collection_id"] == "cid"
    assert collected["walk_root_args"] == (["cid1983"], ROOT)


def test_direct_child_target_walks_from_itself(monkeypatch, tmp_path):
    _, collected = run_dotsplorer(monkeypatch, tmp_path, "cid", "cid")

    assert collected["td"].kwargs["collection_params"]["collection_id"] == "cid"


def test_without_collections_the_walk_starts_at_the_target_collection(
    monkeypatch, tmp_path
):
    _, collected = run_dotsplorer(monkeypatch, tmp_path, None, ROOT)

    assert collected["td"].kwargs["collection_params"]["collection_id"] == ROOT
    assert collected["walk_root_args"] == ([], ROOT)
    assert collected["crawl_args"] == (ROOT, None)


def test_excluded_collections_are_passed_verbatim(monkeypatch, tmp_path):
    config = {"ADDITIONAL_EXCLUDED_COLLECTIONS": {"MiXeD"}}
    app, collected = run_dotsplorer(
        monkeypatch, tmp_path, "cid1983", "cid", config=config
    )

    assert collected["td"].kwargs["collection_params"]["excluded_ids"] == {"MiXeD"}
    assert app.excluded_collections == {"mixed"}


def test_settings_exclusions_are_passed_verbatim(monkeypatch, tmp_path):
    settings = tmp_path / "settings"
    settings.mkdir()
    (settings / "a.conf.json").write_text('{"excludeCollectionIds": ["MiXeD"]}')

    app, collected = run_dotsplorer(
        monkeypatch,
        tmp_path,
        "cid1983",
        "cid",
        config={"CUSTOM_SETTINGS_PATH": str(settings)},
    )

    assert collected["td"].kwargs["collection_params"]["excluded_ids"] == {"MiXeD"}
    assert app.excluded_collections == {"mixed"}


def test_root_collection_is_not_injected_in_a_targeted_run(monkeypatch, tmp_path):
    app, collected = run_dotsplorer(monkeypatch, tmp_path, "cid", "cid")

    assert app.thunderdots_results["collection_results"] == []
    assert collected["fetch_calls"] == [ROOT]
    assert (ROOT, "children") not in collected["fetch_calls"]


def test_root_collection_is_not_duplicated_when_already_present(
    monkeypatch, tmp_path, capsys
):
    existing = [{"id": ROOT, "title": ROOT_NAME, "@type": ["Collection"]}]

    app, _ = run_dotsplorer(
        monkeypatch, tmp_path, "cid", "cid", existing=existing
    )

    assert app.thunderdots_results["collection_results"] == existing
    assert "injected" not in capsys.readouterr().out


def test_deep_walk_root_is_not_misreported_and_crawl_runs(monkeypatch, tmp_path):
    _app, collected = run_dotsplorer(monkeypatch, tmp_path, "cid1983", "cid")

    assert collected["exceptions"] == []
    assert collected["crawl_args"] == (ROOT, {"cid1983"})


def test_without_collections_the_root_is_refetched_and_injected(
    monkeypatch, tmp_path
):
    app, collected = run_dotsplorer(monkeypatch, tmp_path, None, ROOT)

    assert app.thunderdots_results["collection_results"] == [ROOT_NODE]
    assert collected["fetch_calls"] == [ROOT, ROOT]


def test_crawl_still_starts_from_the_target_collection(monkeypatch, tmp_path):
    _, collected = run_dotsplorer(monkeypatch, tmp_path, "cid1983,cid1984", "cid")

    assert collected["crawl_args"] == (ROOT, {"cid1983", "cid1984"})
    assert collected["td"].kwargs["collection_params"]["collection_id"] == "cid"
