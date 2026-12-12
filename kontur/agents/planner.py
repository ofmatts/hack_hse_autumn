from dataclasses import asdict

from kontur.contracts import Context, DomainError, Model, ToolGateway, Tracer
from kontur.contracts.research import ResearchProposal, ResearchRequest

from .jsonio import input_size
from .prompts import PROMPTS
from .settings import AgentLimits
from .validation import OutputValidator


class PlannerAgent:
    def __init__(
        self,
        *,
        model: Model,
        tools: ToolGateway,
        tracer: Tracer,
        validator: OutputValidator | None = None,
        limits: AgentLimits | None = None,
    ):
        self.model, self.tools, self.tracer = model, tools, tracer
        self.validator = validator or OutputValidator()
        self.limits = limits or AgentLimits()

    async def propose(self, request: ResearchRequest, ctx: Context) -> ResearchProposal:
        available = tuple(
            name for name in await self.tools.available() if name in ("web.search", "arxiv.search")
        )
        if not available:
            raise DomainError("TOOLS_UNAVAILABLE", "No research search tools are available")
        payload = {
            "request": asdict(request),
            "available_tools": list(available),
        }
        input_size(payload, PROMPTS["planner.v2"], self.limits.max_input_chars)
        raw = await self.model.complete("planner.v2", payload, ctx)
        try:
            proposal = self.validator.proposal(raw, request, available)
        except DomainError as error:
            await self.tracer.event(
                ctx, "validation.failed", stage="planner", error_code=error.code
            )
            raise
        await self.tracer.event(ctx, "validation.passed", stage="planner")
        return proposal
