"""
Guardrail tests enforcing zero benchmark/eval leakage across all prompts and tool
schemas, plus unit tests for the safe declarative `TabularDataTool` (`tabular_data`).
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from webresearch import Config, ParallelResearchAgent, ReActAgent, TabularDataTool, build_tool_manager
from webresearch.agent import _NATIVE_SYSTEM_INSTRUCTION


def _collect_all_agent_prompts_and_schemas() -> str:
    """Gather every system prompt, orchestration prompt, and tool description/schema."""
    cfg = Config()
    cfg.serper_api_key = "dummy"
    tm = build_tool_manager(cfg, allow_code=True)

    captured_prompts = [_NATIVE_SYSTEM_INSTRUCTION]

    # Legacy text-ReAct prompt
    text_agent = ReActAgent(llm=MagicMock(), tool_manager=tm)
    captured_prompts.append(text_agent._build_prompt("GENERIC_USER_QUERY"))

    # ParallelResearchAgent decompose, evaluate_gaps, and synthesize prompts
    p_llm = MagicMock()
    p_llm.generate.side_effect = lambda prompt, **kw: (
        captured_prompts.append(prompt),
        "SATISFIED",
    )[1]
    p_agent = ParallelResearchAgent(llm=p_llm, tool_manager=tm)
    p_agent._decompose("GENERIC_USER_QUERY")
    p_agent._evaluate_gaps("GENERIC_USER_QUERY", [("sub", "finding")], set())
    p_agent._synthesize("GENERIC_USER_QUERY", [("sub", "finding")])

    # Every registered tool description + JSON schema
    for tool in tm.get_all_tools():
        captured_prompts.append(tool.name)
        captured_prompts.append(tool.description)
        captured_prompts.append(json.dumps(tool.parameters_schema))

    return "\n".join(captured_prompts).lower()


def test_zero_benchmark_or_domain_leakage_across_prompts_and_tools():
    corpus = _collect_all_agent_prompts_and_schemas()

    forbidden_terms = [
        # tasks.txt & benchmark.json entities / domain terms
        "shaikh",
        "pallikaris",
        "geneva",
        "volkswagen",
        "stellantis",
        "efrag",
        "joe biden",
        "epoch ai",
        "scope 1",
        "scope 2",
        "co₂e",
        "co2e",
        "ch₄",
        "n₂o",
        "eu ai act",
        "35 million",
        # browsecomp_sample.json answers / entities
        "grischuk",
        "selective scan",
        "mamba",
        "tallinn",
        "alphago",
        "dvorak",
        "becquerel",
        # subtle eval-shaped prompt echoes we neutralized
        "associated with a city",
        "specific officer",
        "2-entity comparison",
        "2-company comparison",
    ]

    leaked = [term for term in forbidden_terms if term in corpus]
    assert leaked == [], f"Benchmark/domain leakage detected in prompts or tool schemas: {leaked}"

    # Also dynamically check multi-word ground-truth answers from benchmark JSON files
    repo_root = Path(__file__).resolve().parent.parent
    bench_json = json.loads((repo_root / "benchmarks" / "benchmark.json").read_text(encoding="utf-8"))
    for case in bench_json:
        for kw in case.get("expected_contains", []):
            if len(kw) >= 4:
                assert kw.lower() not in corpus, f"Leaked benchmark answer keyword: {kw!r}"


def test_tabular_data_tool_filtering_sorting_and_running_max():
    csv_sample = "\n".join(
        [
            "Model,Date,Domain,Compute_FLOP",
            "Alpha,2019-01-10,Vision,1.0e20",
            "Beta,2020-05-15,Language,5.0e21",
            "Gamma,2021-03-01,Vision,2.0e21",
            "Delta,2022-11-20,Language,",
            "Epsilon,2023-04-12,Language,2.5e23",
            "Zeta,2023-09-01,Vision,1.8e23",
        ]
    )
    tool = TabularDataTool(max_length=8000)

    # 1. Chronological running-maximum time series (filters out Gamma, blank Delta, and Zeta)
    ts_out = tool._analyze_csv_text(
        csv_sample,
        url="https://data.example.org/models.csv",
        columns=["Model", "Date", "Compute_FLOP"],
        sort_by="Date",
        descending=False,
        running_max_by="Compute_FLOP",
    )
    assert "Alpha" in ts_out
    assert "Beta" in ts_out
    assert "Epsilon" in ts_out
    assert "Gamma" not in ts_out
    assert "Delta" not in ts_out
    assert "Zeta" not in ts_out

    # 2. Column=value filtering + descending numeric sort
    lang_out = tool._analyze_csv_text(
        csv_sample,
        url="https://data.example.org/models.csv",
        filter_query="Domain=Language",
        non_empty_col="Compute_FLOP",
        sort_by="Compute_FLOP",
        descending=True,
    )
    assert "Epsilon" in lang_out
    assert "Beta" in lang_out
    assert "Delta" not in lang_out
    assert "Alpha" not in lang_out
    assert lang_out.index("Epsilon") < lang_out.index("Beta")


@pytest.mark.parametrize("bad_url", ["http://127.0.0.1/secret.csv", "file:///etc/passwd"])
def test_tabular_data_tool_blocks_ssrf_urls(bad_url):
    tool = TabularDataTool()
    res = tool.execute(url=bad_url)
    assert "Error:" in res


def test_streamed_response_decoding_never_touches_apparent_encoding(monkeypatch, tmp_path):
    """Regression test: streamed responses with default ISO-8859-1 must not call resp.apparent_encoding."""
    from webresearch.tools.scrape import ScrapeTool

    class _StreamedResp:
        url = "https://public.example.org/data.csv"
        status_code = 200
        headers = {"Content-Type": "text/csv"}
        encoding = "ISO-8859-1"  # requests default when charset is omitted

        def __init__(self, payload: bytes):
            self._payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=65536):
            yield self._payload

        @property
        def apparent_encoding(self):
            raise RuntimeError("The content for this response was already consumed")

    monkeypatch.setattr("webresearch.tools.tabular.validate_public_http_url", lambda _u: None)
    monkeypatch.setattr("webresearch.tools.scrape.validate_public_http_url", lambda _u: None)

    # 1. TabularDataTool decodes UTF-8 BOM CSV cleanly without touching apparent_encoding
    t_tool = TabularDataTool()
    monkeypatch.setattr(t_tool, "_cache_file_for_url", lambda _u: tmp_path / "c.csv")
    monkeypatch.setattr(
        t_tool._session,
        "get",
        lambda *a, **kw: _StreamedResp(b"\xef\xbb\xbfModel,Score\nAlpha,42\n"),
    )
    out = t_tool.execute(url="https://public.example.org/data.csv")
    assert "Alpha" in out
    assert "42" in out
    assert "\ufeff" not in out

    # 2. ScrapeTool decodes streamed HTML with default ISO-8859-1 without touching apparent_encoding
    s_tool = ScrapeTool()
    body_text = b"Hello UTF-8 \xe2\x80\x94 world. " + (b"Detailed article paragraph content for testing. " * 6)
    html_resp = _StreamedResp(b"<html><body><article><p>" + body_text + b"</p></article></body></html>")
    html_resp.headers = {"Content-Type": "text/html"}
    monkeypatch.setattr(s_tool, "_fetch_with_retry", lambda _u: (html_resp, html_resp._payload))
    s_out = s_tool.execute(url="https://public.example.org/page")
    assert "Hello UTF-8 — world" in s_out

