"""Attribute each API operation and its model calls to the original declaration."""

import asyncio
import logging
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pymongo.errors import PyMongoError

from services.auth import _db
from services.qa_profiles import browser_profile
from services.token_budget import TokenBudget, current_budget


AUDIT = "QAAuditLogs"
logger = logging.getLogger("qa_doc_analyzer.audit")
# A request may launch several concurrent model calls, including calls in worker threads.
_calls: ContextVar[Optional[List[dict]]] = ContextVar("qa_model_calls", default=None)


def record_model_call(operation, model, usage):
    calls = _calls.get()
    if calls is None:
        return
    details = getattr(usage, "prompt_tokens_details", None)
    calls.append({
        "operation": operation, "model": model,
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "cached_tokens": getattr(details, "cached_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None),
    })


def usage_summary(calls):
    # Cached input is already included in input_tokens, never add it to the total.
    totals = {key: sum(call[key] or 0 for call in calls)
              for key in ("input_tokens", "cached_tokens", "output_tokens")}
    return {
        **totals, "total_tokens": totals["input_tokens"] + totals["output_tokens"],
        "usage_complete": all(c["input_tokens"] is not None and c["output_tokens"] is not None for c in calls),
        "model_calls": calls,
    }


def _activity(scope):
    # Use the matched template, not paths, filenames, uploaded content or query strings.
    route = scope.get("route")
    template = getattr(route, "path", "")
    module = template.split("/")[2] if template.startswith("/api/") else "other"
    if module == "sql-assistant" and template.startswith("/api/sql-assistant/data-queries/"):
        source = scope.get("path_params", {}).get("module")
        if source in ("karate", "postman"):
            module = source
    return module, getattr(route, "name", "unknown")


class ProfileAuditMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or not path.startswith("/api/")
                or path in ("/api/health", "/api/qa-profile") or scope["method"] == "OPTIONS"):
            return await self.app(scope, receive, send)
        try:
            profile = await browser_profile(Request(scope))
        except (PyMongoError, HTTPException):
            return await JSONResponse({"detail": "No se pudo consultar el perfil. Volvé a intentar."},
                                      status_code=503)(scope, receive, send)
        if not profile:
            return await JSONResponse({"detail": "Indicá tu nombre y apellido antes de continuar."},
                                      status_code=428, headers={"Cache-Control": "no-store"})(scope, receive, send)

        started = time.monotonic()
        created_at = datetime.now(timezone.utc)
        calls = []
        token = _calls.set(calls)
        budget = TokenBudget(profile["_id"], created_at)
        previous_budget = current_budget.set(budget)
        status = 500
        disconnected = False
        completed = False

        async def observe_receive():
            nonlocal disconnected
            message = await receive()
            if message["type"] == "http.disconnect" and not completed:
                disconnected = True
            return message

        async def observe_send(message):
            nonlocal status, completed
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                completed = True
            await send(message)

        try:
            await self.app(scope, observe_receive, observe_send)
        except asyncio.CancelledError:
            disconnected = True
            raise
        except Exception:
            status = 500
            raise
        finally:
            _calls.reset(token)
            current_budget.reset(previous_budget)
            module, action = _activity(scope)
            cancelled = disconnected or status == 499
            event = {
                "profile_id": profile["_id"], "created_at": created_at,
                "module": module, "action": action, "method": scope["method"],
                "status": "cancelled" if cancelled else ("error" if status >= 400 else "ok"),
                "http_status": status, "duration_ms": round((time.monotonic() - started) * 1000),
                **usage_summary(calls),
            }
            rejections = scope.get("state", {}).get("upload_rejections")
            if rejections:
                event["upload_rejections"] = rejections
                event["status"] = "blocked" if any(r["status"] == 422 for r in rejections) else "rejected"
            try:
                await asyncio.wait_for(_db()[AUDIT].insert_one(event), timeout=5)
                if budget.held:
                    await asyncio.wait_for(budget.release(_db()), timeout=5)
            except (PyMongoError, HTTPException, asyncio.TimeoutError) as exc:
                # A logging failure cannot undo a completed generation or download.
                logger.error("audit_write_failed module=%s action=%s error=%s", module, action, type(exc).__name__)
