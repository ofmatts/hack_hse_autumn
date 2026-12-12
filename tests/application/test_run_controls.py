import asyncio
from unittest import IsolatedAsyncioTestCase

from httpx import ASGITransport, AsyncClient

from tests.stand.app import stand


class RunControlTests(IsolatedAsyncioTestCase):
    async def test_live_limit_pause_resume_and_fresh_restart(self):
        async with (
            stand(delay=0.15) as app,
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api,
        ):
            config = (
                (await api.patch("/api/config", json={"max_parallel": 1})).raise_for_status().json()
            )
            self.assertEqual(config["max_parallel"], 1)
            for invalid in (0, 9, True, 1.5, "2"):
                self.assertEqual(
                    (await api.patch("/api/config", json={"max_parallel": invalid})).status_code,
                    422,
                )
            plan = (await api.post("/api/plans", json={"goal": "Исследовать спрос"})).json()
            url = f"/api/plans/{plan['id']}"
            run = (await api.post(url + "/approve-and-run", json={"version": 1})).json()
            run_url = f"/api/runs/{run['id']}"

            async def wait_for(predicate, path=run_url):
                async with asyncio.timeout(5):
                    while True:
                        current = (await api.get(path)).raise_for_status().json()
                        if predicate(current):
                            return current
                        await asyncio.sleep(0.01)

            await wait_for(
                lambda value: any(s["status"] == "RUNNING" for s in value["steps"].values())
            )
            self.assertEqual((await api.post(run_url + "/restart")).status_code, 409)
            (await api.post(run_url + "/pause")).raise_for_status()
            paused = await wait_for(lambda value: value["status"] == "PAUSED")
            successful = {
                name: step
                for name, step in paused["steps"].items()
                if step["status"] == "SUCCEEDED"
            }
            self.assertEqual(len(successful), 1)
            self.assertEqual(paused["peak_parallel"], 1)
            self.assertTrue(any(step["status"] == "PENDING" for step in paused["steps"].values()))
            self.assertEqual((await api.get(run_url)).json(), paused)
            (await api.post(run_url + "/resume")).raise_for_status()
            complete = await wait_for(lambda value: value["status"] == "SUCCEEDED")
            for name, step in successful.items():
                self.assertEqual(complete["steps"][name], step)
            events = (await api.get(run_url + "/events")).json()["events"]
            self.assertEqual(sum(event["name"] == "agent.started" for event in events), 3)
            restarted = (await api.post(run_url + "/restart")).raise_for_status().json()
            self.assertNotEqual(restarted["id"], run["id"])
            self.assertNotEqual(restarted["trace_id"], run["trace_id"])
            self.assertTrue(all(s["status"] == "PENDING" for s in restarted["steps"].values()))
            self.assertEqual((await api.get(url)).json()["run_id"], restarted["id"])
            self.assertEqual((await api.post(run_url + "/restart")).json()["id"], restarted["id"])
            self.assertEqual((await api.get(run_url)).json(), complete)
            await wait_for(
                lambda value: value["status"] == "SUCCEEDED", f"/api/runs/{restarted['id']}"
            )
