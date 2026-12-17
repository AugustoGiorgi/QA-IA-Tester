"""Browser declarations for attribution, never credentials or permissions."""

import hashlib
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pymongo.errors import PyMongoError

from services.auth import _db


router = APIRouter(prefix="/api/qa-profile", tags=["qa-profile"])
PROFILES = "QAProfiles"
MAX_AGE = 180 * 24 * 60 * 60
COOKIE = "__Host-qa_identifier"


class Declaration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    first_name: str = Field(min_length=1, max_length=59)
    last_name: str = Field(min_length=1, max_length=60)

    @field_validator("first_name", "last_name")
    @classmethod
    def name_part(cls, value: str) -> str:
        value = unicodedata.normalize("NFC", " ".join(value.split()))
        if not any(c.isalpha() for c in value) or any(
            not (c.isalpha() or unicodedata.category(c).startswith("M") or c in " .'-\u2019")
            for c in value
        ):
            raise ValueError("Ingresá un nombre y apellido válidos.")
        return value


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def cookie_id(request: Request) -> Optional[str]:
    token = request.cookies.get(COOKIE, "")
    return _digest(token) if re.fullmatch(r"[A-Za-z0-9_-]{43}", token) else None


async def browser_profile(request: Request) -> Optional[dict]:
    key = cookie_id(request)
    if not key:
        return None
    now = datetime.now(timezone.utc)
    return await _db()[PROFILES].find_one_and_update(
        {"_id": key, "expires_at": {"$gt": now}, "retired_at": {"$exists": False}},
        {"$max": {"last_seen_at": now}},
        projection={"first_name": 1, "last_name": 1},
    )


def _public(doc: Optional[dict], response: Response) -> dict:
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Cookie"
    return {"profile": {key: doc[key] for key in ("first_name", "last_name")} if doc else None}


@router.get("")
async def read_profile(request: Request, response: Response):
    try:
        return _public(await browser_profile(request), response)
    except (PyMongoError, HTTPException) as exc:
        raise HTTPException(503, "No se pudo consultar el perfil. Volvé a intentar.") from exc


@router.post("")
async def declare_profile(payload: Declaration, request: Request, response: Response):
    origin = request.headers.get("origin")
    host = request.headers.get("host", "").lower()
    if (request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
            or (origin and origin.lower() not in (f"https://{host}", f"{request.url.scheme}://{host}"))):
        raise HTTPException(403, "La declaración debe hacerse desde la aplicación.")
    now = datetime.now(timezone.utc)
    token = secrets.token_urlsafe(32)
    doc = {
        "_id": _digest(token), **payload.model_dump(), "created_at": now,
        "last_seen_at": now, "expires_at": now + timedelta(seconds=MAX_AGE),
    }
    try:
        profiles = _db()[PROFILES]
        await profiles.insert_one(doc)
        previous = cookie_id(request)
        if previous:
            # Keep the previous declaration so historical operations retain their author.
            await profiles.update_one({"_id": previous, "retired_at": {"$exists": False}},
                                      {"$set": {"retired_at": now}})
    except (PyMongoError, HTTPException) as exc:
        raise HTTPException(503, "No se pudo guardar el perfil. Volvé a intentar.") from exc
    response.set_cookie(COOKIE, token, max_age=MAX_AGE, path="/",
                        secure=True, httponly=True, samesite="strict")
    return _public(doc, response)
