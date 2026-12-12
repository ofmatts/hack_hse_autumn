"""Model output validation and code-owned Markdown rendering."""

import re

from kontur.contracts import Claim, DomainError, Node, Query, Report, Source
from kontur.contracts.research import ResearchProposal, ResearchRequest

from .jsonio import array, fields, invalid, load_object, text

_LINK = re.compile(r"https?://|www\.|\[\^?S-[^\]]*\]", re.IGNORECASE)


def _prose(value: object, limit: int) -> str:
    if isinstance(value, str) and len(value) > limit:
        raise DomainError("OUTPUT_LIMIT", "Generated text exceeds the configured limit")
    result = text(value, limit=limit)
    if _LINK.search(result):
        invalid()
    return result


def _inline(value: str) -> str:
    value = " ".join(value.split())
    for character in ("\\", "[", "]", "<", ">", "|", "*", "_", "`", "#"):
        value = value.replace(character, "\\" + character)
    return value


def _citations(ids: tuple[str, ...]) -> str:
    return " ".join(f"[{source_id}]" for source_id in ids)


class OutputValidator:
    def __init__(self, *, max_output_bytes: int = 2_000_000):
        self.max_output_bytes = max_output_bytes

    def proposal(
        self, raw: str, request: ResearchRequest, available: tuple[str, ...]
    ) -> ResearchProposal:
        data = load_object(raw, max_bytes=self.max_output_bytes)
        fields(data, {"nodes", "target_report_chars"}, optional={"excluded_sources"})
        target = data["target_report_chars"]
        if type(target) is not int or not 1 <= target <= request.max_report_chars:
            invalid("/target_report_chars")
        nodes = []
        for index, item in enumerate(array(data["nodes"], minimum=3, maximum=8)):
            fields(
                item, {"id", "role", "instruction", "depends_on", "calls"}, path=f"/nodes/{index}"
            )
            calls = []
            for call in array(item["calls"], maximum=2):
                fields(call, {"tool", "query"})
                if call["tool"] not in available or call["tool"] not in (
                    "web.search",
                    "arxiv.search",
                ):
                    invalid(f"/nodes/{index}/calls")
                calls.append(Query(call["tool"], text(call["query"], limit=400)))
            nodes.append(
                Node(
                    text(item["id"], limit=32),
                    text(item["role"], limit=60),
                    text(item["instruction"], limit=2000),
                    tuple(text(value, limit=32) for value in array(item["depends_on"], maximum=7)),
                    tuple(calls),
                )
            )
        restrictions = tuple(
            text(value, limit=len(request.query))
            for value in array(
                data.get("excluded_sources", []),
                maximum=64,
            )
        )
        if len(set(restrictions)) != len(restrictions) or any(
            item.casefold() not in request.query.casefold() for item in restrictions
        ):
            invalid("/excluded_sources")
        return ResearchProposal(tuple(nodes), target, restrictions)

    def brief(self, raw: str, *, max_chars: int) -> Report:
        data = load_object(raw, max_bytes=self.max_output_bytes)
        fields(data, {"brief"})
        return Report(_prose(data["brief"], min(max_chars, 2000)), (), (), ())

    @staticmethod
    def _claim(item, known: set[str], limit: int) -> Claim:
        fields(item, {"text", "source_ids"})
        claim_text = _prose(item["text"], limit)
        ids = tuple(
            text(value, limit=18) for value in array(item["source_ids"], minimum=1, maximum=128)
        )
        if len(set(ids)) != len(ids):
            invalid()
        if set(ids) - known:
            raise DomainError("UNKNOWN_SOURCE", "Claim cites an unavailable source")
        return Claim(claim_text, ids)

    @staticmethod
    def _finish(body, claims, gaps, sources, groups, max_chars) -> Report:
        cited = {source_id for claim in claims for source_id in claim.source_ids}
        if any(group and not cited.intersection(source.id for source in group) for group in groups):
            raise DomainError("MISSING_COVERAGE", "An evidence group is not cited")
        output = "\n\n".join(body)
        if gaps:
            output += "\n\n## Limitations\n\n" + "\n".join(f"- {_inline(gap)}" for gap in gaps)
        if len(output) > max_chars:
            raise DomainError("OUTPUT_LIMIT", "Report exceeds the configured character limit")
        return Report(
            output, tuple(claims), tuple(gaps), tuple(s for s in sources if s.id in cited)
        )

    def analysis(self, raw: str, *, sources: tuple[Source, ...], groups, max_chars: int) -> Report:
        data = load_object(raw, max_bytes=self.max_output_bytes)
        fields(data, {"claims", "gaps"})
        known = {source.id for source in sources}
        claims = tuple(
            self._claim(item, known, max_chars)
            for item in array(data["claims"], maximum=1024)
        )
        gaps = [_prose(value, max_chars) for value in array(data["gaps"], maximum=64)]
        if not claims:
            if not gaps:
                invalid("/claims")
            # An explicit lack of permitted evidence is a research limitation,
            # not a reason to manufacture a fact merely to satisfy the schema.
            output = "## Research limitations\n\n" + "\n".join(f"- {_inline(gap)}" for gap in gaps)
            if len(output) > max_chars:
                raise DomainError("OUTPUT_LIMIT", "Research limitations exceed the limit")
            return Report(output, (), tuple(gaps), ())
        body = [f"{_inline(claim.text)} {_citations(claim.source_ids)}" for claim in claims]
        return self._finish(body, claims, gaps, sources, groups, max_chars)

    def synthesis(self, raw: str, *, sources: tuple[Source, ...], groups, max_chars: int) -> Report:
        data = load_object(raw, max_bytes=self.max_output_bytes)
        fields(data, {"title", "sections", "gaps"})
        known = {source.id for source in sources}
        body = ["# " + _inline(_prose(data["title"], min(max_chars, 300)))]
        claims = []
        for section in array(data["sections"], minimum=1, maximum=64):
            fields(section, {"heading"}, optional={"paragraphs", "tables"})
            body.append("## " + _inline(_prose(section["heading"], min(max_chars, 300))))
            for item in array(section.get("paragraphs", []), maximum=1024):
                claim = self._claim(item, known, max_chars)
                claims.append(claim)
                body.append(f"{_inline(claim.text)} {_citations(claim.source_ids)}")
            for table in array(section.get("tables", []), maximum=32):
                fields(table, {"columns", "rows"})
                columns = [
                    _prose(value, min(max_chars, 200))
                    for value in array(table["columns"], minimum=1, maximum=16)
                ]
                rows = [
                    "| " + " | ".join([*map(_inline, columns), "Sources"]) + " |",
                    "| " + " | ".join(["---"] * (len(columns) + 1)) + " |",
                ]
                for row in array(table["rows"], minimum=1, maximum=512):
                    fields(row, {"cells", "source_ids"})
                    cells = [
                        _prose(value, max_chars)
                        for value in array(
                            row["cells"],
                            minimum=len(columns),
                            maximum=len(columns),
                        )
                    ]
                    claim = self._claim(
                        {"text": "; ".join(cells), "source_ids": row["source_ids"]},
                        known,
                        max_chars,
                    )
                    claims.append(claim)
                    rows.append(
                        "| "
                        + " | ".join([*map(_inline, cells), _citations(claim.source_ids)])
                        + " |"
                    )
                body.append("\n".join(rows))
        if not claims:
            invalid("/sections")
        gaps = [_prose(value, max_chars) for value in array(data["gaps"], maximum=64)]
        return self._finish(body, claims, gaps, sources, groups, max_chars)
