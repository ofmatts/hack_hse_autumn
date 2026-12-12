import asyncio
import os
from contextlib import aclosing, asynccontextmanager

from kontur.application.dispatcher import Dispatcher
from kontur.application.plans import PlanService
from kontur.application.runs import RunService
from kontur.integrations.gateway import ToolGateway
from kontur.integrations.mcp import McpClient
from kontur.transport.http import create_app
from .components import Planner, PreparedEngine, Trace, Worker, open_session
from .storage import storage


@asynccontextmanager
async def stand(*, postgres=False, delay=0.1):
    env = {"AGENT_MODE": "demo"}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

    # Replace the installed MCP process only. Keep the client's handshake and routing.
    async with storage(postgres) as (store, event, check_lock):
        async with aclosing(McpClient(env, open_session=open_session)) as client:
            await client.available()
            tracer = Trace(event)
            tools = ToolGateway(store, client, tracer, "demo")
            engine = PreparedEngine(tracer, delay)
            plans = PlanService(store, engine, Planner(), tracer, tools, "demo")
            runs = RunService(
                store,
                engine,
                Worker(tools),
                tracer,
                tools,
                "demo",
                "test-operator",
                asyncio.Event(),
            )
            dispatcher = Dispatcher(runs, check_lock, tools.release_run)
            app = create_app(plans, runs, 3)
            async with asyncio.TaskGroup() as group:
                group.create_task(dispatcher.serve())
                try:
                    yield app
                finally:
                    dispatcher.stop()
