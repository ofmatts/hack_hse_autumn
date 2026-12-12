"""Pure graph validation, shared by preparation, editing and execution."""

import re
from graphlib import CycleError, TopologicalSorter
from uuid import UUID

from kontur.contracts import Check, DomainError, Graph, Node, PdfRead, Query

_NODE_ID = re.compile(r"[a-z][a-z0-9_]{0,31}")


def _invalid(message: str, path: str) -> None:
    raise DomainError("INVALID_GRAPH", message, path)


def _text(value: object, limit: int, path: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        _invalid(f"Expected nonempty text of at most {limit} characters", path)


class GraphValidator:
    def __init__(self, *, max_goal_chars: int = 128_000):
        if type(max_goal_chars) is not int or max_goal_chars < 1:
            raise ValueError("max_goal_chars must be a positive integer")
        self.max_goal_chars = max_goal_chars

    def check(self, graph: Graph, *, for_run: bool) -> Check:
        if not isinstance(graph, Graph):
            _invalid("Expected a Graph", "/")
        _text(graph.goal, self.max_goal_chars, "/goal")
        if type(graph.nodes) is not tuple or not 1 <= len(graph.nodes) <= 8:
            _invalid("Expected one to eight immutable nodes", "/nodes")

        nodes: dict[str, Node] = {}
        positions: dict[str, int] = {}
        for index, node in enumerate(graph.nodes):
            path = f"/nodes/{index}"
            if not isinstance(node, Node):
                _invalid("Expected a Node", path)
            if not isinstance(node.id, str) or not _NODE_ID.fullmatch(node.id):
                _invalid("Invalid node identifier", f"{path}/id")
            if node.id in nodes:
                _invalid("Duplicate node identifier", f"{path}/id")
            _text(node.role, 60, f"{path}/role")
            _text(node.instruction, 2000, f"{path}/instruction")
            if type(node.depends_on) is not tuple or len(node.depends_on) > 7:
                _invalid("Expected at most seven immutable dependencies", f"{path}/depends_on")
            if type(node.calls) is not tuple or len(node.calls) > 2:
                _invalid("Expected at most two immutable calls", f"{path}/calls")
            seen = set()
            for call_index, call in enumerate(node.calls):
                call_path = f"{path}/calls/{call_index}"
                key = self._call_key(call, call_path)
                if key in seen:
                    _invalid("Duplicate tool call", call_path)
                seen.add(key)
            nodes[node.id] = node
            positions[node.id] = index

        for node in graph.nodes:
            seen = set()
            for index, parent in enumerate(node.depends_on):
                path = f"/nodes/{positions[node.id]}/depends_on/{index}"
                if not isinstance(parent, str) or parent not in nodes:
                    _invalid("Unknown dependency", path)
                if parent == node.id:
                    _invalid("A node cannot depend on itself", path)
                if parent in seen:
                    _invalid("Duplicate dependency", path)
                seen.add(parent)

        dependencies = {node.id: node.depends_on for node in graph.nodes}
        try:
            order = tuple(TopologicalSorter(dependencies).static_order())
        except CycleError as error:
            cycle = " -> ".join(error.args[1])
            _invalid(f"Dependency cycle: {cycle}", "/nodes")

        sinks = set(nodes).difference(parent for node in graph.nodes for parent in node.depends_on)
        if len(sinks) != 1:
            _invalid("The graph must have exactly one terminal node", "/nodes")
        sink = next(iter(sinks))
        ancestors: dict[str, set[str]] = {}
        for node_id in order:
            parents = dependencies[node_id]
            ancestors[node_id] = set(parents).union(*(ancestors[parent] for parent in parents))
        researchers = [node_id for node_id in order if nodes[node_id].calls]
        parallel = any(
            earlier not in ancestors[later]
            for index, later in enumerate(researchers)
            for earlier in researchers[:index]
        )
        if for_run and nodes[sink].calls:
            raise DomainError(
                "SINK_SEARCH",
                "The final node must not call tools",
                f"/nodes/{positions[sink]}/calls",
            )
        if for_run and not parallel:
            raise DomainError(
                "PARALLEL_REQUIRED",
                "At least two independent research nodes are required",
                "/nodes",
            )
        return Check(order=order, sink=sink, parallel_research=parallel)

    @staticmethod
    def _call_key(call: object, path: str) -> tuple:
        if isinstance(call, Query):
            if call.tool not in ("web.search", "arxiv.search"):
                _invalid("Unknown search tool", f"{path}/tool")
            _text(call.query, 400, f"{path}/query")
            return call.tool, call.query.strip().casefold()
        if isinstance(call, PdfRead):
            if call.tool != "pdf.read":
                _invalid("Invalid PDF tool", f"{path}/tool")
            try:
                if str(UUID(call.document_id)) != call.document_id:
                    raise ValueError
            except TypeError, ValueError, AttributeError:
                _invalid("Expected a canonical document UUID", f"{path}/document_id")
            if type(call.pages) is not tuple or not 1 <= len(call.pages) <= 3:
                _invalid("Expected one to three immutable pages", f"{path}/pages")
            if any(type(page) is not int or not 1 <= page <= 10_000 for page in call.pages):
                _invalid("Pages must be integers from 1 to 10000", f"{path}/pages")
            if len(set(call.pages)) != len(call.pages):
                _invalid("Duplicate page", f"{path}/pages")
            return call.tool, call.document_id, call.pages
        _invalid("Unknown tool call", path)
