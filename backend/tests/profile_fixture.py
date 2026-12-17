"""Isolate declarations and audit writes from the shared Mongo database."""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from services import qa_profiles, qa_audit, token_budget


class MemoryProfiles(dict):
    async def insert_one(self, doc):
        self[doc["_id"]] = doc.copy()

    async def update_one(self, query, change):
        doc = self.get(query["_id"])
        if doc and "retired_at" not in doc:
            doc.update(change["$set"])

    async def find_one_and_update(self, query, change, projection):
        doc = self.get(query["_id"])
        if not doc or "retired_at" in doc or doc["expires_at"] <= query["expires_at"]["$gt"]:
            return None
        doc.update(change["$max"])
        return {key: value for key, value in doc.items() if key == "_id" or key in projection}


class MemoryAudit(list):
    async def insert_one(self, doc):
        self.append(doc)


@contextmanager
def profile_client(app, declared=True):
    db = {qa_profiles.PROFILES: MemoryProfiles(), qa_audit.AUDIT: MemoryAudit()}
    limits = MagicMock()
    limits.find_one.return_value = None
    db["QATokenLimits"] = limits
    with patch.object(qa_profiles, "_db", return_value=db), patch.object(qa_audit, "_db", return_value=db), \
            patch.object(token_budget, "database", return_value=db):
        with TestClient(app, base_url="https://testserver") as client:
            client.profile_db = db
            if declared:
                client.post("/api/qa-profile", json={"first_name": "Ana", "last_name": "García"}).raise_for_status()
            yield client
