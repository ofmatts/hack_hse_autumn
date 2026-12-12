import json
from dataclasses import asdict
from hashlib import sha256

import pytest

from kontur.bootstrap.settings import Settings
from kontur.contracts.codec import decode_nodes, decode_report, decode_source
from kontur.contracts.ports import Claim, Report

from .support import DOCS, GRAPH, TOOLS


def test_published_contracts_match_docs():
    package = DOCS.parent / "kontur"
    assert (package / "contracts/ports.py").read_text(encoding="utf-8") == (
        DOCS / "contracts/ports.py"
    ).read_text(encoding="utf-8")
    assert (package / "storage/migrations/001_init.sql").read_text(encoding="utf-8") == (
        DOCS / "sql/001_init.sql"
    ).read_text(encoding="utf-8")


def test_jsonb_round_trip_and_corruption():
    assert decode_nodes(json.loads(json.dumps(asdict(GRAPH)))["nodes"]) == GRAPH.nodes
    source = decode_source(TOOLS["arxiv_source"])
    claim = Claim("Данные", (source.id,))
    report = Report("Данные", (claim,), ("Пробел",), (source,))
    data = json.loads(json.dumps(asdict(report)))
    assert decode_report(data) == report
    data["claims"][0]["source_ids"] = ["invented"]
    with pytest.raises(ValueError):
        decode_report(data)


@pytest.mark.parametrize(
    "url", ["file:///etc", "https://user@site.test/", "https://test.com/?token=secret"]
)
def test_disallowed_url(url):
    source = dict(
        TOOLS["arxiv_source"],
        kind="web.search",
        locator=url,
        url=url,
        id="S-" + sha256(url.encode()).hexdigest()[:16],
    )
    with pytest.raises(ValueError):
        decode_source(source)


def test_secrets_and_live_mode():
    env = {"DATABASE_URL": "SECRET", "LLM_API_KEY": "SECRET", "SEARCH_API_KEY": "SECRET"}
    settings = Settings.load(env)
    assert settings.tool_env == {"AGENT_MODE": "demo"}
    assert "SECRET" not in repr(settings)
    with pytest.raises(ValueError):
        Settings.load(dict(env, AGENT_MODE="live"))
    assert Settings.load(dict(env, MAX_PARALLEL="1")).max_parallel == 1
    for invalid in ("0", "9"):
        with pytest.raises(ValueError):
            Settings.load(dict(env, MAX_PARALLEL=invalid))
    live = Settings.load(
        dict(
            env,
            AGENT_MODE="live",
            LLM_MODEL="model",
            LLM_ENDPOINT="https://model.test",
            SEARCH_ENDPOINT="https://search.test",
        )
    )
    assert set(live.tool_env) == {"AGENT_MODE", "SEARCH_ENDPOINT", "SEARCH_API_KEY"}
