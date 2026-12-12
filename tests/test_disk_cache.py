import time

from faraz_honar.core.disk_cache import DiskCache
from faraz_honar.telegram_bot.handlers import _CachedBoundaries


def test_cache_persists_expires_and_invalidates(tmp_path):
    path = tmp_path / "c.json"
    cache = DiskCache(path, ttl_seconds=60)
    cache.set("a", [1, 2])
    cache.save()
    assert DiskCache(path, 60).get("a") == [1, 2]  # survives a restart
    assert DiskCache(path, -1).get("a") is None  # expired
    cache.invalidate(["a"])
    assert DiskCache(path, 60).get("a") is None


def test_broken_cache_file_is_a_miss_not_an_error(tmp_path):
    path = tmp_path / "c.json"
    path.write_text("{oops", encoding="utf-8")
    assert DiskCache(path, 60).get("a") is None


def test_boundary_reads_hit_digikala_only_once_per_variant(tmp_path):
    calls = []

    class Client:
        def get_price_boundary(self, variant_id):
            calls.append(variant_id)
            return 100, 900

    source = _CachedBoundaries(Client(), DiskCache(tmp_path / "b.json", 60))
    assert source.get_price_boundary("v1") == (100, 900)
    assert source.get_price_boundary("v1") == (100, 900)
    assert calls == ["v1"]
