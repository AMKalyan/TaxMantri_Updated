"""
MCP server exposing TaxMantri's law search and regime comparison to any MCP
client (desktop AI assistants, Cursor, the MCP Inspector).

Run:
    python -m backend.mcp_server            # stdio (default)
    python -m backend.mcp_server --http     # streamable HTTP on :8000/mcp, rate limited (see mcp_http.py)

Both tools call the same code the web app uses: TaxRetriever.hybrid_search
(BM25 + FAISS, reciprocal rank fusion) and the rule-based compare_regimes engine.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal, Optional

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, ValidationError

from backend.agents.evaluator_agent.schemas import DeductionBreakdown, RegimeResult
from backend.agents.evaluator_agent.tax_engine import ASSESSMENT_YEAR, compare_regimes as run_engine
from backend.agents.input_agent.schemas import UserFinancialProfile

# stdout carries the stdio protocol, so logs must go to stderr.
logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("taxmantri.mcp")

INSTRUCTIONS = """TaxMantri computes Indian income tax for salaried ITR-1 filers, FY 2025-26 (AY 2026-27).

- Use compare_regimes for any tax amount. Never state a rupee amount that did not come from a tool result.
- Use search_tax_law for rules and limits, and cite the section_ref of every passage you rely on.
- If the tools can't answer, say so rather than guessing. Results are for education, not professional tax advice."""

mcp = MCPServer(name="TaxMantri", instructions=INSTRUCTIONS)

Amount = Annotated[float, Field(ge=0)]


# ── retriever (loaded once, on first use) ────────────────────────────────────
_retriever: Any = None
_retriever_lock = threading.Lock()

# Set by the HTTP deployment (backend/mcp_http.py) to enforce a daily search cap.
# Returns a message when the quota is used up, otherwise None.
_search_guard: Optional[Callable[[], Awaitable[Optional[str]]]] = None


def set_search_guard(guard: Optional[Callable[[], Awaitable[Optional[str]]]]) -> None:
    global _search_guard
    _search_guard = guard


def set_retriever(retriever: Any) -> None:
    """Inject a retriever (used by tests)."""
    global _retriever
    _retriever = retriever


def get_retriever() -> Any:
    global _retriever
    with _retriever_lock:
        if _retriever is None:
            from backend.agents.matcher_agent.retriever import TaxRetriever
            try:
                _retriever = TaxRetriever()
            except Exception as exc:
                logger.warning("Could not load the tax-law index (%s): %s", type(exc).__name__, exc, exc_info=True)
                raise ToolError(
                    "The tax-law index is unavailable. It needs knowledge_base/indexes/ and GEMINI_API_KEY "
                    "(for query embeddings) on the server."
                ) from exc
        return _retriever


# ── output models ────────────────────────────────────────────────────────────
class LawPassage(BaseModel):
    rank: int
    section_ref: str = Field(description="Section reference to cite, e.g. 'Section 80C'.")
    text: str
    source_file: str = ""
    chunk_id: str


class SearchResults(BaseModel):
    query: str
    results: list[LawPassage]


class RegimeSummary(BaseModel):
    gross_income: float
    total_deductions: float
    taxable_income: float
    tax_before_cess: float = Field(description="Tax after the 87A rebate, before 4% cess.")
    cess: float
    total_tax: float = Field(description="Final tax payable, rounded under Section 288B.")
    deductions: DeductionBreakdown


class RegimeComparison(BaseModel):
    assessment_year: str
    recommended_regime: Literal["old", "new"]
    savings: float = Field(description="How much less tax the recommended regime charges.")
    old_regime: RegimeSummary
    new_regime: RegimeSummary
    rationale: str
    old_regime_suggestions: list[str]
    new_regime_suggestions: list[str]


def _summary(r: RegimeResult) -> RegimeSummary:
    return RegimeSummary(
        gross_income=r.gross_income,
        total_deductions=r.total_deductions,
        taxable_income=r.taxable_income,
        tax_before_cess=r.tax_before_cess,
        cess=r.cess,
        total_tax=r.total_tax,
        deductions=r.deduction_breakdown,
    )


# ── tools ────────────────────────────────────────────────────────────────────
@mcp.tool()
async def search_tax_law(
    query: Annotated[str, Field(description="What to look up, e.g. 'HRA exemption metro city' or 'section 80D limit'.")],
    top_k: Annotated[int, Field(ge=1, le=10, description="Number of passages to return.")] = 5,
) -> SearchResults:
    """Search the Income Tax Act knowledge base (AY 2026-27) with hybrid BM25 + vector search.
    Returns passages with section references to cite."""
    query = query.strip()
    if not query:
        raise ToolError("Query must not be empty. Describe the rule or section to look up.")

    if _search_guard is not None:
        message = await _search_guard()
        if message:
            raise ToolError(message)

    retriever = get_retriever()
    chunks = await anyio.to_thread.run_sync(retriever.hybrid_search, query, top_k)
    return SearchResults(
        query=query,
        results=[
            LawPassage(
                rank=i,
                section_ref=c.get("section_ref", ""),
                text=c["text"],
                source_file=c.get("source_file", ""),
                chunk_id=c["chunk_id"],
            )
            for i, c in enumerate(chunks, start=1)
        ],
    )


