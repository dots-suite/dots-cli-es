import asyncio

import httpx
import pytest

from dots_es.cli import fetch_walk_contexts, root_walk_context

ROOT = "elec"
ROOT_NAME = "Électricité"


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class HttpErrorResponse(FakeResponse):
    def __init__(self):
        super().__init__(None)

    def raise_for_status(self):
        request = httpx.Request("GET", "http://dts/collection")
        raise httpx.HTTPStatusError(
            "500", request=request, response=httpx.Response(500, request=request)
        )


def make_app(excluded=()):
    app = type("App", (), {})()
    app.config = {"DTS_URL": "http://dts", "TARGET_COLLECTION_NAME": ROOT_NAME}
    app.excluded_collections = set(excluded)
    return app


class FakeTreeClient:
    """Serve {id: (parent_id, title)}; a None entry simulates an HTTP error on that node."""

    def __init__(self, tree, hidden=()):
        self.tree = tree
        self.hidden = hidden
        self.calls = []

    async def get(self, url, params=None):
        cid = params["id"]
        self.calls.append(cid)
        if params.get("nav") == "parents":
            node = self.tree.get(cid)
            if node is None:
                return HttpErrorResponse()
            parent_id, title = node
            parent_title = ROOT_NAME if parent_id == ROOT else self.tree.get(parent_id, (None, parent_id))[1]
            return FakeResponse({"title": title, "member": [{"@id": parent_id, "title": parent_title}]})
        return FakeResponse(
            {"member": [{"@id": c} for c, n in self.tree.items() if n and n[0] == cid and c not in self.hidden]}
        )


@pytest.fixture(autouse=True)
def reported(monkeypatch):
    """Capture reports instead of writing CSVs into the working directory."""
    reported = []
    monkeypatch.setattr(
        "dots_es.cli.report_collection_exception",
        lambda app, collection_id, error, context: reported.append(
            (collection_id, context)
        ),
    )
    return reported


TREE = {
    "encpos": (ROOT, "Encyclopédie"),
    "cid": (ROOT, "CID"),
    "cid1983": ("cid", "CID 1983"),
    "cid1984": ("cid", "CID 1984"),
    "deep": ("cid1984", "Deep"),
}


def run(collection_ids, tree=TREE, excluded=(), hidden=()):
    client = FakeTreeClient(tree, hidden)
    return asyncio.run(
        fetch_walk_contexts(make_app(excluded), collection_ids, ROOT, client=client, cache={})
    )


def test_direct_child_target():
    assert run(["cid"]) == {
        "cid": {
            "parent_id": ROOT,
            "parent_path": ROOT_NAME,
            "parent_path_ids": [ROOT],
            "parent_corpus_order": "000001",
            "position": 2,
        }
    }


def test_nested_target_starts_at_itself():
    assert run(["deep"]) == {
        "deep": {
            "parent_id": "cid1984",
            "parent_path": f"{ROOT_NAME} > CID > CID 1984",
            "parent_path_ids": [ROOT, "cid", "cid1984"],
            "parent_corpus_order": "000001/000002/000002",
            "position": 1,
        }
    }


def test_targets_on_distinct_branches_are_kept_apart():
    assert list(run(["encpos", "cid1983"])) == ["cid1983", "encpos"]


def test_target_nested_in_another_one_is_dropped():
    assert list(run(["deep", "cid", "cid1983"])) == ["cid"]


def test_root_target_is_a_walk_from_the_root():
    assert run([ROOT, "cid"]) == {ROOT: root_walk_context(ROOT)}


def test_unknown_target_is_reported_and_ignored(reported):
    assert list(run(["cid1983", "unknown"])) == ["cid1983"]
    assert reported == [("unknown", "target_collection_not_found")]


def test_http_error_on_a_link_skips_the_target(reported):
    assert run(["cid1983"], tree={**TREE, "cid": None}) == {}
    assert reported == [("cid1983", "target_collection_not_found")]


def test_target_under_an_excluded_collection_is_reported_and_ignored(reported):
    assert list(run(["deep", "encpos"], excluded={"cid"})) == ["encpos"]
    assert reported == [("deep", "target_collection_excluded")]


def test_excluded_target_is_reported_and_ignored(reported):
    assert run(["cid"], excluded={"cid"}) == {}
    assert reported == [("cid", "target_collection_excluded")]


def test_target_without_a_position_is_reported_and_ignored(reported):
    assert list(run(["cid1983", "encpos"], hidden={"cid"})) == ["encpos"]
    assert reported == [("cid1983", "target_position_not_found")]
