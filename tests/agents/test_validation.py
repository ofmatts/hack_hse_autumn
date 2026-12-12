import json
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from kontur.agents.jsonio import load_object
from kontur.agents.sources import merge_sources, normalize_source, source_id
from kontur.agents.validation import OutputValidator
from kontur.contracts import DomainError, Source
from kontur.contracts.research import ResearchRequest

from .helpers import claim_output, source


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.validator = OutputValidator()
        self.source = source()

    def test_strict_json_rejects_prose_duplicates_nonfinite_and_nonobjects(self):
        for raw in (
            '{"x":1,"x":2}',
            '{"x":NaN}',
            '{"x":Infinity}',
            "[]",
            "```json\n{}\n```",
            "{} trailing",
            '"text"',
            "{",
        ):
            with self.subTest(raw=raw), self.assertRaises(DomainError) as caught:
                load_object(raw)
            self.assertEqual(caught.exception.code, "INVALID_OUTPUT")

    def test_reference_cases_keep_format_and_truth_checks_separate(self):
        path = Path(__file__).parents[2] / "docs/examples/model-cases.jsonl"
        for line in path.read_text(encoding="utf-8").splitlines():
            case = json.loads(line)
            if case["stage"] not in ("researcher", "synthesis") or case["output"] is None:
                continue
            data = case["input"]
            groups = [tuple(Source(**item) for item in data.get("sources", []))]
            groups += [
                tuple(Source(**item) for item in parent["sources"])
                for parent in data.get("parents", {}).values()
            ]
            sources = merge_sources(groups)
            expected = case["expected"]
            with self.subTest(case=case["id"]):
                try:
                    result = self.validator.analysis(
                        json.dumps(case["output"]), sources=sources, groups=groups, max_chars=50_000
                    )
                except DomainError as error:
                    self.assertEqual(error.code, expected)
                else:
                    self.assertIn(expected, ("ACCEPT", "REVIEW_FAIL"))
                    self.assertTrue(result.claims)

    def test_unavailable_source_and_missing_parent_are_distinct_errors(self):
        first, second = self.source, source("two")
        raw = claim_output([first])
        with self.assertRaises(DomainError) as caught:
            self.validator.analysis(raw, sources=(first,), groups=[(second,)], max_chars=1000)
        self.assertEqual(caught.exception.code, "MISSING_COVERAGE")
        with self.assertRaises(DomainError) as caught:
            self.validator.analysis(raw, sources=(second,), groups=[(second,)], max_chars=1000)
        self.assertEqual(caught.exception.code, "UNKNOWN_SOURCE")

    def test_explicit_abstention_is_not_fabricated_evidence(self):
        report = self.validator.analysis(json.dumps({"claims": [],
            "gaps": ["No supplied source is permitted for this question."]}),
            sources=(self.source,), groups=[(self.source,)], max_chars=5000)
        self.assertEqual(report.claims, ())
        self.assertEqual(report.sources, ())
        self.assertIn("Research limitations", report.text)
        with self.assertRaises(DomainError):
            self.validator.analysis('{"claims":[],"gaps":[]}',
                sources=(self.source,),groups=[(self.source,)],max_chars=5000)

    def test_narrative_has_sections_tables_and_structured_claims(self):
        data = {
            "title": "Comparison",
            "sections": [
                {
                    "heading": "Findings",
                    "paragraphs": [
                        {"text": "Confirmed observations.", "source_ids": [self.source.id]}
                    ],
                    "tables": [
                        {
                            "columns": ["Program", "Count"],
                            "rows": [
                                {
                                    "cells": ["Name | literal", "1200"],
                                    "source_ids": [self.source.id],
                                }
                            ],
                        }
                    ],
                }
            ],
            "gaps": ["More evidence is needed."],
        }
        report = self.validator.synthesis(
            json.dumps(data), sources=(self.source,), groups=[(self.source,)], max_chars=50_000
        )
        self.assertTrue(report.text.startswith("# Comparison"))
        self.assertIn("## Findings", report.text)
        self.assertIn("1200", report.text)
        self.assertIn("Name \\| literal", report.text)
        self.assertEqual(len(report.claims), 2)
        self.assertEqual(report.sources, (self.source,))

    def test_narrative_accepts_omitted_unused_arrays_but_keeps_evidence_checks(self):
        sections = [
            {
                "heading": "Prose",
                "paragraphs": [{"text": "A fact", "source_ids": [self.source.id]}],
            },
            {
                "heading": "Table",
                "tables": [
                    {
                        "columns": ["Fact"],
                        "rows": [{"cells": ["A fact"], "source_ids": [self.source.id]}],
                    }
                ],
            },
        ]
        for section in sections:
            with self.subTest(section=section):
                report = self.validator.synthesis(
                    json.dumps({"title": "Report", "sections": [section], "gaps": []}),
                    sources=(self.source,),
                    groups=[(self.source,)],
                    max_chars=5000,
                )
                self.assertEqual(report.sources, (self.source,))
                self.assertEqual(len(report.claims), 1)
                with self.assertRaises(DomainError) as caught:
                    self.validator.synthesis(
                        json.dumps({"title": "Report", "sections": [section], "gaps": []}),
                        sources=(),
                        groups=[],
                        max_chars=5000,
                    )
                self.assertEqual(caught.exception.code, "UNKNOWN_SOURCE")

    def test_narrative_rejects_unverified_urls_bad_tables_and_empty_sections(self):
        cases = [
            {"title": "t", "sections": [], "gaps": []},
            {
                "title": "t",
                "sections": [{"heading": "h", "paragraphs": [], "tables": []}],
                "gaps": [],
            },
            {
                "title": "t",
                "sections": [
                    {
                        "heading": "h",
                        "paragraphs": [
                            {
                                "text": "https://invented.example/fact",
                                "source_ids": [self.source.id],
                            }
                        ],
                        "tables": [],
                    }
                ],
                "gaps": [],
            },
            {
                "title": "t",
                "sections": [
                    {
                        "heading": "h",
                        "paragraphs": [],
                        "tables": [
                            {
                                "columns": ["a", "b"],
                                "rows": [{"cells": ["one"], "source_ids": [self.source.id]}],
                            }
                        ],
                    }
                ],
                "gaps": [],
            },
        ]
        for data in cases:
            with self.subTest(data=data), self.assertRaises(DomainError):
                self.validator.synthesis(
                    json.dumps(data),
                    sources=(self.source,),
                    groups=[(self.source,)],
                    max_chars=50_000,
                )

    def test_long_claims_are_bounded_by_config_not_legacy_700_char_limit(self):
        raw = json.dumps(
            {"claims": [{"text": "x" * 7000, "source_ids": [self.source.id]}], "gaps": []}
        )
        report = self.validator.analysis(
            raw, sources=(self.source,), groups=[(self.source,)], max_chars=10_000
        )
        self.assertGreater(len(report.text), 6000)
        with self.assertRaises(DomainError) as caught:
            self.validator.analysis(
                raw, sources=(self.source,), groups=[(self.source,)], max_chars=500
            )
        self.assertIn(caught.exception.code, ("OUTPUT_LIMIT", "INVALID_OUTPUT"))

    def test_source_identity_collision_and_fragment_deduplication(self):
        fragmented = replace(self.source, url=self.source.url + "#section", excerpt="Later excerpt")
        merged = merge_sources([(self.source,), (fragmented,)])
        self.assertEqual(merged, (self.source,))
        with self.assertRaises(DomainError) as caught:
            merge_sources([(self.source,), (replace(source("two"), id=self.source.id),)])
        self.assertEqual(caught.exception.code, "SOURCE_COLLISION")
        for bad in (
            replace(self.source, url="javascript:alert(1)"),
            replace(self.source, id="S-0000000000000000"),
            replace(self.source, url="https://user:password@example.org/one"),
        ):
            with self.subTest(source=bad), self.assertRaises(DomainError):
                normalize_source(bad)

    def test_planner_exclusions_must_be_grounded_in_the_original_prompt(self):
        request = ResearchRequest("Do not use https://example.org/banned", None, None, 10_000)
        nodes = [
            {"id": name, "role": "r", "instruction": "i", "depends_on": [], "calls": []}
            for name in ("a", "b", "final")
        ]
        data = {"nodes": nodes, "target_report_chars": 8000, "excluded_sources": ["made up title"]}
        with self.assertRaises(DomainError):
            self.validator.proposal(json.dumps(data), request, ("web.search",))
        data["excluded_sources"] = ["https://example.org/banned"]
        proposal = self.validator.proposal(json.dumps(data), request, ("web.search",))
        self.assertEqual(proposal.excluded_sources, ("https://example.org/banned",))

    def test_versioned_arxiv_and_pdf_sources_keep_stable_identity(self):
        arxiv = "arxiv:2612.01234v2"
        pdf = f"pdf:{uuid4()}:p2"
        valid = (
            Source(
                source_id(arxiv),
                "arxiv.search",
                arxiv,
                "https://arxiv.org/abs/2612.01234v2",
                "Synthetic paper",
                "Abstract.",
            ),
            Source(source_id(pdf), "pdf.read", pdf, None, "Synthetic PDF page", "Page text."),
        )
        for item in valid:
            with self.subTest(source=item):
                self.assertEqual(normalize_source(item), item)
        for bad in (
            replace(valid[0], url="https://arxiv.org/abs/2612.01234v1"),
            replace(valid[1], url="https://example.org/unapproved"),
            replace(self.source, id=[]),
            replace(self.source, url="https://example.org/bad>url"),
        ):
            with self.subTest(source=bad), self.assertRaises(DomainError):
                merge_sources([(bad,)])
