"""Per-key fixed window. The counter lives on the key row so it survives a restart."""

from __future__ import annotations

from datetime import datetime

from backend.database import SessionLocal
from backend.models import ApiKey


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int, limit: int, remaining: int = 0) -> None:
        self.retry_after = max(1, int(retry_after))
        self.limit = int(limit)
        self.remaining = max(0, int(remaining))
        super().__init__(f"Rate limit exceeded. Retry in {self.retry_after}s")


def consume_rate_limit(key_id: int) -> tuple[int, int]:
    """Count one request. Returns ``(limit, remaining)``.

    Uses its own session so the counter commits even when the request later
    rolls back, and so it does not dirty the request's copy of the key row.
    """
    from backend import config

    limit = int(config.API_RATE_LIMIT)
    window = int(config.API_RATE_WINDOW_SECONDS)
    db = SessionLocal()
    try:
        key = db.get(ApiKey, key_id)
        if key is None or key.revoked_at is not None:
            raise RateLimitExceeded(window, limit, 0)
        now = datetime.utcnow()
        start = key.rate_window_start
        elapsed = (now - start).total_seconds() if start is not None else window
        if start is None or elapsed >= window:
            key.rate_window_start = now
            key.rate_window_count = 1
            remaining = limit - 1
        elif int(key.rate_window_count or 0) >= limit:
            raise RateLimitExceeded(int(window - elapsed), limit, 0)
        else:
            key.rate_window_count = int(key.rate_window_count or 0) + 1
            remaining = limit - key.rate_window_count
        key.last_used_at = now
        db.commit()
        return limit, max(0, remaining)
    finally:
        db.close()
