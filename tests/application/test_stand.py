from unittest import IsolatedAsyncioTestCase

from httpx import ASGITransport, AsyncClient

from tests.stand.app import stand
from tests.stand.check import scenario


class StandTests(IsolatedAsyncioTestCase):
    async def test_success_and_failure_share_one_dispatcher(self):
        async with (
            stand() as app,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api,
        ):
            success, _ = await scenario(api, failure=False)
            failure, events = await scenario(api, failure=True)
            self.assertNotEqual(success["id"], failure["id"])
            self.assertNotEqual(success["trace_id"], failure["trace_id"])
            (failed,) = (event for event in events if event["name"] == "tool.failed")
            self.assertEqual(failed["node_id"], "competition")
            self.assertEqual(failed["fields"]["error_code"], "TOOL_TIMEOUT")
