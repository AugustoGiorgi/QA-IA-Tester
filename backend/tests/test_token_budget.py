import asyncio
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import Barrier, Lock
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException
from services.token_budget import TokenBudget


class Limits:
    def __init__(self, cookie=None, daily=None):
        self.lock = Lock()
        self.doc = {"cookie": cookie, "daily": daily, "revision": 1, "holds": []}
        self.sync = None

    def find_one(self, query):
        with self.lock:
            result = deepcopy(self.doc)
        if self.sync and result["revision"] == 1:
            self.sync.wait(4)
        return result

    def update_one(self, where, change):
        with self.lock:
            matched = self.doc["revision"] == where["revision"]
            if matched:
                self.doc.update(change["$set"])
                self.doc["revision"] += change["$inc"]["revision"]
            return SimpleNamespace(matched_count=int(matched))


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 17, 2, 59, tzinfo=timezone.utc)
        self.store = Limits()
        self.logs = Mock()
        self.logs.aggregate.return_value = []
        self.db = {"QATokenLimits": self.store, "QAAuditLogs": self.logs}

    def reserve(self, person, moment=None):
        budget = TokenBudget(person, moment or self.start)
        return budget.reserve(self.db, [{"role": "user", "content": "Hola"}], 16000, None)

    def test_empty_never_reserves_or_aggregates(self):
        self.assertEqual(self.reserve("a"), 16000)
        self.store.doc = None
        self.assertEqual(self.reserve("b"), 16000)
        self.logs.aggregate.assert_not_called()

    def test_cookie_cap_independent_of_other_profiles_and_midnight(self):
        self.store.doc["cookie"] = 1000
        self.assertLess(self.reserve("a"), 1000)
        with self.assertRaises(HTTPException) as ctx:
            self.reserve("a", self.start.replace(hour=3))
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("cookie", ctx.exception.detail)
        self.assertGreater(self.reserve("b"), 0)

    def test_team_cap_is_shared_until_midnight_buenos_aires(self):
        self.store.doc["daily"] = 1500
        self.reserve("a")
        with self.assertRaises(HTTPException) as ctx:
            self.reserve("b")
        self.assertIn("equipo", ctx.exception.detail)
        self.assertGreater(self.reserve("b", self.start.replace(hour=3)), 0)
        self.assertEqual([h["day"] for h in self.store.doc["holds"]], ["2026-12-16", "2026-12-17"])

    def test_simultaneous_requests_only_one_spends_last_tokens(self):
        self.store.doc["daily"] = 1500
        self.store.sync = Barrier(2)
        def run(person):
            try:
                self.reserve(person)
                return 200
            except HTTPException as exc:
                return exc.status_code
        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(run, ["a", "b"])), [200, 429])
        self.assertEqual(len(self.store.doc["holds"]), 1)

    def test_smaller_remaining_cap_and_release_after_audit(self):
        self.store.doc.update(cookie=2000, daily=10000)
        self.logs.aggregate.return_value = [{"cookie": 500, "daily": 9500}]
        budget = TokenBudget("a", self.start)
        allowed = budget.reserve(self.db, [], 16000, None)
        self.assertEqual(allowed, 500 - 128)
        self.assertEqual(self.store.doc["holds"][0]["tokens"], 500)
        store = SimpleNamespace(update_one=AsyncMock())
        asyncio.run(budget.release({"QATokenLimits": store}))
        self.assertEqual(store.update_one.await_args.args[1]["$pull"]["holds"]["request"], budget.request)

    def test_denial_happens_before_model_call(self):
        from profile_fixture import profile_client
        from test_qa_profiles import app, PROFILE, NAME
        from services import ai
        with profile_client(app, declared=False) as client:
            client.post(PROFILE, json=NAME).raise_for_status()
            client.profile_db["QATokenLimits"] = self.store
            client.profile_db["QAAuditLogs"].aggregate = self.logs.aggregate
            self.store.doc.update(daily=5)
            with patch.object(ai.client.chat.completions, "create") as sync, patch.object(
                    ai.async_client.chat.completions, "create", AsyncMock()) as async_call:
                result = client.post("/api/testcases/fixture")
                self.assertEqual(result.status_code, 429)
                sync.assert_not_called()
                async_call.assert_not_called()
                self.assertEqual(client.profile_db["QAAuditLogs"][-1]["total_tokens"], 0)
