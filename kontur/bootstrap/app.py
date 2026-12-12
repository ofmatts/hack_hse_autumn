import asyncio
from contextlib import aclosing

import httpx
import uvicorn

from kontur.application.dispatcher import Dispatcher
from kontur.application.plans import PlanService
from kontur.application.runs import RunService
from kontur.integrations.gateway import ToolGateway
from kontur.integrations.mcp import McpClient
from kontur.storage.postgres import PostgresStore
from kontur.transport.http import create_app

from .settings import Settings


async def serve(settings: Settings):
    # Integration points provided by the engine, agents and observability branches.
    from kontur.agents import build_agents
    from kontur.engine.scheduler import Scheduler
    from kontur.storage.telemetry import PgTracer

    store = PostgresStore(settings.database_url)
    tracer = PgTracer(settings.database_url)
    engine = Scheduler(tracer=tracer, semaphore=asyncio.Semaphore(settings.max_parallel))

    async with (
        store.dispatcher_lock() as check_lock,
        aclosing(McpClient(settings.tool_env)) as client,
    ):
        await store.recover()
        tools = ToolGateway(store, client, tracer, settings.mode)
        await tools.available()
        async with httpx.AsyncClient(timeout=40, trust_env=False) as http:
            planner, worker = build_agents(
                mode=settings.mode,
                tools=tools,
                tracer=tracer,
                client=http,
                endpoint=settings.endpoint,
                model=settings.model,
                api_key=settings.api_key,
            )
            plans = PlanService(store, engine, planner, tracer, tools, settings.mode)
            runs = RunService(
                store,
                engine,
                worker,
                tracer,
                tools,
                settings.mode,
                settings.operator_id,
                asyncio.Event(),
            )
            dispatcher = Dispatcher(runs, check_lock, tools.release_run)
            app = create_app(plans, runs, settings.max_parallel)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    host="127.0.0.1",
                    port=8000,
                    workers=1,
                    access_log=False,
                    log_level=settings.log_level.lower(),
                )
            )
            async with asyncio.TaskGroup() as group:
                group.create_task(dispatcher.serve())
                try:
                    await server.serve()
                finally:
                    dispatcher.stop()
