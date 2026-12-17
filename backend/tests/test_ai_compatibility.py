import json
import sys
import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import AsyncMock

import httpx
from openai import OpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services import ai
from services.skills import SKILL_NAMES, skill_profile


def response(content='ok', reason='stop', refusal=None):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason=reason, message=SimpleNamespace(content=content, refusal=refusal))])


class AICompatibilityTests(unittest.TestCase):
    def test_all_profiles_apply_identically_to_sync_and_async_calls(self):
        async def exercise():
            messages = [{"role": "user", "content": "example"}]
            with patch.object(ai, "MODEL", "gpt-5.4"), patch.object(ai, "REASONING_EFFORT", "high"), \
                    patch.object(ai.client.chat.completions, "create", return_value=response()) as sync, \
                    patch.object(ai.async_client.chat.completions, "create", new=AsyncMock(return_value=response())) as async_call:
                for name in SKILL_NAMES:
                    profile = skill_profile(name)
                    for complex_request in (False, True):
                        with self.subTest(skill=name, complex_request=complex_request):
                            kwargs = dict(operation=name, max_tokens=1500, complex_request=complex_request)
                            ai.chat_completion(messages, **kwargs)
                            await ai.chat_completion_async(messages, **kwargs)
                            body = sync.call_args.kwargs
                            self.assertEqual(body, async_call.call_args.kwargs)
                            effort = profile.complex_reasoning_effort if complex_request else None
                            effort = effort or profile.reasoning_effort
                            self.assertEqual(body["extra_body"], {"reasoning_effort": effort, "max_completion_tokens": 1500})
                            self.assertEqual(body["messages"], messages)
                            self.assertNotIn("top_p", body)
                            if effort == "none":
                                self.assertEqual(body["temperature"], profile.temperature)
                            else:
                                self.assertNotIn("temperature", body)
                self.assertEqual(sync.call_count, len(SKILL_NAMES) * 2)
                self.assertEqual(async_call.await_count, sync.call_count)
        asyncio.run(exercise())

    def test_profiles_respect_model_compatibility_and_preserve_reserved_ceiling(self):
        with patch.object(ai, "reserve", return_value=380), \
                patch.object(ai.client.chat.completions, "create", return_value=response()) as create:
            with patch.object(ai, "MODEL", "gpt-5.4-2026-03-05"):
                ai.chat_completion([], operation="evidencias", max_tokens=500)
                self.assertEqual(create.call_args.kwargs["temperature"], 0)
                self.assertEqual(create.call_args.kwargs["extra_body"],
                                 {"max_completion_tokens": 380, "reasoning_effort": "none"})
            with patch.object(ai, "MODEL", "gpt-5"), patch.object(ai, "REASONING_EFFORT", "medium"):
                ai.chat_completion([], operation="evidencias")
                self.assertNotIn("temperature", create.call_args.kwargs)
                self.assertEqual(create.call_args.kwargs["extra_body"]["reasoning_effort"], "medium")
            with patch.object(ai, "MODEL", "gpt-4.1"):
                ai.chat_completion([], operation="sql-chat")
                self.assertEqual(create.call_args.kwargs["temperature"], 0)
                self.assertNotIn("extra_body", create.call_args.kwargs)
                self.assertEqual(create.call_args.kwargs["max_tokens"], 380)

    def test_usage_logs_metrics_without_prompt_or_output_content(self):
        candidate = response('private generated text')
        candidate.usage = SimpleNamespace(prompt_tokens=120, completion_tokens=45,
                                         prompt_tokens_details=SimpleNamespace(cached_tokens=80))
        with patch.object(ai.client.chat.completions, 'create', return_value=candidate), \
             self.assertLogs('qa_doc_analyzer.ai', level='INFO') as logs:
            ai.complete([{'role': 'user', 'content': 'private source text'}], operation='entendimiento')
        output = '\n'.join(logs.output)
        for expected in ('operation=entendimiento', 'input_tokens=120', 'cached_tokens=80', 'output_tokens=45'):
            self.assertIn(expected, output)
        self.assertNotIn('private', output)

    def test_async_completion_supports_cancelling_inflight_generation(self):
        async def run():
            started = asyncio.Event()

            async def pending_request(**kwargs):
                started.set()
                await asyncio.Event().wait()

            with patch.object(ai.async_client.chat.completions, 'create', new_callable=AsyncMock, side_effect=pending_request):
                task = asyncio.create_task(ai.complete_async([{'role': 'user', 'content': 'test'}]))
                await started.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(run())

    def test_gpt54_actual_sdk_payload_keeps_images_and_json(self):
        captured = []
        def handler(request):
            captured.append(json.loads(request.content))
            return httpx.Response(200, json={
                'id': 'test', 'object': 'chat.completion', 'created': 0, 'model': 'gpt-5.4',
                'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {'role': 'assistant', 'content': '{"ok":true}'}}],
            })
        messages = [{'role': 'user', 'content': [{'type': 'text', 'text': 'Devuelve JSON'}, {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,fixture'}}]}]
        with httpx.Client(transport=httpx.MockTransport(handler)) as transport:
            with OpenAI(api_key='test-only', http_client=transport) as client:
                with patch.object(ai, 'client', client), patch.object(ai, 'MODEL', 'gpt-5.4'), patch.object(ai, 'REASONING_EFFORT', 'medium'):
                    result = ai.chat_completion(messages, max_tokens=20000, response_format={'type': 'json_object'})
        body = captured[0]
        self.assertEqual(body['reasoning_effort'], 'medium')
        self.assertEqual(body['max_completion_tokens'], 20000)
        self.assertEqual(body['messages'], messages)
        self.assertEqual(body['response_format'], {'type': 'json_object'})
        for field in ['temperature', 'top_p', 'max_tokens']:
            self.assertNotIn(field, body)
        self.assertEqual(json.loads(result.choices[0].message.content), {'ok': True})

    def test_rejects_truncated_empty_refused_results(self):
        for candidate in [response('partial', 'length'), response(''), response(' ', 'stop'), response('no', 'content_filter'), response('no', refusal='refused'), SimpleNamespace(choices=[])]:
            with self.subTest(candidate=candidate), patch.object(ai.client.chat.completions, 'create', return_value=candidate):
                with self.assertRaises(ai.AIResponseError):
                    ai.complete([{'role': 'user', 'content': 'test'}])

    def test_explicit_legacy_model_remains_compatible(self):
        with patch.object(ai, 'MODEL', 'gpt-4.1'), patch.object(ai.client.chat.completions, 'create', return_value=response()) as create:
            self.assertEqual(ai.complete([{'role': 'user', 'content': 'test'}]), 'ok')
        body = create.call_args.kwargs
        self.assertIn('temperature', body)
        self.assertNotIn('extra_body', body)


if __name__ == '__main__':
    unittest.main()
