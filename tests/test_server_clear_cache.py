"""Finding the server's Redis keys to clear."""

import os
from typing import Iterator

import pytest
import redis
from flask import Flask
from flask_caching import Cache

from unfurl.server.serve import clear_all, clear_cache

PREFIX = "test-clear-cache::"


@pytest.fixture
def cache() -> Iterator[Cache]:
    url = os.getenv("UNFURL_TEST_REDIS_URL")
    if not url:
        pytest.skip("UNFURL_TEST_REDIS_URL not set")
    app = Flask(__name__)
    config = {"CACHE_TYPE": "RedisCache", "CACHE_REDIS_URL": url, "CACHE_KEY_PREFIX": PREFIX}
    cache = Cache(app, config=config)
    with app.app_context():
        yield cache
        client = redis.Redis.from_url(url)
        for key in client.scan_iter(match=PREFIX + "*"):
            client.delete(key)


def test_clear_redis_keys(cache: Cache, monkeypatch: pytest.MonkeyPatch) -> None:
    def blocks(*args: object, **kw: object) -> None:
        raise AssertionError("KEYS blocks every other client")

    monkeypatch.setattr(redis.Redis, "keys", blocks)
    mine = [f"group/one:{i}" for i in range(1500)]  # more than a batch
    for key in [*mine, "group/other:1", "queue:group/one:main:abc"]:
        cache.set(key, "value")
    cleared = clear_cache(cache, "group/one:")
    assert cleared is not None and sorted(cleared) == sorted(mine)
    assert not cache.get(mine[0]) and not cache.get(mine[-1])
    assert cache.get("group/other:1") and cache.get("queue:group/one:main:abc")

    clear_all(cache, PREFIX)
    assert not cache.get("group/other:1")
    clear_all(cache, PREFIX)  # nothing left to delete
