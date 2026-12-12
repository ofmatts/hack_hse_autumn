"""One OpenAI-compatible Chat Completions request, using a borrowed HTTP client."""

import asyncio
import json
import math
from urllib.parse import urlsplit

import httpx

from kontur.contracts import Context, DomainError, Tracer

from .jsonio import load_object
from .prompts import PROMPTS
from .settings import AgentLimits


class _TransientProviderError(DomainError):
    pass


class ChatClient:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        endpoint: str,
        model: str,
        tracer: Tracer,
        api_key: str | None = None,
        limits: AgentLimits | None = None,
        timeout: float = 40,
        max_output_tokens: int = 16_384,
        token_parameter: str = "max_completion_tokens",
        json_mode: bool = True,
        reasoning_effort: str | None = None,
    ):
        parsed = urlsplit(endpoint)
        if (
            not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.fragment
            or parsed.scheme not in ("http", "https")
            or (
                parsed.scheme == "http"
                and parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            )
        ):
            raise ValueError(
                "Expected an approved HTTPS completion endpoint or local HTTP endpoint"
            )
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be configured")
        if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        if type(max_output_tokens) is not int or max_output_tokens < 1:
            raise ValueError("max_output_tokens must be a positive integer")
        if token_parameter not in ("max_completion_tokens", "max_tokens"):
            raise ValueError("Unsupported completion token parameter")
        self.client, self.endpoint, self.model = client, endpoint, model
        self.tracer, self.api_key = tracer, api_key
        self.limits = limits or AgentLimits()
        self.timeout, self.max_output_tokens = timeout, max_output_tokens
        self.token_parameter, self.json_mode = token_parameter, json_mode
        self.reasoning_effort = reasoning_effort

    async def complete(self, template: str, payload: dict, ctx: Context) -> str:
        try:
            async with asyncio.timeout(self.timeout):
                for attempt in range(2):
                    try:
                        return await self._complete_once(template, payload, ctx)
                    except _TransientProviderError as error:
                        if attempt:
                            raise
                        await self.tracer.event(
                            ctx, "model.retry", error_code=error.code
                        )
                        await asyncio.sleep(0.25)
        except TimeoutError:
            raise DomainError(
                "PROVIDER_ERROR", "Model request exceeded its time budget"
            ) from None

    async def _complete_once(self, template: str, payload: dict, ctx: Context) -> str:
        if template not in PROMPTS:
            raise ValueError("Unknown versioned template")
        try:
            serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except TypeError, ValueError, UnicodeError:
            raise DomainError(
                "INVALID_INPUT", "Model payload is not valid JSON"
            ) from None
        input_chars = len(PROMPTS[template]) + len(serialized)
        if input_chars > self.limits.max_input_chars:
            raise DomainError(
                "CONTEXT_LIMIT", "Model input exceeds the character budget"
            )
        request = {
            "model": self.model,
            "stream": False,
            "messages": [
                {"role": "system", "content": PROMPTS[template]},
                {"role": "user", "content": serialized},
            ],
            self.token_parameter: self.max_output_tokens,
        }
        if self.json_mode:
            request["response_format"] = {"type": "json_object"}
        if self.reasoning_effort is not None:
            request["reasoning_effort"] = self.reasoning_effort
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        async with self.tracer.span("model", ctx) as child:
            # Tracer owns the paired started/finished events; these carry statistics.
            await self.tracer.event(
                child,
                "model.request",
                model=self.model,
                template=template,
                input_chars=input_chars,
            )
            try:
                async with asyncio.timeout(self.timeout):
                    async with self.client.stream(
                        "POST",
                        self.endpoint,
                        json=request,
                        headers=headers,
                        timeout=self.timeout,
                        follow_redirects=False,
                    ) as response:
                        if response.status_code != 200:
                            await self.tracer.event(
                                child,
                                "model.response",
                                http_status=response.status_code,
                            )
                            error_type = (
                                _TransientProviderError
                                if response.status_code in {429, 500, 502, 503, 504}
                                else DomainError
                            )
                            raise error_type(
                                "PROVIDER_ERROR", "Model provider rejected the request"
                            )
                        body = bytearray()
                        async for chunk in response.aiter_bytes(chunk_size=65_536):
                            body.extend(chunk)
                            if len(body) > self.limits.max_output_bytes:
                                raise DomainError(
                                    "OUTPUT_LIMIT",
                                    "Provider response exceeds the byte limit",
                                )
            except httpx.HTTPError, TimeoutError:
                raise _TransientProviderError(
                    "PROVIDER_ERROR", "Model request did not complete"
                ) from None
            try:
                data = load_object(
                    body.decode("utf-8"), max_bytes=self.limits.max_output_bytes
                )
                choice = data["choices"][0]
                message = choice["message"]
                content = message["content"]
                if choice.get("finish_reason") == "length":
                    raise DomainError("OUTPUT_LIMIT", "Provider truncated model output")
                if (
                    not isinstance(content, str)
                    or not content.strip()
                    or message.get("tool_calls")
                    or message.get("refusal")
                    or choice.get("finish_reason") not in ("stop", None)
                ):
                    raise ValueError
            except ValueError, KeyError, TypeError, IndexError, UnicodeError:
                raise DomainError(
                    "PROVIDER_ERROR", "Invalid completion response"
                ) from None
            except DomainError as error:
                if error.code == "OUTPUT_LIMIT":
                    raise
                raise DomainError(
                    "PROVIDER_ERROR", "Invalid completion envelope"
                ) from None
            statistics = {"output_chars": len(content), "http_status": 200}
            usage = data.get("usage")
            if isinstance(usage, dict):
                for field, remote in (
                    ("input_tokens", "prompt_tokens"),
                    ("output_tokens", "completion_tokens"),
                ):
                    value = usage.get(remote)
                    if type(value) is int and value >= 0:
                        statistics[field] = value
            await self.tracer.event(child, "model.response", **statistics)
            return content
