"""Email lookup must not crawl: two lookups at a time took ~85 minutes for 1,100 leads."""
import importlib

from backend import config


def test_default_enrichment_parallelism_is_not_a_crawl(monkeypatch):
    monkeypatch.delenv("ENRICHMENT_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("MARK_ENRICHMENT_PARALLELISM", raising=False)
    try:
        reloaded = importlib.reload(config)
        assert reloaded.ENRICHMENT_PARALLELISM == reloaded.DEFAULT_ENRICHMENT_PARALLELISM >= 6
        monkeypatch.setenv("MARK_ENRICHMENT_PARALLELISM", "3")
        assert importlib.reload(config).ENRICHMENT_PARALLELISM == 3
    finally:
        monkeypatch.delenv("MARK_ENRICHMENT_PARALLELISM", raising=False)
        importlib.reload(config)
