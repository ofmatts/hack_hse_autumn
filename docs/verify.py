"""Check documentation fixtures offline. Requires jsonschema>=4.18 and Python 3.14."""
import ast
import hashlib
import json
import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from uuid import UUID, uuid5

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parent


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def load(name):
    return json.loads(read(name))


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def validate_docs():
    count = 0
    for doc in ROOT.rglob("*.md"):
        text = doc.read_text(encoding="utf-8")
        check(text.count(chr(96) * 3) % 2 == 0, doc)
        for link in re.findall(r"\]\(([^)]+)\)", text):
            if link.startswith("https://"):
                continue
            check((doc.parent / link.split("#", 1)[0]).is_file(), (doc.name, link))
            count += 1
    tree = ast.parse(read("contracts/ports.py"))
    classes = {c.name for c in tree.body if isinstance(c, ast.ClassDef)}
    check({"Store", "Engine", "Worker", "Planner", "Model",
           "ToolGateway", "Tool", "Tracer", "Revision", "Run", "Step"} <= classes, classes)
    runtime_ports = ROOT.parent / "kontur/contracts/ports.py"
    if runtime_ports.is_file():
        runtime = ast.parse(runtime_ports.read_text(encoding="utf-8"))
        check(ast.dump(tree) == ast.dump(runtime), "documented and runtime ports differ")
    check(len(list(ROOT.glob("modules/*/CONTEXT.md"))) == 7, "module contexts")
    print("Local links:", count, "| module contexts: 7")


