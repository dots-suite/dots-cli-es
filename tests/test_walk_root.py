import asyncio

import httpx
import pytest

from dots_es.cli import fetch_walk_root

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


def make_app():
    return type("App", (), {"config": {"DTS_URL": "http://dts"}})()


def member(parent_id, parent_label, title):
    return {"member": [{"@id": parent_id, "title": parent_label}], "title": title}


class FakeTreeClient:
    """Serve a parent tree; an Exception value simulates an HTTP error on that node."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def get(self, url, params=None):
        self.calls.append(params["id"])
        response = self.responses[params["id"]]
        if isinstance(response, Exception):
            return HttpErrorResponse()
        return FakeResponse(response)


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


def run(collection_ids, responses, calls_out=None):
    client = FakeTreeClient(responses)
    app = make_app()
    app.config["TARGET_COLLECTION_NAME"] = ROOT_NAME

    result = asyncio.run(
        fetch_walk_root(app, collection_ids, ROOT, client=client, cache={})
    )

    assert ROOT not in client.calls
    if calls_out is not None:
        calls_out.extend(client.calls)
    return result


TREE = {
    "cid": member(ROOT, ROOT_NAME, "CID"),
    "cid1983": member("cid", "CID", "CID 1983"),
    "cid1984": member("cid", "CID", "CID 1984"),
    "encpos": member(ROOT, ROOT_NAME, "Encyclopédie"),
}


def test_single_nested_target():
    assert run(["cid1983"], TREE) == "cid"


def test_single_direct_child_target():
    assert run(["cid"], TREE) == "cid"


def test_two_siblings_share_their_parent():
    assert run(["cid1983", "cid1984"], TREE) == "cid"


def test_targets_without_common_ancestor_under_root():
    assert run(["cid", "encpos"], TREE) == ROOT


def test_branches_differing_then_sharing_a_label_stop_at_the_divergence():
    responses = {
        "cid": member(ROOT, ROOT_NAME, "CID"),
        "a": member("cid", "CID", "A"),
        "b": member("cid", "CID", "B"),
        "a1": member("a", "A", "A1"),
        "b1": member("b", "B", "B1"),
    }

    assert run(["a1", "b1"], responses) == "cid"


def test_target_and_its_descendant_share_their_own_branch():
    responses = dict(TREE, deep=member("cid1983", "CID 1983", "Deep"))

    assert run(["cid1983", "deep"], responses) == "cid"
    assert run(["deep"], responses) == "cid1983"


def test_unknown_target_is_reported_and_ignored(reported):
    assert run(["cid1983", "unknown"], TREE) == "cid"
    assert reported == [("unknown", "target_collection_not_found")]


def test_empty_targets_returns_root_without_request():
    calls = []

    assert run([], {}, calls_out=calls) == ROOT
    assert calls == []


def test_http_error_on_a_link_skips_the_target(reported):
    responses = dict(TREE, cid1983=RuntimeError("500"))

    assert run(["cid1983", "cid1984"], responses) == "cid"
    assert reported == [("cid1983", "target_collection_not_found")]


def test_every_target_broken_falls_back_to_root():
    responses = dict(TREE, cid1983=RuntimeError("500"), cid1984=RuntimeError("500"))

    assert run(["cid1983", "cid1984"], responses) == ROOT


def test_broken_chain_falls_back_to_root():
    responses = dict(TREE, cid1983=member("elsewhere", "Elsewhere", "CID 1983"))

    assert run(["cid1983"], responses) == ROOT
