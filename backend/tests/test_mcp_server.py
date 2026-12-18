"""
In-memory tests for the MCP server: a real MCP client talks to the server
object directly, so no network or Gemini calls are made.
"""
import numpy as np
import pytest
from mcp import Client

from backend import mcp_server
from backend.agents.evaluator_agent.tax_engine import compare_regimes as engine_compare
from backend.agents.input_agent.schemas import UserFinancialProfile
from backend.agents.matcher_agent.retriever import TaxRetriever
from backend.mcp_server import mcp

pytestmark = pytest.mark.asyncio


class _StubEmbedder:
    """Fixed query vector: the dense half of hybrid search runs without an API call."""
    name = "stub"

    def __init__(self, dim: int) -> None:
        self.vec = (np.ones(dim, dtype=np.float32) / np.sqrt(dim)).tolist()

    def embed_query(self, text: str) -> list[float]:
        return self.vec

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.vec for _ in texts]


@pytest.fixture(scope="module")
def retriever():
    import faiss
    from backend.agents.matcher_agent.retriever import DEFAULT_INDEX_DIR
    dim = faiss.read_index(str(DEFAULT_INDEX_DIR / "kb.faiss")).d
    return TaxRetriever(embedder=_StubEmbedder(dim))


@pytest.fixture(autouse=True)
def _inject(retriever):
    mcp_server.set_retriever(retriever)
    yield
    mcp_server.set_retriever(None)


def _text(result) -> str:
    return " ".join(getattr(c, "text", "") for c in result.content)


# The web app's sample profile: ₹15.6L salary, metro rent, full 80C/80D/NPS.
SAMPLE = dict(
    gross_salary=1_560_000, basic_salary=900_000, hra_received=360_000, monthly_rent_paid=25_000,
    professional_tax=2_400, investments_80c=150_000, health_insurance_self=25_000, employee_nps_80ccd1b=50_000,
)


async def test_lists_both_tools_with_constraints():
    async with Client(mcp) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == {"search_tax_law", "compare_regimes"}

    top_k = tools["search_tax_law"].input_schema["properties"]["top_k"]
    assert (top_k["minimum"], top_k["maximum"]) == (1, 10)
    props = tools["compare_regimes"].input_schema["properties"]
    assert props["investments_80c"]["minimum"] == 0
    assert tools["compare_regimes"].output_schema is not None


async def test_compare_regimes_structured_sample():
    async with Client(mcp) as client:
        result = await client.call_tool("compare_regimes", SAMPLE)
    assert not result.is_error
    data = result.structured_content
    assert data["old_regime"]["total_tax"] == 139_650
    assert data["new_regime"]["total_tax"] == 106_860
    assert data["recommended_regime"] == "new"
    assert data["savings"] == 32_790
    assert data["assessment_year"] == "AY2026-27"


async def test_rejects_negative_salary():
    async with Client(mcp) as client:
        result = await client.call_tool("compare_regimes", {"gross_salary": -1})
    assert result.is_error
    assert not result.structured_content


async def test_rejects_components_over_gross():
    async with Client(mcp) as client:
        result = await client.call_tool("compare_regimes", {"gross_salary": 500_000, "basic_salary": 600_000})
    assert result.is_error
    assert "exceeds gross_salary" in _text(result)


async def test_search_returns_cited_passages():
    async with Client(mcp) as client:
        result = await client.call_tool("search_tax_law", {"query": "section 80C deduction limit", "top_k": 5})
    assert not result.is_error
    passages = result.structured_content["results"]
    assert 1 <= len(passages) <= 5
    assert all(p["section_ref"] for p in passages)
    assert any("80C" in p["section_ref"] for p in passages)


async def test_search_rejects_empty_query():
    async with Client(mcp) as client:
        result = await client.call_tool("search_tax_law", {"query": "   "})
    assert result.is_error
    assert "must not be empty" in _text(result)


async def test_search_rejects_top_k_out_of_range():
    async with Client(mcp) as client:
        result = await client.call_tool("search_tax_law", {"query": "80D", "top_k": 11})
    assert result.is_error


# Golden cases from test_tax_golden.py, sent through MCP. Tool args use gross
# salary; the equivalent engine profile is built the way the web app builds it.
GOLDEN = [
    # (id, tool args, engine profile kwargs, regime, expected total tax)
    ("new: 12.75L salary -> zero tax", dict(gross_salary=1_275_000), dict(basic_salary=1_275_000), "new", 0),
    ("new: 12.1L taxable -> marginal relief", dict(gross_salary=1_285_000), dict(basic_salary=1_285_000), "new", 10_400),
    ("old: senior 60-79", dict(gross_salary=750_000, age_bracket="60_79"),
     dict(basic_salary=750_000, age_bracket="60_79"), "old", 52_000),
    ("old: HRA Rule 2A metro",
     dict(gross_salary=1_200_000, basic_salary=600_000, hra_received=300_000, monthly_rent_paid=25_000),
     dict(basic_salary=600_000, hra_received=300_000, special_allowance=300_000, monthly_rent_paid=25_000), "old", 98_280),
    ("old: sample profile (288B rounding)", SAMPLE,
     dict(basic_salary=900_000, hra_received=360_000, special_allowance=300_000, monthly_rent_paid=25_000,
          professional_tax=2_400, investments_80c=150_000, health_insurance_self=25_000, employee_nps_80ccd1b=50_000),
     "old", 139_650),
]


@pytest.mark.parametrize("case_id,args,profile_kw,regime,expected", GOLDEN, ids=[g[0] for g in GOLDEN])
async def test_golden_cases_match_engine(case_id, args, profile_kw, regime, expected):
    async with Client(mcp) as client:
        result = await client.call_tool("compare_regimes", args)
    assert not result.is_error, _text(result)
    via_mcp = result.structured_content[f"{regime}_regime"]["total_tax"]

    profile = UserFinancialProfile(input_method="manual", city_type="metro",
                                   **{"age_bracket": "under60", **profile_kw})
    direct = getattr(engine_compare(profile), f"{regime}_regime").total_tax

    assert via_mcp == pytest.approx(expected)
    assert via_mcp == pytest.approx(direct)
