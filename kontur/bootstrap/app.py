import asyncio
from contextlib import aclosing, asynccontextmanager

import httpx
import uvicorn

from kontur.agents import build_research_agents
from kontur.application.dispatcher import Dispatcher
from kontur.application.plans import PlanService
from kontur.application.runs import RunService
from kontur.engine.control import ConcurrencyLimit
from kontur.engine.scheduler import Scheduler
from kontur.integrations.gateway import ToolGateway
from kontur.integrations.mcp import McpClient
from kontur.storage.postgres import PostgresStore
from kontur.storage.telemetry import PgTracer, dsn_connector
from kontur.transport.http import create_app

from .settings import Settings


@asynccontextmanager
async def application(settings: Settings):
    store = PostgresStore(settings.database_url)
    tracer = PgTracer(dsn_connector(settings.database_url))
    limiter = ConcurrencyLimit(settings.max_parallel)
    engine = Scheduler(
        tracer=tracer,
        semaphore=limiter,
        node_timeout=240,
    )

    async with (
        store.dispatcher_lock() as check_lock,
        aclosing(McpClient(settings.tool_env)) as client,
    ):
        await store.migrate()
        await limiter.resize(await store.get_parallel(settings.max_parallel))
        await store.recover()
        tools = ToolGateway(store, client, tracer, settings.mode)
        await tools.available()
        async with httpx.AsyncClient(timeout=90, trust_env=False) as http:
            planner, worker = build_research_agents(
                mode=settings.mode,
                tools=tools,
                tracer=tracer,
                client=http,
                endpoint=settings.endpoint,
                model=settings.model,
                api_key=settings.api_key,
                pages=tools,
                timeout=90,
                reasoning_effort="low"
                if settings.model.startswith("deepseek-")
                else None,
            )
            plans = PlanService(
                store,
                engine,
                planner,
                tracer,
                tools,
                settings.mode,
                research=True,
                max_report_chars=settings.max_report_chars,
            )
            runs = RunService(
                store,
                engine,
                worker,
                tracer,
                tools,
                settings.mode,
                settings.operator_id,
                asyncio.Event(),
                limiter=limiter,
            )
            dispatcher = Dispatcher(runs, check_lock, tools.release_run)
            app = create_app(plans, runs, settings.max_parallel)
            async with asyncio.TaskGroup() as group:
                group.create_task(dispatcher.serve())
                try:
                    yield app
                finally:
                    dispatcher.stop()


async def serve(settings: Settings):
    async with application(settings) as app:
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                host=settings.host,
                port=settings.port,
                workers=1,
                access_log=False,
                log_level=settings.log_level.lower(),
            )
        )
        await server.serve()
