"""Token admission for the shared app. Settings are managed only by the local panel."""
import json
import uuid
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from pymongo.errors import PyMongoError

from services.auth import _db


LOCAL = timezone(timedelta(hours=-3))
current_budget = ContextVar("qa_token_budget", default=None)


def database():
    # The sync path runs either in a worker or inside run_in_threadpool.
    return _db().delegate


def prompt_allowance(messages, response_format):
    # UTF-8 bytes are a conservative bound for text, not an estimate of cost.
    # Images are billed as visual input, not as the bytes of their base64 URL.
    amount = 128
    for message in messages:
        amount += 32
        content = message.get("content", "")
        for part in content if isinstance(content, list) else [content]:
            if isinstance(part, dict) and part.get("type") == "image_url":
                amount += 13000
            else:
                text = part if isinstance(part, str) else json.dumps(part, ensure_ascii=False)
                amount += len(text.encode("utf-8"))
    if response_format:
        amount += len(json.dumps(response_format).encode("utf-8"))
    return amount


def reserve(messages, requested, response_format):
    budget = current_budget.get()
    if budget is None:
        return requested
    try:
        return budget.reserve(database(), messages, requested, response_format)
    except PyMongoError as exc:
        raise HTTPException(503, "No se pudo verificar el cupo de tokens. Volvé a intentar.") from exc


class TokenBudget:
    def __init__(self, profile_id, started):
        self.profile = profile_id
        self.midnight = started.astimezone(LOCAL).replace(hour=0, minute=0, second=0, microsecond=0)
        self.day = self.midnight.date().isoformat()
        self.request = uuid.uuid4().hex
        self.held = False

    def _spent(self, logs, cookie, daily):
        # The audit is the source of truth, including activity before enabling a cap.
        date_range = {"$gte": self.midnight, "$lt": self.midnight + timedelta(days=1)}
        conditions = []
        if cookie:
            conditions.append({"profile_id": self.profile})
        if daily:
            conditions.append({"created_at": date_range})
        today = {"$and": [{"$gte": ["$created_at", date_range["$gte"]]},
                          {"$lt": ["$created_at", date_range["$lt"]]}]}
        result = list(logs.aggregate([
            {"$match": {"$or": conditions}},
            {"$group": {"_id": None,
                        "cookie": {"$sum": {"$cond": [{"$eq": ["$profile_id", self.profile]}, "$total_tokens", 0]}},
                        "daily": {"$sum": {"$cond": [today, "$total_tokens", 0]}}}},
        ]))
        return result[0] if result else {"daily": 0, "cookie": 0}

    def reserve(self, db, messages, requested, response_format):
        store = db["QATokenLimits"]
        for _ in range(8):
            policy = store.find_one({"_id": "global"})
            if not policy or (policy.get("cookie") is None and policy.get("daily") is None):
                return requested
            limits = {key: policy.get(key) for key in ("cookie", "daily")}
            if any(n is not None and (type(n) is not int or n < 1) for n in limits.values()):
                raise HTTPException(503, "Revisá la configuración de límites de tokens.")
            spent = self._spent(db["QAAuditLogs"], **limits)
            now = datetime.now(timezone.utc).timestamp()
            holds = [h for h in policy.get("holds", []) if h["until"] > now]
            for hold in holds:
                if hold["profile"] == self.profile:
                    spent["cookie"] += hold["tokens"]
                if hold["day"] == self.day:
                    spent["daily"] += hold["tokens"]
            remaining, scope = min((limit - spent[key], key) for key, limit in limits.items() if limit)
            needed = prompt_allowance(messages, response_format)
            if remaining < needed + min(256, requested):
                reason = ("El cupo diario del equipo se renueva a las 00:00 de Buenos Aires."
                          if scope == "daily" else "Se alcanzó el cupo disponible de esta cookie.")
                raise HTTPException(429, "No hay suficientes tokens para esta solicitud. " + reason)
            allowed = min(requested, remaining - needed)
            holds.append({"request": self.request, "profile": self.profile, "day": self.day,
                          "tokens": needed + allowed, "until": now + 1800})
            # Compare-and-swap across workers. Keep the reservation until the audit is durable.
            result = store.update_one({"_id": "global", "revision": policy["revision"]},
                                      {"$set": {"holds": holds}, "$inc": {"revision": 1}})
            if result.matched_count:
                self.held = True
                return allowed
        raise HTTPException(503, "Hay varias solicitudes en curso. Volvé a intentar.")

    async def release(self, db):
        if self.held:
            await db["QATokenLimits"].update_one(
                {"_id": "global", "holds.request": self.request},
                {"$pull": {"holds": {"request": self.request}}, "$inc": {"revision": 1}},
            )
