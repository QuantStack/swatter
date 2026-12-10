"""DAP message helpers."""

from __future__ import annotations

from typing import Optional


class DebugError(Exception):
    """Raised by request handlers; becomes a failed response."""


def event(name: str, body: Optional[dict] = None) -> dict:
    return {"type": "event", "event": name, "body": body or {}}


def response(request: dict, body: Optional[dict] = None) -> dict:
    return {
        "type": "response",
        "request_seq": request.get("seq", 0),
        "command": request.get("command", ""),
        "success": True,
        "body": body or {},
    }


def error_response(request: dict, message: str) -> dict:
    msg = response(request)
    msg["success"] = False
    msg["message"] = message
    return msg
