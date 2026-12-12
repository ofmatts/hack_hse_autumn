"""Итоговая сводка прогона: статистика Kontur, строгая метрика и запись файлов."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from benchmarks.drb2 import dataset
from benchmarks.drb2.scoring import score_payload
from benchmarks.drb2.summary import build_summary, render_markdown, run_statistics, write_summary
from tests.benchmarks.helpers import task_row, write_tasks


def _entry(idx: int, status: str, **extra) -> dict:
    return {"idx": idx, "status": status, "duration_s": 10.0 * idx, **extra}


class SummaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        self.tmp = Path(tmp)
        rows = [task_row(1), task_row(2)]
        self.tasks = dataset.load_tasks(write_tasks(tmp, rows), verify=False)

    def test_run_statistics_aggregates_telemetry_and_failures(self):
        telemetry = {
            "events": 4,
            "input_tokens": 10,
            "output_tokens": None,
            "model_calls": 2,
            "tool_calls": 1,
            "unclosed_spans": [{"name": "tool.started"}],
            "seq_problems": [],
        }
        manifest = {
            1: _entry(1, "SUCCEEDED", telemetry=telemetry, blocked_source_ids=["S-1"]),
            2: _entry(2, "FAILED", telemetry={"error": "NOT_FOUND"}, goal_truncated=True),
        }
        stats = run_statistics(manifest, self.tasks)
        self.assertEqual(stats["statuses"], {"SUCCEEDED": 1, "FAILED": 1})
        self.assertEqual((stats["input_tokens"], stats["output_tokens"]), (10, None))
        self.assertEqual(stats["runs_with_unclosed_spans"], 1)
        self.assertEqual(stats["reports_with_blocked_sources"], 1)
        self.assertEqual(stats["goals_truncated"], 1)
        self.assertEqual(stats["median_duration_s"], 15.0)

    def test_unrun_tasks_are_counted_as_selected_not_run(self):
        stats = run_statistics({}, self.tasks)
        self.assertEqual((stats["tasks_selected"], stats["tasks_run"]), (2, 0))
        self.assertIsNone(stats["median_duration_s"])

    def test_write_creates_missing_directory_and_valid_files(self):
        scored = score_payload(1, {"scores": {"analysis": {"a": {"score": 1}}}})
        data = build_summary("m", self.tasks, {1: _entry(1, "SUCCEEDED")}, {("m", 1): scored})
        json_path, md_path = write_summary(self.tmp / "new" / "dir", data)
        loaded = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["scores"]["total"], {"valid": 1.0, "strict": 0.5})
        markdown = md_path.read_text(encoding="utf-8")
        self.assertIn("50.00%", markdown)
        self.assertIn("1 из 2", markdown)

    def test_markdown_marks_missing_values_instead_of_zero(self):
        data = build_summary("m", self.tasks, {}, {})
        markdown = render_markdown(data)
        blocked_row = next(x for x in markdown.splitlines() if x.startswith("| blocked_rate"))
        self.assertEqual(blocked_row, "| blocked_rate | н/д | н/д |")
        self.assertNotIn("None", markdown)
        self.assertIn("| total | н/д | 0.00% |", markdown)


if __name__ == "__main__":
    unittest.main()
