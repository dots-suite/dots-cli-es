import asyncio

from dots_es.cli import fetch_ancestor_positions, get_parent_collection


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeClient:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def get(self, url, params=None):
        self.calls.append(params["id"])
        data = self.responses[params["id"]]
        if isinstance(data, Exception):
            raise data
        return FakeResponse(data)


def make_app():
    return type("App", (), {"config": {"DTS_URL": "http://dts"}})()


def collection(member_ids):
    return {
        "member": [{"@id": member_id, "title": member_id} for member_id in member_ids]
    }


def test_position_of_each_child_among_its_parent_members(monkeypatch):
    monkeypatch.setattr(
        "dots_es.cli.report_collection_exception", lambda *args, **kwargs: None
    )
    client = FakeClient(
        {
            "elec": collection(["encpos", "cid", "autre"]),
            "cid": collection(["x", "cid1983"]),
        }
    )

    positions = asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "cid1983"], client=client, cache={}
        )
    )

    assert positions == {"cid": 2, "cid1983": 2}


def test_unknown_member_is_omitted_without_raising():
    client = FakeClient({"elec": collection(["cid"]), "cid": collection(["x"])})

    positions = asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "absent"], client=client, cache={}
        )
    )

    assert positions == {"cid": 1}


def test_http_error_on_ancestor_is_omitted_and_cached(monkeypatch):
    stored = []
    monkeypatch.setattr(
        "dots_es.cli.report_collection_exception",
        lambda app, collection_id, error, context: stored.append(
            (collection_id, context)
        ),
    )
    client = FakeClient(
        {
            "elec": collection(["cid", "autre"]),
            "cid": RuntimeError("boom"),
        }
    )
    cache = {}

    positions = asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "cid1983"], client=client, cache=cache
        )
    )

    assert positions == {"cid": 1}
    assert stored == [("cid", "ancestor_members_http_error")]
    assert "members:cid" in cache


def test_passed_client_is_reused(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("httpx.AsyncClient must not be created")

    monkeypatch.setattr("dots_es.cli.httpx.AsyncClient", fail)
    client = FakeClient({"elec": collection(["cid"]), "cid": collection(["cid1983"])})

    positions = asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "cid1983"], client=client, cache={}
        )
    )

    assert positions == {"cid": 1, "cid1983": 1}


def test_only_intermediate_parents_are_requested():
    client = FakeClient({"elec": collection(["cid"]), "cid": collection(["cid1983"])})

    asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "cid1983"], client=client, cache={}
        )
    )

    assert client.calls == ["elec", "cid"]


def test_failing_parent_is_requested_once(monkeypatch):
    monkeypatch.setattr(
        "dots_es.cli.report_collection_exception", lambda *args, **kwargs: None
    )
    client = FakeClient(
        {"elec": collection(["cid", "autre"]), "cid": RuntimeError("boom")}
    )
    cache = {}

    asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "cid1983"], client=client, cache=cache
        )
    )
    positions = asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid", "cid1983"], client=client, cache=cache
        )
    )

    assert positions == {"cid": 1}
    assert client.calls == ["elec", "cid"]


def test_shared_parent_members_are_fetched_once():
    client = FakeClient({"elec": collection(["cid", "autre"])})
    cache = {}

    asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid"], client=client, cache=cache
        )
    )
    asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "autre"], client=client, cache=cache
        )
    )

    assert client.calls == ["elec"]


def test_parent_cache_keys_do_not_collide_with_parent_chain_cache():
    client = FakeClient(
        {
            "cid": collection(["cid1983"]),
            "elec": collection(["cid", "autre"]),
        }
    )
    cache = {}

    asyncio.run(
        get_parent_collection(
            make_app(), "elec", None, None, client=client, cache=cache
        )
    )
    positions = asyncio.run(
        fetch_ancestor_positions(
            make_app(), ["elec", "cid"], client=client, cache=cache
        )
    )

    assert positions == {"cid": 1}
    assert cache["elec"][:2] == ["cid", "cid"]
    assert "members:elec" in cache
    assert client.calls == ["elec", "elec"]