def validate_api():
    api = load("contracts/openapi.json")
    schemas = api["components"]["schemas"]
    for schema in schemas.values():
        Draft202012Validator.check_schema(schema)
    def validate(name, value):
        schema = {"components": api["components"], "$ref": "#/components/schemas/" + name}
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    for name in re.findall(r'"\$ref": "#/components/schemas/([^"]+)"', json.dumps(api)):
        check(name in schemas, name)
    ops = [op["operationId"] for path in api["paths"].values() for op in path.values()]
    check(len(set(ops)) == len(ops) == 16, ops)
    flow = load("examples/flow.json")
    types = {"config": "Config", "create": "Goal", "draft": "PlanView", "edit": "Edit",
             "saved": "PlanView", "approve": "Revision", "approved": "PlanView",
             "queued": "RunView", "completed": "RunView", "conflict": "Error"}
    check(set(flow) == set(types), "flow keys")
    for key, name in types.items():
        validate(name, flow[key])
    run, plan = flow["completed"], flow["approved"]
    check(flow["draft"]["version"] == flow["edit"]["version"] == 1, "edit version")
    check(flow["saved"]["version"] == flow["approve"]["version"] == run["version"] == 2, "approval")
    check(flow["edit"]["nodes"] == flow["saved"]["nodes"] == plan["nodes"], "snapshot")
    check(plan["id"] == run["plan_id"] and plan["run_id"] == run["id"] == flow["queued"]["id"], "IDs")
    deps = {n["id"]: n["depends_on"] for n in plan["nodes"]}
    order = tuple(TopologicalSorter(deps).static_order())
    steps = run["steps"]
    check(set(steps) == set(order) and run["result"] == steps[order[-1]]["output"], "sink")
    for key, step in steps.items():
        for parent in deps[key]:
            check(steps[parent]["finished_ms"] <= step["started_ms"], (key, parent))
        for s in step["sources"]:
            check("S-" + hashlib.sha256(s["locator"].encode()).hexdigest()[:16] == s["id"], "source ID")
            check("[" + s["id"] + "]" in step["output"], "citations")
    peak = max(sum(t["started_ms"] <= s["started_ms"] < t["finished_ms"] for t in steps.values())
               for s in steps.values())
    check(peak == run["peak_parallel"] == 2, "parallel execution")
    page = load("examples/trace.json")
    validate("EventPage", page)
    events = page["events"]
    spans = {}
    seq = 0
    for ev in events:
        check(ev["seq"] > seq, "seq")
        seq = ev["seq"]
        check(ev["trace_id"] == run["trace_id"] and ev["run_id"] == run["id"]
              and ev["plan_id"] == plan["id"], "trace mismatch")
        if ev["node_id"]:
            check(ev["node_id"] in steps, "node ID")
        parent, span = ev["parent_span_id"], ev["span_id"]
        if parent:
            check(parent in spans, "missing parent")
            if ev["name"].startswith(("model.", "tool.")):
                check(spans[parent][0]["node_id"] == ev["node_id"] and
                      spans[parent][0]["name"].startswith("agent."), "crossed context")
        else:
            check(span == str(uuid5(UUID(run["trace_id"]), "run")), "root span")
        spans.setdefault(span, []).append(ev)
    check(seq == page["next_after"], "cursor")
    for rows in spans.values():
        check(len({(r["node_id"], r["parent_span_id"]) for r in rows}) == 1, "span context")
        check(sum(r["name"].endswith(".started") for r in rows) == 1, "start")
        check(sum(r["name"].endswith(".finished") for r in rows) == 1, "finish")
    tools = load("contracts/tools.mcp.schema.json")
    Draft202012Validator.check_schema(tools)
    sample = load("examples/tools.json")
    definitions = tools["$defs"]
    for key in ("ToolCall", "Source"):
        check(definitions[key] == schemas[key], key)
    model = load("contracts/model.schema.json")
    check(model["$defs"]["ToolCall"] == schemas["ToolCall"], "shared calls")
    def mcp(name, value):
        schema = {"$defs": definitions, "$ref": "#/$defs/" + name}
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    pending, cancel = sample["cancel"]
    mcp("Call", pending)
    mcp("Cancel", cancel)
    check(pending["id"] == cancel["params"]["requestId"], "cancel ID")
    names = ("Init", "InitResult", "Initialized", "List", "ListResult", "Call", "CallResult")
    check(len(sample["session"]) == len(names), "MCP lifecycle length")
    exchange = dict(zip(names, sample["session"], strict=True))
    for name, value in exchange.items():
        mcp(name, value)
    for name in ("Init", "List", "Call"):
        check(exchange[name]["id"] == exchange[name + "Result"]["id"], "JSON-RPC response ID")
    p = exchange["Call"]["params"]
    check(dict(tool=p["name"], **p["arguments"]) == plan["nodes"][0]["calls"][0], "approved call")
    meta = p["_meta"]["kontur.local/trace"]
    start = next(e for e in events if e["name"] == "tool.started")
    check(all(meta[k] == (start[k] if k in start else start["fields"][k]) for k in meta),
          "MCP trace context")
    for wires, expected_error in (([exchange["Call"], exchange["CallResult"]], False),
                                  (sample["failure"], True)):
        request, response = wires
        mcp("Call", request)
        mcp("CallResult", response)
        check(request["id"] == response["id"], "tool response ID")
        result = response["result"]
        check(result["isError"] == expected_error, "tool status")
        body = result["structuredContent"]
        check(json.loads(result["content"][0]["text"]) == body, "tool content")
        check(("code" in body) == expected_error, "tool error shape")
    for tool in exchange["ListResult"]["result"]["tools"]:
        Draft202012Validator.check_schema(tool["inputSchema"])
        Draft202012Validator.check_schema(tool["outputSchema"])
        if tool["name"] == p["name"]:
            Draft202012Validator(tool["inputSchema"]).validate(p["arguments"])
            Draft202012Validator(tool["outputSchema"]).validate(
                exchange["CallResult"]["result"]["structuredContent"])
    for prefix in ("pdf", "arxiv"):
        validate("ToolCall", sample[prefix+"_call"])
        source = sample[prefix+"_source"]
        validate("Source", source)
        check("S-" + hashlib.sha256(source["locator"].encode()).hexdigest()[:16] == source["id"], "locator")
    failure = load("examples/failure.json")
    validate("RunView", failure["run"])
    validate("EventPage", failure["page"])
    rows = failure["page"]["events"]
    problem = next(e for e in rows if e["level"] == "ERROR")
    check(problem["name"] == "tool.failed" and problem["fields"]["error_code"] == "TOOL_TIMEOUT", "failure cause")
    check(any(e["name"] == "agent.started" and e["span_id"] == problem["parent_span_id"]
              and e["node_id"] == problem["node_id"] for e in rows), "failed agent")
    check(all(e["trace_id"] == failure["run"]["trace_id"] and
              e["run_id"] == failure["run"]["id"] for e in rows), "failure trace")
    check(failure["run"]["steps"]["synthesis"]["status"] == "SKIPPED", "blocked synthesis")
    print("Failed run events:", len(rows), "| first error:", problem["fields"]["error_code"])
    failure_meta = sample["failure"][0]["params"]["_meta"]["kontur.local/trace"]
    check(failure_meta["call_id"] == problem["fields"]["call_id"], "failed MCP call")
    print("MCP messages:", len(exchange) + len(sample["failure"]) + len(sample["cancel"]))
    print("HTTP operations:", len(ops), "| events:", len(events), "| spans:", len(spans), "| peak:", peak)


