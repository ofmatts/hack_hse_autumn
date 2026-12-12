"""Сводка журнала событий, сборка отчёта для судьи и окружение судьи."""

import unittest
from pathlib import Path

from benchmarks.drb2.dataset import Task
from benchmarks.drb2.events import seq_problems, summarize_events, unclosed_spans
from benchmarks.drb2.judge import JUDGE_ENV_KEYS, judge_command, judge_environment
from benchmarks.drb2.report import blocked_hits, render_report, report_path, validate_label
from tests.benchmarks.fake_kontur import SOURCE_ID, make_event, run_view

A, B, C = (f"aaaaaaaa-0000-4000-8000-00000000000{i}" for i in "123")


def _task(urls: list[str]) -> Task:
    return Task(1, "en", "t", "p", "t", {}, {"urls": urls}, "CC BY 4.0")


class EventSummaryTests(unittest.TestCase):
    def test_tokens_are_summed_only_from_reported_values(self):
        events = [
            make_event(1, "model.started", A),
            make_event(2, "model.finished", A, input_tokens=10, output_tokens=5),
            make_event(3, "model.started", B),
            make_event(4, "model.finished", B, input_tokens=7),
        ]
        summary = summarize_events(events)
        self.assertEqual((summary["input_tokens"], summary["output_tokens"]), (17, 5))
        self.assertEqual(summary["model_calls"], 2)

    def test_unknown_tokens_stay_none_not_zero(self):
        summary = summarize_events([make_event(1, "model.finished", A)])
        self.assertIsNone(summary["input_tokens"])
        self.assertIsNone(summarize_events([])["output_tokens"])

    def test_unclosed_span_is_found_by_span_id_and_prefix(self):
        events = [
            make_event(1, "tool.started", A),
            make_event(2, "tool.failed", A, error_code="TOOL_TIMEOUT"),
            make_event(3, "model.started", B),
            make_event(4, "tool.started", C),
            make_event(5, "model.finished", C),
        ]
        names = {(s["name"], s["span_id"]) for s in unclosed_spans(events)}
        self.assertEqual(names, {("model.started", B), ("tool.started", C)})

    def test_failure_counts_and_error_codes(self):
        events = [
            make_event(1, "tool.started", A),
            make_event(2, "tool.failed", A, error_code="TOOL_TIMEOUT"),
            make_event(3, "agent.skipped", B),
        ]
        summary = summarize_events(events)
        self.assertEqual(summary["tool_failures"], 1)
        self.assertEqual(summary["agents_skipped"], 1)
        self.assertEqual(summary["error_codes"], ["TOOL_TIMEOUT"])
        self.assertEqual(summary["error_levels"], {"ERROR": 1})

    def test_seq_problems(self):
        ok = [make_event(1, "a.started", A), make_event(2, "a.finished", A)]
        self.assertEqual(seq_problems(ok), [])
        self.assertEqual(seq_problems([ok[0], ok[0]]), ["duplicate_seq"])
        self.assertEqual(seq_problems([ok[1], ok[0]]), ["seq_not_ascending"])


class ReportTests(unittest.TestCase):
    def test_report_contains_result_and_sources(self):
        text = render_report(run_view("SUCCEEDED", f"Итог [{SOURCE_ID}]"))
        self.assertIn(f"Итог [{SOURCE_ID}]", text)
        self.assertIn("## Sources", text)
        self.assertIn("https://example.org/a", text)

    def test_failed_or_empty_runs_have_no_report(self):
        self.assertIsNone(render_report(run_view("FAILED", None)))
        self.assertIsNone(render_report(run_view("RUNNING", None)))
        self.assertIsNone(render_report(run_view("SUCCEEDED", "   ")))

    def test_blocked_source_is_detected_ignoring_case_and_trailing_slash(self):
        run = run_view("SUCCEEDED", "Итог", url="https://BAD.example/x")
        self.assertEqual(blocked_hits(run, _task(["https://bad.example/x/"])), [SOURCE_ID])
        self.assertEqual(blocked_hits(run, _task(["https://good.example"])), [])

    def test_label_is_a_safe_directory_name(self):
        self.assertEqual(validate_label("kontur-v1.2"), "kontur-v1.2")
        for bad in ("../x", "a/b", "", ".hidden", "a b"):
            with self.assertRaises(ValueError):
                validate_label(bad)
        self.assertEqual(report_path(Path("o"), "m", 7), Path("o/report/m/idx-7.md"))


class JudgeTests(unittest.TestCase):
    def test_environment_is_filtered(self):
        source = {"OPENAI_API_KEY": "k", "DATABASE_URL": "postgres://secret", "PATH": "/bin"}
        env = judge_environment(source)
        self.assertEqual(env, {"OPENAI_API_KEY": "k", "PATH": "/bin"})
        self.assertIn("OPENAI_MODEL", JUDGE_ENV_KEYS)

    def test_paths_are_absolute_because_judge_runs_in_its_own_directory(self):
        command = judge_command(Path("official"), Path("rel/out"))
        paths = [command[command.index(flag) + 1] for flag in ("--pdf_dir", "--out_jsonl")]
        self.assertTrue(all(Path(p).is_absolute() for p in paths))

    def test_key_is_never_placed_in_command_line(self):
        command = judge_command(Path("/o"), Path("/out"), chunk_size=25)
        self.assertNotIn("--token", command)
        self.assertEqual(command[command.index("--chunk_size") + 1], "25")
        self.assertIn("/out/report", command)


if __name__ == "__main__":
    unittest.main()
