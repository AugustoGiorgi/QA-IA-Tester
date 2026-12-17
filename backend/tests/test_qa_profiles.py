import asyncio
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("OPENAI_API_KEY", "test-only")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI, HTTPException
from starlette.concurrency import run_in_threadpool
from profile_fixture import profile_client
from services import ai, qa_audit, qa_profiles
import qa_usage


PROFILE = "/api/qa-profile"
NAME = {"first_name": "María  José ", "last_name": "O'Neill"}
app = FastAPI()
app.include_router(qa_profiles.router)
app.add_middleware(qa_audit.ProfileAuditMiddleware)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


@app.post("/api/testcases/{document}")
async def generate(document: str):
    prompts = [{"role": "user", "content": document}]
    await asyncio.gather(run_in_threadpool(ai.complete, prompts), ai.complete_async(prompts))
    return {"done": True}


@app.get("/api/files/{code}")
async def download(code: int):
    if code >= 400:
        raise HTTPException(code, detail="Failed or cancelled")
    return {"success": True}


class ProfilesTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.client = stack.enter_context(profile_client(app, declared=False))
        self.profiles = self.client.profile_db[qa_profiles.PROFILES]
        self.events = self.client.profile_db[qa_audit.AUDIT]

    def test_requires_only_two_fields_before_processing(self):
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get(PROFILE).json(), {"profile": None})
        self.assertEqual(self.client.get("/api/files/200").status_code, 428)
        for data in ({"first_name": "A"}, {**NAME, "last_name": " "}, {**NAME, "role": "admin"},
                     {**NAME, "first_name": "<tag>"}, {**NAME, "last_name": "99"}):
            self.assertEqual(self.client.post(PROFILE, json=data).status_code, 422)
        self.assertEqual(self.client.post(PROFILE, json=NAME, headers={"origin": "https://other"}).status_code, 403)
        self.assertFalse(self.profiles)
        self.assertFalse(self.events)

    def test_rotation_expiry_and_distinct_declarations(self):
        response = self.client.post(PROFILE, json=NAME, headers={"origin": "https://testserver"})
        self.assertEqual(response.status_code, 200)
        cookie = response.headers["set-cookie"]
        for field in ("HttpOnly", "Secure", "SameSite=strict", "Path=/", "Max-Age=15552000"):
            self.assertIn(field, cookie)
        old = self.client.cookies.get(qa_profiles.COOKIE)
        self.assertNotIn(old, str(self.profiles))
        self.assertNotIn("Neill", cookie)
        current = self.client.get(PROFILE)
        self.assertEqual(current.json(), {"profile": {**NAME, "first_name": "María José"}})
        self.assertIn("no-store", current.headers["cache-control"])
        self.client.get("/api/files/200")
        first = self.events[0]["profile_id"]
        self.client.post(PROFILE, json=NAME).raise_for_status()
        self.client.get("/api/files/200")
        second = self.events[1]["profile_id"]
        self.assertNotEqual(first, second)
        self.assertIn("retired_at", self.profiles[first])
        replay = self.client.get(PROFILE, headers={"cookie": f"{qa_profiles.COOKIE}={old}"})
        self.assertIsNone(replay.json()["profile"])
        self.profiles[second]["expires_at"] -= timedelta(days=181)
        self.assertEqual(self.client.get("/api/files/200").status_code, 428)
        self.client.cookies.clear()
        self.assertIsNone(self.client.get(PROFILE).json()["profile"])
        self.assertEqual([row["profile_id"] for row in self.events], [first, second])

    def test_counts_threads_and_async_usage_without_payloads(self):
        self.client.post(PROFILE, json=NAME).raise_for_status()
        response = SimpleNamespace(
            model="test-model", usage=SimpleNamespace(prompt_tokens=30, completion_tokens=8,
                prompt_tokens_details=SimpleNamespace(cached_tokens=12)),
            choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="private-answer"))],
        )
        with patch.object(ai.client.chat.completions, "create", return_value=response), patch.object(
                ai.async_client.chat.completions, "create", AsyncMock(return_value=response)):
            self.client.post("/api/testcases/private.docx?data=sensitive").raise_for_status()
        event, = self.events
        self.assertEqual(event["module"], "testcases")
        self.assertEqual(event["action"], "generate")
        self.assertEqual((event["input_tokens"], event["output_tokens"], event["cached_tokens"]), (60, 16, 24))
        self.assertEqual(event["total_tokens"], 76)
        self.assertTrue(event["usage_complete"])
        self.assertEqual(len(event["model_calls"]), 2)
        for secret in ("private", "sensitive", "Neill", self.client.cookies.get(qa_profiles.COOKIE)):
            self.assertNotIn(secret, str(event))

    def test_change_during_generation_keeps_original_profile(self):
        self.client.post(PROFILE, json=NAME).raise_for_status()
        original, = self.profiles
        started, finish = Event(), Event()

        def wait_for_change(messages):
            started.set()
            self.assertTrue(finish.wait(5))

        with patch.object(ai, "complete", side_effect=wait_for_change), patch.object(
                ai, "complete_async", AsyncMock()), ThreadPoolExecutor(1) as pool:
            job = pool.submit(self.client.post, "/api/testcases/example")
            self.assertTrue(started.wait(5))
            try:
                self.client.post(PROFILE, json={"first_name": "Otro", "last_name": "Perfil"}).raise_for_status()
                self.client.get("/api/files/200").raise_for_status()
            finally:
                finish.set()
            job.result().raise_for_status()
        download, generation = self.events
        self.assertEqual(generation["profile_id"], original)
        self.assertNotEqual(download["profile_id"], original)

    def test_unavailable_usage_not_equated_with_no_model_call(self):
        self.client.post(PROFILE, json=NAME).raise_for_status()
        for status in (200, 499, 422):
            self.client.get(f"/api/files/{status}")
        self.assertEqual([event["status"] for event in self.events], ["ok", "cancelled", "error"])
        self.assertTrue(all(event["usage_complete"] and not event["total_tokens"] for event in self.events))
        with patch.object(ai.client.chat.completions, "create", side_effect=RuntimeError()), patch.object(
                ai.async_client.chat.completions, "create", AsyncMock(side_effect=RuntimeError())):
            with self.assertRaises(RuntimeError):
                self.client.post("/api/testcases/fixture")
        self.assertFalse(self.events[-1]["usage_complete"])
        self.assertEqual(self.events[-1]["status"], "error")

    def test_private_report_uses_local_midnight_and_flags_partial_totals(self):
        day = date(2026, 12, 17)
        period = qa_usage.daily_pipeline(day)[0]["$match"]["created_at"]
        self.assertEqual(period["$gte"], datetime(2026, 12, 17, 3, tzinfo=timezone.utc))
        self.assertEqual(period["$lt"] - period["$gte"], timedelta(days=1))

        async def rows(_):
            for key, total in (("first-id", 90), ("second-id", 32)):
                yield dict(_id=key, name="Mismo Nombre", input=total, output=0, tokens=total,
                           operations=2, incomplete=int(total == 32))

        stream = StringIO()
        fake_db = {qa_audit.AUDIT: SimpleNamespace(aggregate=rows)}
        with patch.object(qa_usage, "_db", return_value=fake_db), redirect_stdout(stream):
            asyncio.run(qa_usage.report(day))
        output = stream.getvalue()
        self.assertNotIn("first-id", output)
        self.assertEqual(output.count("Mismo Nombre"), 2)
        self.assertIn("122 tokens", output)
        self.assertIn("consumo incompleto: 1", output)
