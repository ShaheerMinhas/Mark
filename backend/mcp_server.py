"""Streamable HTTP MCP server for the leads API.

Stateless: every POST carries the API key, and there is no server-sent session.
GET is refused because this server does not push messages. That is the shape
Claude Desktop and Cursor use for a remote MCP endpoint.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy.orm import Session

from backend.database import SessionLocal
from backend.services.public_api.keys import verify_api_key
from backend.services.public_api.limits import RateLimitExceeded, consume_rate_limit
from backend.services.public_api.search import EmptyCriteria, load_lead, load_search, run_lead_search

router = APIRouter(tags=["MCP"])

PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "mark", "version": "1.0.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_leads",
        "description": (
            "Search Mark for people matching job titles, a company, a location, "
            "an industry, or keywords. Returns at most 40 leads (default 30). "
            "Emails are included only when already cached. Missing emails are "
            "marked pending and looked up in the background; call get_search "
            "with the returned search_id to pick them up. The call is capped "
            "to a few seconds of live public search and does not wait for email discovery."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_titles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Roles to match, such as Head of Marketing",
                },
                "company": {"type": "string", "description": "Employer name or domain"},
                "location": {"type": "string", "description": "City, region, or country"},
                "country": {"type": "string", "description": "Country, if separate from location"},
                "industry": {"type": "string"},
                "keywords": {"type": "array", "items": {"type": "string"}},
                "seniority": {
                    "type": "string",
                    "description": "c-level, vp, director, manager, or individual",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 40,
                    "default": 30,
                    "description": "Page size. Maximum 40",
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 2000,
                    "default": 0,
                    "description": "Cached matches to skip. Live discovery runs only at offset 0",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_search",
        "description": (
            "Re-fetch a search by search_id. Emails that finished in the background "
            "are filled in from the cache. The lead list itself does not change."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "search_id": {"type": "string", "description": "search_id from search_leads, prefixed srch_"},
            },
            "required": ["search_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_lead",
        "description": (
            "Look up one lead from a previous search by its numeric id, including "
            "the email if the cache has one now."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lead_id": {"type": "integer", "description": "Lead id returned by search_leads or get_search"},
            },
            "required": ["lead_id"],
            "additionalProperties": False,
        },
    },
]


def _presented(request: Request) -> str:
    header = (request.headers.get("x-api-key") or "").strip()
    if header:
        return header
    return request.headers.get("authorization") or ""


def _rpc_error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_result(msg_id: Any, payload: Any, *, is_error: bool = False) -> dict:
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2, default=str)
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "result": {"content": [{"type": "text", "text": text}], "isError": is_error},
    }


def _call_tool(db: Session, key, name: str, arguments: dict) -> tuple[Any, bool]:
    arguments = arguments or {}
    if name == "search_leads":
        limit = arguments.get("limit", 30)
        offset = arguments.get("offset", 0)
        try:
            limit = int(limit)
            offset = int(offset)
        except (TypeError, ValueError):
            return "limit and offset must be integers", True
        if not 1 <= limit <= 40:
            return "limit must be between 1 and 40", True
        if not 0 <= offset <= 2000:
            return "offset must be between 0 and 2000", True
        try:
            return (
                run_lead_search(
                    db,
                    user_id=key.user_id,
                    api_key_id=key.id,
                    criteria=arguments,
                    limit=limit,
                    offset=offset,
                ),
                False,
            )
        except EmptyCriteria as exc:
            return str(exc), True
    if name == "get_search":
        search_id = str(arguments.get("search_id") or "").strip()
        if not search_id:
            return "search_id is required", True
        found = load_search(db, user_id=key.user_id, public_id=search_id)
        if found is None:
            return "Search not found", True
        return found, False
    if name == "get_lead":
        try:
            lead_id = int(arguments.get("lead_id"))
        except (TypeError, ValueError):
            return "lead_id must be an integer", True
        found = load_lead(db, user_id=key.user_id, person_id=lead_id)
        if found is None:
            return "Lead not found", True
        return found, False
    return f"Unknown tool {name}", True


def _handle_message(db: Session, key, message: Any) -> dict | None:
    if not isinstance(message, dict):
        return _rpc_error(None, -32600, "Invalid request")
    method = message.get("method")
    msg_id = message.get("id")
    has_id = "id" in message
    params = message.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    if not has_id:
        return None
    if method == "initialize":
        requested = str(params.get("protocolVersion") or PROTOCOL_VERSIONS[0])
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "Search Mark's lead cache with search_leads. Emails are returned "
                    "only when already cached. Use get_search to poll for emails that "
                    "were still pending, and get_lead to re-read one person."
                ),
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _rpc_error(msg_id, -32602, "arguments must be an object")
        if name not in {tool["name"] for tool in TOOLS}:
            return _rpc_error(msg_id, -32602, f"Unknown tool {name}")
        payload, is_error = _call_tool(db, key, name, arguments)
        return _tool_result(msg_id, payload, is_error=is_error)
    return _rpc_error(msg_id, -32601, f"Method not found: {method}")


def _wants_sse(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "text/event-stream" in accept and "application/json" not in accept


def _respond(request: Request, payload: Any, status_code: int, extra_headers: dict | None = None):
    headers = {"Cache-Control": "no-cache"}
    if extra_headers:
        headers.update(extra_headers)
    if payload is None:
        return Response(status_code=status_code, headers=headers)
    if _wants_sse(request):
        body = f"event: message\ndata: {json.dumps(payload)}\n\n"
        return Response(content=body, status_code=status_code, media_type="text/event-stream", headers=headers)
    return JSONResponse(payload, status_code=status_code, headers=headers)


@router.post("/mcp")
@router.post("/mcp/")
def mcp_post(request: Request, payload: Any = Body(...)):
    """JSON-RPC endpoint for MCP clients. Send the API key on every request."""
    key_text = _presented(request)
    db: Session = SessionLocal()
    try:
        key = verify_api_key(db, key_text)
        if key is None:
            return JSONResponse(
                _rpc_error(None, -32001, "A valid Mark API key is required"),
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        try:
            limit, remaining = consume_rate_limit(key.id)
        except RateLimitExceeded as exc:
            return JSONResponse(
                _rpc_error(None, -32029, str(exc)),
                status_code=429,
                headers={
                    "Retry-After": str(exc.retry_after),
                    "X-RateLimit-Limit": str(exc.limit),
                    "X-RateLimit-Remaining": "0",
                },
            )
        rate_headers = {
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": str(remaining),
        }
        if isinstance(payload, list):
            if not payload:
                return _respond(request, _rpc_error(None, -32600, "Invalid request"), 400, rate_headers)
            replies = []
            for message in payload:
                reply = _handle_message(db, key, message)
                if reply is not None:
                    replies.append(reply)
            if not replies:
                return _respond(request, None, 202, rate_headers)
            return _respond(request, replies, 200, rate_headers)
        if not isinstance(payload, dict):
            return _respond(request, _rpc_error(None, -32600, "Invalid request"), 400, rate_headers)
        reply = _handle_message(db, key, payload)
        if reply is None:
            return _respond(request, None, 202, rate_headers)
        return _respond(request, reply, 200, rate_headers)
    finally:
        db.close()


@router.get("/mcp")
@router.get("/mcp/")
def mcp_get():
    """This server does not push SSE events. Clients POST JSON-RPC instead."""
    return JSONResponse(
        _rpc_error(None, -32601, "This MCP server is stateless. POST JSON-RPC messages to /mcp."),
        status_code=405,
        headers={"Allow": "POST"},
    )