def validate_fixtures():
    model = load("contracts/model.schema.json")
    Draft202012Validator.check_schema(model)
    research = load("contracts/research-model.schema.json")
    Draft202012Validator.check_schema(research)
    check(research["$defs"]["ToolCall"] == model["$defs"]["ToolCall"], "v2 shared calls")
    cases = [json.loads(row) for row in read("examples/model-cases.jsonl").splitlines()]
    check([case["id"] for case in cases] == [f"E{i:02}" for i in range(1, 13)], "case IDs")
    for case in cases:
        stage, out, data = case["stage"], case["output"], case["input"]
        name = {"planner": "Proposal", "brief": "Brief"}.get(stage, "Analysis")
        schema = {"$defs": model["$defs"], "$ref": "#/$defs/" + name}
        expected = case["expected"]
        if out is None:
            check(expected == "NO_EVIDENCE" and data["sources"] == [], case["id"])
            continue
        if not Draft202012Validator(schema).is_valid(out):
            check(expected == "INVALID_OUTPUT", case["id"])
            continue
        observed = "ACCEPT"
        if stage == "planner":
            deps = {n["id"]: n["depends_on"] for n in out["nodes"]}
            researchers = {n["id"] for n in out["nodes"] if n["calls"]}
            try:
                ancestors = {}
                for key in TopologicalSorter(deps).static_order():
                    ancestors[key] = set(deps[key]).union(*(ancestors[k] for k in deps[key]))
                if not any(a != b and a not in ancestors[b] and b not in ancestors[a]
                           for a in researchers for b in researchers):
                    observed = "PARALLEL_REQUIRED"
            except CycleError:
                observed = "INVALID_GRAPH"
        elif name == "Analysis":
            groups = [data.get("sources", [])] + [r["sources"] for r in data.get("parents", {}).values()]
            refs = [{s["id"] for s in group} for group in groups if group]
            cited = {sid for claim in out["claims"] for sid in claim["source_ids"]}
            if cited - set().union(*refs):
                observed = "UNKNOWN_SOURCE"
            elif any(not (group & cited) for group in refs):
                observed = "MISSING_COVERAGE"
        # E06 is deliberately well-formed. A human must identify the unsupported number.
        check(observed == ("ACCEPT" if expected == "REVIEW_FAIL" else expected), case["id"])
    print("Model fixtures:", len(cases), "| structural checks only, no providers called")


if __name__ == "__main__":
    validate_docs()
    validate_api()
    validate_fixtures()
