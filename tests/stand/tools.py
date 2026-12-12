"""Minimal stdio peer. Run in a separate process with only the documented fixtures."""

import json
import sys
from pathlib import Path


def main():
    examples = Path(__file__).resolve().parents[2] / "docs/examples"
    flow = json.loads((examples / "flow.json").read_text(encoding="utf-8"))
    fixtures = json.loads((examples / "tools.json").read_text(encoding="utf-8"))
    session = fixtures["session"]
    sources = {
        node["calls"][0]["query"]: flow["completed"]["steps"][node["id"]]["sources"]
        for node in flow["draft"]["nodes"]
        if node["calls"]
    }
    for line in sys.stdin.buffer:
        message = json.loads(line)
        method = message["method"]
        if method == "initialize":
            result = session[1]["result"]
        elif method == "tools/list":
            result = {
                "tools": [t for t in session[4]["result"]["tools"] if t["name"] == "web.search"]
            }
        elif method == "tools/call":
            query = message["params"]["arguments"]["query"]
            if query == "TOOL_TIMEOUT":
                result = fixtures["failure"][1]["result"]
            else:
                data = {"sources": sources[query]} if query in sources else {"code": "NO_EVIDENCE"}
                result = {
                    "structuredContent": data,
                    "isError": "code" in data,
                    "content": [{"type": "text", "text": json.dumps(data)}],
                }
        else:
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