@mcp.tool()
def compare_regimes(
    gross_salary: Annotated[float, Field(gt=0, description="Total annual salary (CTC cash components), INR.")],
    basic_salary: Annotated[Optional[float], Field(ge=0, description="Annual basic salary; drives the HRA and employer-NPS caps. Defaults to gross_salary.")] = None,
    hra_received: Annotated[Amount, Field(description="Annual HRA component of the salary.")] = 0,
    lta: Annotated[Amount, Field(description="Annual Leave Travel Allowance component.")] = 0,
    monthly_rent_paid: Annotated[Amount, Field(description="Rent paid per month (for the HRA exemption).")] = 0,
    city_type: Literal["metro", "non_metro"] = "metro",
    age_bracket: Literal["under60", "60_79", "80plus"] = "under60",
    other_income: Annotated[Amount, Field(description="Interest and other non-salary income, annual.")] = 0,
    professional_tax: Annotated[float, Field(ge=0, le=2500)] = 0,
    investments_80c: Annotated[Amount, Field(description="Section 80C total (capped at ₹1,50,000 by the engine).")] = 0,
    health_insurance_self: Annotated[Amount, Field(description="80D premium for self/family.")] = 0,
    health_insurance_parents: Annotated[Amount, Field(description="80D premium for parents.")] = 0,
    parent_senior_citizen: bool = False,
    employee_nps_80ccd1b: Annotated[Amount, Field(description="Own NPS contribution, 80CCD(1B).")] = 0,
    employer_nps_80ccd2: Annotated[Amount, Field(description="Employer NPS contribution, 80CCD(2).")] = 0,
    home_loan_interest: Annotated[Amount, Field(description="Self-occupied home loan interest, 24(b).")] = 0,
    savings_interest_80tta: Annotated[Amount, Field(description="Deposit interest for 80TTA/80TTB.")] = 0,
) -> RegimeComparison:
    """Compute income tax under both the Old and New regimes for FY 2025-26 (AY 2026-27) with
    TaxMantri's rule-based engine, and recommend the cheaper one. All amounts are annual INR."""
    basic = gross_salary if basic_salary is None else basic_salary
    special = gross_salary - basic - hra_received - lta
    if special < 0:
        raise ToolError(
            f"basic_salary + hra_received + lta (₹{basic + hra_received + lta:,.0f}) "
            f"exceeds gross_salary (₹{gross_salary:,.0f})."
        )

    try:
        profile = UserFinancialProfile(
            input_method="manual",
            basic_salary=basic,
            hra_received=hra_received,
            lta=lta,
            special_allowance=special,
            monthly_rent_paid=monthly_rent_paid,
            city_type=city_type,
            age_bracket=age_bracket,
            other_income=other_income,
            professional_tax=professional_tax,
            investments_80c=investments_80c,
            health_insurance_self=health_insurance_self,
            health_insurance_parents=health_insurance_parents,
            parent_senior_citizen=parent_senior_citizen,
            employee_nps_80ccd1b=employee_nps_80ccd1b,
            employer_nps_80ccd2=employer_nps_80ccd2,
            home_loan_interest=home_loan_interest,
            savings_interest_80tta=savings_interest_80tta,
        )
    except ValidationError as exc:
        issues = "; ".join(e["msg"] for e in exc.errors())
        raise ToolError(f"Invalid inputs: {issues}") from exc

    result = run_engine(profile)
    return RegimeComparison(
        assessment_year=ASSESSMENT_YEAR,
        recommended_regime=result.recommended_regime,
        savings=result.savings_amount,
        old_regime=_summary(result.old_regime),
        new_regime=_summary(result.new_regime),
        rationale=result.rationale,
        old_regime_suggestions=result.old_regime_suggestions,
        new_regime_suggestions=result.new_regime_suggestions,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="TaxMantri MCP server")
    parser.add_argument("--http", action="store_true", help="Serve streamable HTTP instead of stdio.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    args = parser.parse_args()

    if args.http:
        import uvicorn
        from backend.mcp_http import create_http_app

        # proxy_headers off: client_ip() reads X-Forwarded-For itself (right-most trusted hop).
        uvicorn.run(create_http_app(), host=args.host, port=args.port, proxy_headers=False)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
