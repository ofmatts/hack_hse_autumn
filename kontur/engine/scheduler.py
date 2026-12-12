"""Dependency-driven scheduling with one shared, injected concurrency limit."""

import asyncio
import math
import time

from kontur.contracts import (
    Check,
    Context,
    DomainError,
    Graph,
    OnStep,
    Report,
    Step,
    Task,
    Tracer,
    Worker,
)

from .control import ConcurrencyLimit, ExecutionPaused, agent_slot
from .validation import GraphValidator

_PAUSED = object()

# Only declared agent failures are contained. Storage errors, programming errors
# and cancellation escape to the owner of the run and its recovery mechanism.
NODE_FAILURES = frozenset(
    {
        "NODE_TIMEOUT",
        "PROVIDER_ERROR",
        "NO_EVIDENCE",
        "SOURCE_COLLISION",
        "INVALID_OUTPUT",
        "UNKNOWN_SOURCE",
        "MISSING_COVERAGE",
        "CONTEXT_LIMIT",
        "OUTPUT_LIMIT",
        "TOOL_NOT_APPROVED",
        "DOCUMENT_NOT_FOUND",
        "PDF_INVALID",
        "PDF_ENCRYPTED",
        "PDF_PAGE_RANGE",
        "OCR_REQUIRED",
        "RATE_LIMITED",
        "TOOL_TIMEOUT",
        "TOOL_UNAVAILABLE",
        "TOOL_BAD_RESPONSE",
        "TOOLS_UNAVAILABLE",
        "PDF_RESOURCE_LIMIT",
        "REDDIT_QUERY_REQUIRED",
    }
)


class Scheduler:
    def __init__(
        self,
        *,
        tracer: Tracer,
        semaphore: asyncio.Semaphore | ConcurrencyLimit,
        validator: GraphValidator | None = None,
        node_timeout: float = 90,
    ):
        if isinstance(node_timeout, bool) or not math.isfinite(node_timeout) or node_timeout <= 0:
            raise ValueError("node_timeout must be positive and finite")
        self.tracer = tracer
        self.semaphore = semaphore
        self.validator = validator if validator is not None else GraphValidator()
        self.node_timeout = node_timeout

    def check(self, graph: Graph, *, for_run: bool) -> Check:
        return self.validator.check(graph, for_run=for_run)

    async def execute(
        self,
        graph: Graph,
        worker: Worker,
        update: OnStep,
        ctx: Context,
        *,
        initial_steps: tuple[Step, ...] = (),
        pause: asyncio.Event | None = None,
    ) -> Report | None:
        checked = self.check(graph, for_run=True)
        nodes = {node.id: node for node in graph.nodes}
        tasks: dict[str, asyncio.Task[Report | None]] = {}
        origin = time.monotonic()
        saved = {step.node_id: step for step in initial_steps}
        offset = max((step.finished_ms or 0 for step in initial_steps), default=0)

        def elapsed() -> int:
            return offset + int((time.monotonic() - origin) * 1000)

        async def execute_node(node_id: str) -> Report | None:
            node = nodes[node_id]
            previous = saved.get(node_id)
            if previous is not None and previous.status != "PENDING":
                if previous.status == "RUNNING":
                    raise RuntimeError("Cannot resume an unfinished active worker")
                return previous.report if previous.status == "SUCCEEDED" else None
            parent_results = []
            for parent in node.depends_on:
                parent_results.append((parent, await tasks[parent]))
            parents = tuple(parent_results)
            if any(report is _PAUSED for _, report in parents):
                return _PAUSED
            async with self.tracer.span("agent", ctx, node_id=node.id) as child:
                if any(report is None for _, report in parents):
                    await update(Step(node.id, "SKIPPED", error_code="UPSTREAM_FAILED"), child)
                    return None

                ready_at = time.monotonic()
                async with agent_slot(self.semaphore, pause) as admitted:
                    if not admitted:
                        return _PAUSED
                    await self.tracer.event(
                        child,
                        "agent.ready",
                        wait_ms=int((time.monotonic() - ready_at) * 1000),
                    )
                    started = elapsed()
                    await update(Step(node.id, "RUNNING", started_ms=started), child)
                    task = Task(graph.goal, node, parents, node.id == checked.sink)
                    failure = None
                    report = None
                    timeout = asyncio.timeout(self.node_timeout)
                    try:
                        async with timeout:
                            report = await worker.execute(task, child)
                        if not isinstance(report, Report):
                            raise DomainError("INVALID_OUTPUT", "Worker must return a Report")
                    except TimeoutError:
                        failure = "NODE_TIMEOUT" if timeout.expired() else "PROVIDER_ERROR"
                    except DomainError as error:
                        if error.code not in NODE_FAILURES:
                            raise
                        failure = error.code

                    finished = elapsed()
                    if failure is not None:
                        await update(
                            Step(
                                node.id,
                                "FAILED",
                                error_code=failure,
                                started_ms=started,
                                finished_ms=finished,
                            ),
                            child,
                        )
                        return None
                    await update(
                        Step(
                            node.id,
                            "SUCCEEDED",
                            report=report,
                            started_ms=started,
                            finished_ms=finished,
                        ),
                        child,
                    )
                    return report

        async with asyncio.TaskGroup() as group:
            for node_id in checked.order:
                tasks[node_id] = group.create_task(execute_node(node_id), name=f"agent:{node_id}")
        if any(task.result() is _PAUSED for task in tasks.values()):
            raise ExecutionPaused
        return tasks[checked.sink].result()
