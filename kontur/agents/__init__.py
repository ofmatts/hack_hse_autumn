"""Research agents. Construction performs no network or environment access."""

from typing import Literal

import httpx

from kontur.contracts import DomainError, Mode, Model, ToolGateway, Tracer
from kontur.contracts.research import PageReader

from .demo import FixtureModel, FixturePageReader
from .planner import PlannerAgent
from .providers import ChatClient
from .settings import AgentLimits
from .validation import OutputValidator
from .worker import ResearchWorker

__all__ = [
    "AgentLimits",
    "ChatClient",
    "OutputValidator",
    "PlannerAgent",
    "ResearchWorker",
    "build_research_agents",
]


def build_research_agents(
    *,
    mode: Mode,
    tools: ToolGateway,
    tracer: Tracer,
    pages: PageReader | None = None,
    model_adapter: Model | None = None,
    client: httpx.AsyncClient | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
    limits: AgentLimits | None = None,
    timeout: float = 40,
    max_output_tokens: int = 16_384,
    token_parameter: Literal[
        "max_completion_tokens", "max_tokens"
    ] = "max_completion_tokens",
    json_mode: bool = True,
    reasoning_effort: str | None = None,
) -> tuple[PlannerAgent, ResearchWorker]:
    """Return ResearchPlanner/ResearchWorker; client and gateway lifetimes belong to bootstrap."""
    limits = limits or AgentLimits()
    if mode == "demo":
        if model_adapter is not None:
            raise ValueError("Demo uses an explicit synthetic model")
        adapter = FixtureModel(tracer=tracer)
        pages = pages if pages is not None else FixturePageReader()
    elif mode == "live":
        if pages is None:
            raise DomainError(
                "TOOLS_UNAVAILABLE", "Live research requires a full-page reader"
            )
        if model_adapter is not None:
            adapter = model_adapter
        else:
            if client is None or endpoint is None or model is None:
                raise ValueError(
                    "Live mode requires a client, completion endpoint and model"
                )
            adapter = ChatClient(
                client=client,
                endpoint=endpoint,
                model=model,
                api_key=api_key,
                tracer=tracer,
                limits=limits,
                timeout=timeout,
                max_output_tokens=max_output_tokens,
                token_parameter=token_parameter,
                json_mode=json_mode,
                reasoning_effort=reasoning_effort,
            )
    else:
        raise ValueError("mode must be live or demo")
    validator = OutputValidator(max_output_bytes=limits.max_output_bytes)
    return (
        PlannerAgent(
            model=adapter,
            tools=tools,
            tracer=tracer,
            validator=validator,
            limits=limits,
        ),
        ResearchWorker(
            model=adapter,
            tools=tools,
            tracer=tracer,
            pages=pages,
            limits=limits,
            validator=validator,
        ),
    )
