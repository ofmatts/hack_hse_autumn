from .ports import Claim, Node, PdfRead, Query, Report, Source


def decode_node(value: dict) -> Node:
    """Decode a node after schema validation at the transport or database boundary."""
    calls = []
    for item in value["calls"]:
        if item["tool"] == "pdf.read":
            calls.append(PdfRead(item["document_id"], tuple(item["pages"])))
        elif item["tool"] in ("arxiv.search", "web.search"):
            calls.append(Query(**item))
        else:
            raise ValueError("Unknown tool in stored graph")
    return Node(value["id"], value["role"], value["instruction"], tuple(value["depends_on"]), tuple(calls))


def decode_report(value: dict) -> Report:
    if set(value) != {"text", "claims", "gaps", "sources"} or not isinstance(value["text"], str):
        raise ValueError("Invalid stored report")
    if not all(isinstance(value[key], list) for key in ("claims", "gaps", "sources")):
        raise ValueError("Invalid stored report collections")
    if not all(isinstance(gap, str) for gap in value["gaps"]):
        raise ValueError("Invalid stored gaps")
    claims = []
    for claim in value["claims"]:
        if (set(claim) != {"text", "source_ids"} or not isinstance(claim["text"], str)
                or not isinstance(claim["source_ids"], list)
                or not all(isinstance(item, str) for item in claim["source_ids"])):
            raise ValueError("Invalid stored claim")
        claims.append(Claim(claim["text"], tuple(claim["source_ids"])))
    sources = []
    for item in value["sources"]:
        source = Source(**item)
        if not all(isinstance(v, str) for k, v in item.items() if k != "url" or v is not None):
            raise ValueError("Invalid stored source")
        sources.append(source)
    return Report(value["text"], tuple(claims), tuple(value["gaps"]), tuple(sources))
