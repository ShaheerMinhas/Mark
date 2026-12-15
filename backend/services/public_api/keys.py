"""Mark-issued API keys. The plaintext secret is returned once and never stored."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from sqlalchemy.orm import Session

from backend.models import ApiKey, User

KEY_PREFIX = "mk_live_"
MAX_ACTIVE_KEYS = 20


class TooManyKeys(Exception):
    """The account already has the maximum number of active keys."""


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create_api_key(db: Session, user: User, name: str) -> tuple[ApiKey, str]:
    label = " ".join((name or "").split())
    if not label:
        raise ValueError("Key name is required")
    active = (
        db.query(ApiKey)
        .filter(ApiKey.user_id == user.id, ApiKey.revoked_at.is_(None))
        .count()
    )
    if active >= MAX_ACTIVE_KEYS:
        raise TooManyKeys(f"At most {MAX_ACTIVE_KEYS} active API keys")
    secret = KEY_PREFIX + secrets.token_urlsafe(32)
    row = ApiKey(
        user_id=user.id,
        name=label[:120],
        prefix=secret[:16],
        key_hash=_hash(secret),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row, secret


def list_api_keys(db: Session, user: User) -> list[ApiKey]:
    return (
        db.query(ApiKey)
        .filter(ApiKey.user_id == user.id)
        .order_by(ApiKey.created_at.desc(), ApiKey.id.desc())
        .limit(50)
        .all()
    )


def revoke_api_key(db: Session, user: User, key_id: int) -> ApiKey | None:
    from datetime import datetime

    row = db.query(ApiKey).filter(ApiKey.id == key_id, ApiKey.user_id == user.id).first()
    if row is None:
        return None
    if row.revoked_at is None:
        row.revoked_at = datetime.utcnow()
        db.commit()
        db.refresh(row)
    return row


def verify_api_key(db: Session, presented: str) -> ApiKey | None:
    """Return the key row when the secret matches an active key for an active user."""
    token = (presented or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token.startswith(KEY_PREFIX) or len(token) < 20:
        return None
    digest = _hash(token)
    row = (
        db.query(ApiKey)
        .filter(ApiKey.key_hash == digest, ApiKey.revoked_at.is_(None))
        .first()
    )
    # Compare even on a miss so the missing-key path is not obviously shorter.
    hmac.compare_digest(digest, row.key_hash if row is not None else digest)
    if row is None:
        return None
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        return None
    return row
