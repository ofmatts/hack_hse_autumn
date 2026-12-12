"""Набор DRB2: проверка хеша, выбор задач и формирование цели."""

import os
import tempfile
import unittest
from pathlib import Path

from benchmarks.drb2 import dataset
from tests.benchmarks.helpers import task_row, write_tasks


class DatasetTests(unittest.TestCase):
    def test_load_sorted_and_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_tasks(tmp, [task_row(3), task_row(1)])
            tasks = dataset.load_tasks(path, verify=False)
        self.assertEqual([t.idx for t in tasks], [1, 3])
        self.assertEqual(tasks[0].blocked_urls, ("https://bad.example/x/",))
        self.assertEqual(tasks[0].rubric_count("info_recall"), 2)

    def test_hash_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_tasks(tmp, [task_row(1)])
            with self.assertRaises(dataset.DatasetError):
                dataset.load_tasks(path)

    def test_missing_file_is_rejected(self):
        with self.assertRaises(dataset.DatasetError):
            dataset.verify_tasks_file(Path("/nonexistent/tasks.jsonl"))

    def test_goal_preserves_full_prompt_and_whitespace(self):
        prompt = "  " + "я" * 5000 + "\nDo not use the forbidden article.\n"
        rows = [task_row(1), task_row(2, prompt=prompt)]
        with tempfile.TemporaryDirectory() as tmp:
            short, long = dataset.load_tasks(write_tasks(tmp, rows), verify=False)
        self.assertEqual(dataset.build_goal(short), ("промпт", False))
        self.assertEqual(dataset.build_goal(long), (prompt, False))

    def test_oversized_goal_is_rejected_without_truncating(self):
        with tempfile.TemporaryDirectory() as tmp:
            task = dataset.load_tasks(
                write_tasks(tmp, [task_row(1, prompt="x" * (dataset.GOAL_MAX_CHARS + 1))]),
                verify=False,
            )[0]
        with self.assertRaises(dataset.DatasetError):
            dataset.build_goal(task)

    def test_selection_filters_and_excludes_leaderboard_tasks(self):
        rows = [task_row(1), task_row(2, language="zh"), task_row(112), task_row(114)]
        with tempfile.TemporaryDirectory() as tmp:
            tasks = dataset.load_tasks(write_tasks(tmp, rows), verify=False)
        self.assertEqual([t.idx for t in dataset.select_tasks(tasks)], [1, 2])
        self.assertEqual([t.idx for t in dataset.select_tasks(tasks, language="zh")], [2])
        self.assertEqual([t.idx for t in dataset.select_tasks(tasks, limit=1)], [1])
        everything = dataset.select_tasks(tasks, include_excluded=True)
        self.assertEqual([t.idx for t in everything], [1, 2, 112, 114])

    def test_parse_selection(self):
        self.assertEqual(dataset.parse_selection("1, 5,10-12"), {1, 5, 10, 11, 12})
        for bad in ("x", "5-3"):
            with self.assertRaises(dataset.DatasetError):
                dataset.parse_selection(bad)

    @unittest.skipUnless(os.environ.get("KONTUR_DRB2_TASKS"), "нужен KONTUR_DRB2_TASKS")
    def test_real_dataset_matches_pinned_hash(self):
        tasks = dataset.load_tasks(Path(os.environ["KONTUR_DRB2_TASKS"]))
        self.assertEqual(len(tasks), 132)
        self.assertEqual({t.language for t in tasks}, {"en", "zh"})
        for task in tasks:
            self.assertEqual(dataset.build_goal(task), (task.prompt, False))


if __name__ == "__main__":
    unittest.main()
