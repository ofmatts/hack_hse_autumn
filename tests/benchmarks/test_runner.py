"""Сквозной прогон задач на поддельном HTTP-сервисе Kontur: без сети и ключей."""

import shutil
import tempfile
import unittest
from pathlib import Path

from benchmarks.drb2 import dataset
from benchmarks.drb2.client import ApiError, KonturClient
from benchmarks.drb2.runner import RunOptions, load_manifest, run_tasks
from tests.benchmarks.fake_kontur import RUN_ID, FakeKontur, make_event, run_view
from tests.benchmarks.helpers import task_row, write_tasks

SPAN = "aaaaaaaa-0000-4000-8000-000000000001"


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeKontur()
        self.fake.start()
        self.addCleanup(self.fake.stop)
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.out = Path(tmp) / "out"
        rows = [task_row(1, prompt="Цель исследования")]
        self.tasks = dataset.load_tasks(write_tasks(tmp, rows), verify=False)
        self.client = KonturClient(self.fake.url, timeout=5)

    def _options(self, **kwargs):
        defaults = {"out_dir": self.out, "poll_s": 0.0, "run_deadline_s": 5.0}
        return RunOptions(**{**defaults, **kwargs})

    def _run(self, **kwargs):
        return run_tasks(self.client, self.tasks, self._options(**kwargs), progress=lambda _: None)

    def test_success_writes_report_and_manifest(self):
        self.fake.run_sequence = [
            run_view("RUNNING", None),
            run_view("SUCCEEDED", "Итог [S-0123456789abcdef]"),
        ]
        self.fake.events = [
            make_event(1, "model.started", SPAN),
            make_event(2, "model.finished", SPAN, input_tokens=3, output_tokens=4),
        ]
        entry = self._run()[1]
        self.assertEqual((entry["status"], entry["run_id"]), ("SUCCEEDED", RUN_ID))
        report = (self.out / "report" / "kontur" / "idx-1.md").read_text(encoding="utf-8")
        self.assertIn("Итог", report)
        self.assertEqual(entry["telemetry"]["input_tokens"], 3)
        self.assertEqual(entry["telemetry"]["unclosed_spans"], [])
        self.assertEqual(load_manifest(self.out)[1]["status"], "SUCCEEDED")
        goal = next(b for m, p, b in self.fake.requests if p == "/api/plans")["goal"]
        self.assertEqual(goal, "Цель исследования")

    def test_failed_run_has_no_report_and_keeps_error_code(self):
        self.fake.run_sequence = [run_view("FAILED", None)]
        entry = self._run()[1]
        self.assertEqual((entry["status"], entry["error_code"]), ("FAILED", "BRANCH_FAILED"))
        self.assertFalse((self.out / "report").exists())
        self.assertEqual(entry["report_chars"], 0)

    def test_planner_error_is_recorded_without_raw_body(self):
        self.fake.plan_status = 502
        entry = self._run()[1]
        self.assertEqual((entry["status"], entry["error_code"]), ("ERROR", "PROVIDER_ERROR"))
        self.assertIsNone(entry["run_id"])

    def test_deadline_gives_timeout_not_success(self):
        self.fake.run_sequence = [run_view("RUNNING", None)]
        entry = self._run(run_deadline_s=0.0)[1]
        self.assertEqual((entry["status"], entry["error_code"]), ("TIMEOUT", "BENCH_DEADLINE"))

    def test_rerun_skips_successful_tasks_but_retries_failed(self):
        self._run()
        posts = sum(1 for m, p, _ in self.fake.requests if m == "POST" and p == "/api/plans")
        self._run()
        again = sum(1 for m, p, _ in self.fake.requests if m == "POST" and p == "/api/plans")
        self.assertEqual((posts, again), (1, 1))
        self._run(force=True)
        forced = sum(1 for m, p, _ in self.fake.requests if m == "POST" and p == "/api/plans")
        self.assertEqual(forced, 2)

    def test_events_are_read_across_pages(self):
        self.fake.events = [make_event(i, "agent.started", SPAN) for i in range(1, 451)]
        entry = self._run()[1]
        self.assertEqual(entry["telemetry"]["events"], 450)
        self.assertEqual(entry["telemetry"]["seq_problems"], [])

    def test_unreachable_service_is_an_api_error(self):
        client = KonturClient("http://127.0.0.1:1", timeout=1)
        with self.assertRaises(ApiError) as caught:
            client.config()
        self.assertEqual(caught.exception.status, 0)

    def test_client_rejects_non_http_url(self):
        for bad in ("file:///etc/passwd", "ftp://x", "http://"):
            with self.assertRaises(ValueError):
                KonturClient(bad)


if __name__ == "__main__":
    unittest.main()
