"""Подсчёт оценок DRB2: формула судьи, строгая метрика и разбор выдачи судьи."""

import json
import tempfile
import unittest
from pathlib import Path

from benchmarks.drb2 import dataset
from benchmarks.drb2.scoring import aggregate, load_judge_results, score_payload
from tests.benchmarks.helpers import judged_row, task_row, write_tasks


class ScoringTests(unittest.TestCase):
    def test_fractions_match_official_formula(self):
        payload = {
            "scores": {
                "info_recall": {"a": {"score": 1}, "b": {"score": -1}},
                "analysis": {"c": {"score": 0}},
                "presentation": {},
            }
        }
        scored = score_payload(5, payload)
        expected = {"info_recall": 0.5, "analysis": 0.0, "presentation": None}
        self.assertEqual(scored.fractions, expected)
        self.assertAlmostEqual(scored.total, 1 / 3)
        self.assertAlmostEqual(scored.blocked_rate, 1 / 3)

    def test_malformed_payloads_are_rejected(self):
        for bad in (None, "text", {}, {"scores": []}, {"error": "batch 1 failed"}):
            self.assertIsNone(score_payload(1, bad))

    def test_empty_scores_have_no_total(self):
        scored = score_payload(1, {"scores": {"info_recall": {}, "analysis": {}}})
        self.assertIsNone(scored.total)

    def test_boolean_scores_are_not_numbers(self):
        scored = score_payload(1, {"scores": {"analysis": {"a": {"score": True}}}})
        self.assertIsNone(scored.fractions["analysis"])
        self.assertIsNone(scored.total)

    def test_strict_counts_failed_tasks_as_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks = dataset.load_tasks(write_tasks(tmp, [task_row(1), task_row(2)]), verify=False)
            judge_file = Path(tmp) / "judge.jsonl"
            good = judged_row(1, {"info_recall": {"a": {"score": 1}, "b": {"score": 1}}})
            lines = [json.dumps(good), json.dumps({"junk": 1}), "not json"]
            judge_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
            judged = load_judge_results(judge_file)
        summary = aggregate("m", tasks, judged)
        self.assertEqual(summary["tasks_judged"], 1)
        self.assertEqual(summary["missing_idx"], [2])
        self.assertEqual(summary["total"], {"valid": 1.0, "strict": 0.5})
        self.assertEqual(summary["blocked_rate"], {"valid": 0.0, "strict": None})
        self.assertEqual(summary["coverage"], 0.5)

    def test_last_judge_line_wins_and_models_are_separate(self):
        rows = [
            judged_row(1, {"analysis": {"a": {"score": 0}}}),
            judged_row(1, {"analysis": {"a": {"score": 1}}}),
            judged_row(1, {"analysis": {"a": {"score": 0}}}, model="other"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "judge.jsonl"
            path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
            judged = load_judge_results(path)
        self.assertEqual(judged[("m", 1)].total, 1.0)
        self.assertEqual(judged[("other", 1)].total, 0.0)

    def test_no_tasks_gives_no_scores(self):
        summary = aggregate("m", [], {})
        self.assertIsNone(summary["coverage"])
        self.assertIsNone(summary["total"]["strict"])


if __name__ == "__main__":
    unittest.main()
