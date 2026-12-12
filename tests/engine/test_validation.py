import json
import unittest
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from kontur.contracts import DomainError, Graph, PdfRead, Query
from kontur.engine import GraphValidator

from .helpers import graph, node


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.validator = GraphValidator()

    def test_documented_end_to_end_graph_is_accepted(self):
        flow = json.loads((Path(__file__).parents[2] / "docs/examples/flow.json").read_text())
        nodes = []
        for item in flow["saved"]["nodes"]:
            calls = tuple(Query(call["tool"], call["query"]) for call in item["calls"])
            nodes.append(node(item["id"]))
            nodes[-1] = replace(
                nodes[-1],
                role=item["role"],
                instruction=item["instruction"],
                depends_on=tuple(item["depends_on"]),
                calls=calls,
            )
        checked = self.validator.check(Graph("Research", tuple(nodes)), for_run=True)
        self.assertTrue(checked.parallel_research)
        self.assertEqual(checked.sink, "synthesis")

    def test_rejects_malformed_graphs_with_a_field_path(self):
        a, b, final = graph().nodes
        cases = [
            Graph("goal", ()),
            Graph(" ", (a,)),
            Graph("goal", [a, b, final]),
            Graph("goal", (a, a)),
            Graph("goal", (a, b)),
            Graph("goal", (replace(a, depends_on=("missing",)),)),
            Graph("goal", (replace(a, depends_on=("a",)),)),
            Graph("goal", (replace(a, depends_on=("b",)), replace(b, depends_on=("a",)))),
            Graph("goal", (a, replace(final, depends_on=("a", "a")))),
            Graph("goal", (replace(a, id="Bad-ID"),)),
            Graph("goal", (replace(a, role=" " * 3),)),
            Graph("goal", (replace(a, instruction="x" * 2001),)),
            Graph("goal", tuple(node(f"n{i}") for i in range(9))),
            Graph("goal", (replace(a, depends_on=["b"]), b)),
            Graph("goal", (replace(a, calls=(Query("web.search", " "),)),)),
            Graph("goal", (replace(a, calls=(Query("unknown", "query"),)),)),
            Graph("goal", (replace(a, calls=(Query("web.search", "query"),) * 3),)),
        ]
        for invalid in cases:
            with self.subTest(graph=invalid):
                with self.assertRaises(DomainError) as caught:
                    self.validator.check(invalid, for_run=False)
                self.assertEqual(caught.exception.code, "INVALID_GRAPH")
                self.assertTrue(caught.exception.path.startswith("/"))

    def test_cycle_message_identifies_its_nodes(self):
        cycle = Graph("goal", (node("a", ("b",)), node("b", ("a",))))
        with self.assertRaises(DomainError) as caught:
            self.validator.check(cycle, for_run=False)
        self.assertIn("a", str(caught.exception))
        self.assertIn("b", str(caught.exception))

    def test_draft_chain_is_editable_but_not_executable(self):
        chain = Graph(
            "goal",
            (
                node("a"),
                node("bridge", ("a",), search=False),
                node("b", ("bridge",)),
                node("final", ("b",), search=False),
            ),
        )
        checked = self.validator.check(chain, for_run=False)
        self.assertFalse(checked.parallel_research)
        with self.assertRaises(DomainError) as caught:
            self.validator.check(chain, for_run=True)
        self.assertEqual(caught.exception.code, "PARALLEL_REQUIRED")

    def test_final_node_can_have_any_name_and_role(self):
        draft = graph()
        final = replace(draft.nodes[-1], id="collector", role="arbitrary role")
        checked = self.validator.check(
            replace(draft, nodes=(*draft.nodes[:-1], final)), for_run=True
        )
        self.assertEqual(checked.sink, "collector")

    def test_final_tool_calls_block_execution_but_allow_editing(self):
        draft = graph()
        final = replace(draft.nodes[-1], calls=(Query("web.search", "extra"),))
        draft = replace(draft, nodes=(*draft.nodes[:-1], final))
        self.validator.check(draft, for_run=False)
        with self.assertRaises(DomainError) as caught:
            self.validator.check(draft, for_run=True)
        self.assertEqual(caught.exception.code, "SINK_SEARCH")
        self.assertEqual(caught.exception.path, "/nodes/2/calls")

    def test_independence_is_not_tied_to_search_tool_type(self):
        draft = graph()
        pdf = replace(draft.nodes[1], calls=(PdfRead(str(uuid4()), (1, 2)),))
        checked = self.validator.check(
            replace(draft, nodes=(draft.nodes[0], pdf, draft.nodes[2])), for_run=True
        )
        self.assertTrue(checked.parallel_research)

    def test_duplicate_searches_are_compared_after_trim_and_casefold(self):
        duplicate = replace(
            node("a"),
            calls=(
                Query("web.search", "  Straße "),
                Query("web.search", "STRASSE"),
            ),
        )
        with self.assertRaises(DomainError) as caught:
            self.validator.check(Graph("goal", (duplicate,)), for_run=False)
        self.assertEqual(caught.exception.path, "/nodes/0/calls/1")

    def test_pdf_validation_rejects_bad_identifiers_and_page_numbers(self):
        document_id = str(uuid4())
        for call in (
            PdfRead("not-a-uuid", (1,)),
            PdfRead(document_id, ()),
            PdfRead(document_id, (True,)),
            PdfRead(document_id, (1, 1)),
            PdfRead(document_id, (0,)),
            PdfRead(document_id, (10_001,)),
            PdfRead(document_id, (1, 2, 3, 4)),
        ):
            with self.subTest(call=call), self.assertRaises(DomainError):
                self.validator.check(
                    Graph("goal", (replace(node("a"), calls=(call,)),)), for_run=False
                )

    def test_prompt_limit_is_configurable_and_prompt_is_not_rewritten(self):
        prompt = "  " + "исследование " * 500 + "\nDo not use the reference article.\n"
        draft = graph(prompt)
        self.validator.check(draft, for_run=True)
        self.assertEqual(draft.goal, prompt)
        with self.assertRaises(DomainError):
            GraphValidator(max_goal_chars=10).check(draft, for_run=True)
