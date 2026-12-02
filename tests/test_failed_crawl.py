import asyncio

import pytest

from dots_es import cli


def test_a_failed_crawl_raises_so_that_nothing_is_purged(monkeypatch, tmp_path):
    async def failing_fetch_collection(app, collection_id):
        raise RuntimeError("DTS down")

    monkeypatch.setattr(cli, "fetch_collection", failing_fetch_collection)
    monkeypatch.chdir(tmp_path)
    app = type("App", (), {"config": {"TARGET_COLLECTION": "root"}})()

    with pytest.raises(RuntimeError, match="DTS down"):
        asyncio.run(cli.dotsplorer(app, "a"))
