import asyncio
import json

import httpx

from kontur.agents import AgentLimits, ChatClient
from kontur.contracts import DomainError
from tests.engine.helpers import AsyncTestCase, MemoryTracer, context


def completion(content='{"brief":"OK"}', *, finish="stop", usage=None, **message):
    result = {"choices": [{"message": {"content": content, **message}, "finish_reason": finish}]}
    if usage is not None:
        result["usage"] = usage
    return result


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.closed = chunks, False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class ProviderTests(AsyncTestCase):
    async def test_openai_protocol_uses_borrowed_client_and_reports_known_usage(self):
        seen, tracer = [], MemoryTracer()

        async def handler(request):
            seen.append(request)
            return httpx.Response(
                200, json=completion(usage={"prompt_tokens": 12, "completion_tokens": 7})
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = ChatClient(
                client=client,
                endpoint="https://provider.example/v1/chat/completions",
                model="configured-model",
                api_key="PRIVATE-KEY",
                tracer=tracer,
            )
            result = await adapter.complete("brief.v2", {"query": "PRIVATE-QUERY"}, context())
            self.assertEqual(json.loads(result), {"brief": "OK"})
            self.assertFalse(client.is_closed)
        self.assertEqual(len(seen), 1)
        request = json.loads(seen[0].content)
        self.assertEqual(request["model"], "configured-model")
        self.assertEqual(request["response_format"], {"type": "json_object"})
        self.assertIn("max_completion_tokens", request)
        self.assertEqual(request["messages"][0]["role"], "system")
        self.assertIn("PRIVATE-QUERY", request["messages"][1]["content"])
        self.assertEqual(seen[0].headers["Authorization"], "Bearer PRIVATE-KEY")
        recorded = repr(tracer.events)
        self.assertNotIn("PRIVATE-KEY", recorded)
        self.assertNotIn("PRIVATE-QUERY", recorded)
        response = next(fields for _, name, fields in tracer.events if name == "model.response")
        self.assertEqual(response["input_tokens"], 12)
        self.assertEqual(response["output_tokens"], 7)
        self.assertNotIn("model.started", [name for _, name, _ in tracer.events])

    async def test_legacy_token_field_and_json_mode_are_explicit_configuration(self):
        seen, tracer = [], MemoryTracer()

        async def handler(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, json=completion())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = ChatClient(
                client=client,
                endpoint="http://127.0.0.1:8001/v1/chat/completions",
                model="local-model",
                tracer=tracer,
                token_parameter="max_tokens",
                json_mode=False,
            )
            await adapter.complete("brief.v2", {}, context())
        self.assertIn("max_tokens", seen[0])
        self.assertNotIn("max_completion_tokens", seen[0])
        self.assertNotIn("response_format", seen[0])
        response = next(fields for _, name, fields in tracer.events if name == "model.response")
        self.assertNotIn("input_tokens", response)
        self.assertNotIn("output_tokens", response)

    async def test_only_transient_http_errors_retry_without_exposing_body(self):
        for status in (429, 500, 307):
            requests, tracer = [], MemoryTracer()

            async def handler(request, status=status, requests=requests):
                requests.append(request)
                return httpx.Response(
                    status, content=b"PRIVATE-BODY", headers={"Location": "https://other.example/"}
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler), follow_redirects=True
            ) as client:
                adapter = ChatClient(
                    client=client,
                    endpoint="https://provider.example/v1/chat/completions",
                    model="model",
                    tracer=tracer,
                )
                with self.subTest(status=status), self.assertRaises(DomainError) as caught:
                    await adapter.complete("brief.v2", {}, context())
                self.assertEqual(caught.exception.code, "PROVIDER_ERROR")
                self.assertNotIn("PRIVATE-BODY", str(caught.exception))
                self.assertNotIn("PRIVATE-BODY", repr(tracer.events))
            self.assertEqual(len(requests), 1 if status == 307 else 2)

    async def test_transport_exception_is_sanitized(self):
        async def handler(request):
            raise httpx.ReadError("PRIVATE-TOKEN in transport body", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = ChatClient(
                client=client,
                endpoint="https://provider.example/chat/completions",
                model="model",
                tracer=MemoryTracer(),
            )
            with self.assertRaises(DomainError) as caught:
                await adapter.complete("brief.v2", {}, context())
        self.assertEqual(caught.exception.code, "PROVIDER_ERROR")
        self.assertNotIn("PRIVATE-TOKEN", str(caught.exception))

    async def test_context_limit_is_checked_before_network(self):
        calls = []

        async def handler(request):
            calls.append(request)
            return httpx.Response(200, json=completion())

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = ChatClient(
                client=client,
                endpoint="https://provider.example/chat/completions",
                model="model",
                tracer=MemoryTracer(),
                limits=AgentLimits(max_input_chars=10),
            )
            with self.assertRaises(DomainError) as caught:
                await adapter.complete("brief.v2", {}, context())
        self.assertEqual(caught.exception.code, "CONTEXT_LIMIT")
        self.assertEqual(calls, [])

    async def test_stream_size_limit_closes_response(self):
        stream = Chunks([b"x" * 100_000, b"y" * 100_000])

        async def handler(request):
            return httpx.Response(200, stream=stream)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = ChatClient(
                client=client,
                endpoint="https://provider.example/chat/completions",
                model="model",
                tracer=MemoryTracer(),
                limits=AgentLimits(max_output_bytes=1000),
            )
            with self.assertRaises(DomainError) as caught:
                await adapter.complete("brief.v2", {}, context())
        self.assertEqual(caught.exception.code, "OUTPUT_LIMIT")
        self.assertTrue(stream.closed)

    async def test_truncation_tool_requests_and_invalid_envelopes_fail(self):
        cases = (
            (completion(finish="length"), "OUTPUT_LIMIT"),
            (completion(tool_calls=[{"name": "unapproved_search"}]), "PROVIDER_ERROR"),
            ({"choices": []}, "PROVIDER_ERROR"),
            (completion(content=None), "PROVIDER_ERROR"),
        )
        for value, code in cases:

            async def handler(request, value=value):
                return httpx.Response(200, json=value)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                adapter = ChatClient(
                    client=client,
                    endpoint="https://provider.example/chat/completions",
                    model="model",
                    tracer=MemoryTracer(),
                )
                with self.subTest(code=code), self.assertRaises(DomainError) as caught:
                    await adapter.complete("brief.v2", {}, context())
                self.assertEqual(caught.exception.code, code)

    async def test_timeout_and_cancellation_close_stream_without_closing_borrowed_client(self):
        for cancel in (False, True):
            entered = asyncio.Event()

            class WaitingStream(httpx.AsyncByteStream):
                closed = False

                def __init__(self, ready):
                    self.ready = ready

                async def __aiter__(self):
                    self.ready.set()
                    await asyncio.Event().wait()
                    yield b""

                async def aclose(self):
                    self.closed = True

            stream = WaitingStream(entered)

            async def handler(request, stream=stream):
                return httpx.Response(200, stream=stream)

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                adapter = ChatClient(
                    client=client,
                    endpoint="https://provider.example/chat/completions",
                    model="model",
                    tracer=MemoryTracer(),
                    timeout=0.02,
                )
                pending = asyncio.create_task(adapter.complete("brief.v2", {}, context()))
                await asyncio.wait_for(entered.wait(), 2)
                if cancel:
                    pending.cancel()
                with (
                    self.subTest(cancel=cancel),
                    self.assertRaises(asyncio.CancelledError if cancel else DomainError),
                ):
                    await pending
                self.assertTrue(stream.closed)
                self.assertFalse(client.is_closed)
