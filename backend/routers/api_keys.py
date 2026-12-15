"""Create and revoke Mark API keys. Requires the signed-in account, not an API key."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.dependencies import get_current_user
from backend.models import User
from backend.services.public_api.keys import TooManyKeys, create_api_key, list_api_keys, revoke_api_key
from backend.services.public_api.schemas import ApiKeyCreate, ApiKeyCreated, ApiKeyOut

router = APIRouter(prefix="/api/account/api-keys", tags=["API keys"])


@router.get("", response_model=list[ApiKeyOut], summary="List API keys")
def list_keys(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Keys for the signed-in user. Secrets are not included."""
    return list_api_keys(db, user)


@router.post("", response_model=ApiKeyCreated, status_code=201, summary="Create an API key")
def create_key(
    body: ApiKeyCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Mint a key. The full secret is in this response only."""
    try:
        row, secret = create_api_key(db, user, body.name)
    except TooManyKeys as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiKeyCreated(key=secret, api_key=ApiKeyOut.model_validate(row))


@router.delete("/{key_id}", response_model=ApiKeyOut, summary="Revoke an API key")
def revoke_key(
    key_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Revoke a key. A revoked key cannot call the leads API or the MCP server."""
    row = revoke_api_key(db, user, key_id)
    if row is None:
        raise HTTPException(status_code=404, detail="API key not found")
    return row
