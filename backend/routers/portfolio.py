"""
Portfolio analysis router for the Tariff Stress Tester API.

Exposes POST /analyze — the single endpoint the frontend calls
when the user clicks 'Run Analysis'.

This router does no computation itself. It validates the request
(via Pydantic), calls the services in the correct order, assembles
the response, and returns it. All logic lives in services/.
"""

import time
from fastapi import APIRouter, HTTPException

from models.schemas import (
    PortfolioRequest,
    PortfolioResponse,
    ScenarioResult,
    FanChartData,
    RiskMetrics,
    HoldingExposure,
    CompareRequest,
    PortfolioSummary,
    CompareResponse,
)
from services.data_fetcher import get_portfolio_data, DataUnavailableError
from services.risk_engine import run_scenario
from services.exposure import build_exposure_report, get_exposure_for_ticker, Scenario
from services.llm_summary import generate_summary

router = APIRouter(prefix="/portfolio", tags=["portfolio"])

# Scenario definitions — id, display name, display label
# The full metadata lives in routers/scenarios.py
# Here we only need the ids to iterate over
SCENARIO_CONFIGS = [
    {
        "id":    Scenario.baseline,
        "name":  "Baseline",
        "label": "Current tariffs hold",
    },
    {
        "id":    Scenario.escalation,
        "name":  "Escalation",
        "label": "+30% tariffs on tech and pharma imports",
    },
    {
        "id":    Scenario.trade_war,
        "name":  "Trade War",
        "label": "Full retaliatory tariff escalation",
    },
]


def _run_analysis(portfolio: PortfolioRequest, label: str = "") -> tuple:
    """
    Fetch data, look up sectors once, and simulate all three scenarios.

    Returns:
        (tickers, weights, scenario_results, metrics_by_id, exposure_data)

    Raises:
        HTTPException 400: invalid tickers or insufficient data
        HTTPException 503: market data provider unavailable
        HTTPException 500: unexpected computation error
    """
    tickers = [h.ticker for h in portfolio.holdings]
    weights = [h.weight for h in portfolio.holdings]
    prefix = f"Portfolio {label}: " if label else ""

    try:
        market_data = get_portfolio_data(tickers)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"{prefix}{e}")
    except DataUnavailableError as e:
        raise HTTPException(status_code=503, detail=f"{prefix}{e}")
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"{prefix}Failed to fetch market data: {e}"
        )

    exposures = [get_exposure_for_ticker(t) for t in tickers]
    scenario_results = []
    all_metrics = {}

    for config in SCENARIO_CONFIGS:
        try:
            result = run_scenario(
                mean_returns=market_data["mean_returns"],
                cov_matrix=market_data["cov_matrix"],
                tickers=tickers,
                weights=weights,
                initial_value=portfolio.initial_value,
                scenario=config["id"],
                exposures=exposures,
            )
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"{prefix}Simulation failed for scenario {config['name']}: {e}"
            )

        all_metrics[config["id"].value] = result["metrics"]
        scenario_results.append(
            ScenarioResult(
                scenario_name=config["name"],
                scenario_label=config["label"],
                fan_chart=FanChartData(**result["fan_chart"]),
                metrics=RiskMetrics(**result["metrics"]),
            )
        )

    exposure_data = [
        {**item, "weight": weight}
        for item, weight in zip(build_exposure_report(tickers, exposures), weights)
    ]

    return tickers, weights, scenario_results, all_metrics, exposure_data


# Plain `def` endpoints: FastAPI runs them in a thread pool, so slow Yahoo
# calls don't block the event loop (and the platform's health checks).
@router.post("/analyze", response_model=PortfolioResponse)
def analyze_portfolio(request: PortfolioRequest):
    """
    Run Monte Carlo stress test on a portfolio under three tariff scenarios.

    Accepts a list of holdings with weights, fetches 2 years of price
    history, runs 10,000 simulation paths per scenario, and returns
    fan chart data, risk metrics, exposure heatmap, and risk summary.
    """
    start_time = time.time()

    tickers, weights, scenario_results, all_metrics, exposure_data = (
        _run_analysis(request)
    )

    try:
        llm_summary = generate_summary(
            tickers=tickers,
            weights=weights,
            metrics_by_scenario=all_metrics,
            holdings_exposure=exposure_data,
        )
    except Exception as e:
        # Summary failure should never crash the whole response
        print(f"[portfolio] summary failed: {e}")
        llm_summary = (
            "Risk summary unavailable. Please review the metrics table "
            "and fan chart for portfolio risk details."
        )

    return PortfolioResponse(
        scenarios=scenario_results,
        holdings_exposure=[HoldingExposure(**item) for item in exposure_data],
        llm_summary=llm_summary,
        computation_time_s=round(time.time() - start_time, 2),
    )


def _build_portfolio_summaries(
    tickers: list,
    weights: list,
    scenario_results: list,
    exposure_data: list,
    label: str
) -> list:
    """
    Helper to build PortfolioSummary objects from analysis results.

    Args:
        tickers: List of stock tickers
        weights: Portfolio weights
        scenario_results: List of ScenarioResult objects from analysis
        exposure_data: Exposure report from build_exposure_report
        label: Portfolio label ('A' or 'B')

    Returns:
        List of PortfolioSummary objects, one per scenario
    """
    summaries = []

    # Find the holding with highest exposure score
    top_exposure_idx = max(
        range(len(exposure_data)),
        key=lambda i: exposure_data[i]["exposure_score"]
    )
    top_exposure_ticker = tickers[top_exposure_idx]
    top_exposure_score = exposure_data[top_exposure_idx]["exposure_score"]

    for scenario in scenario_results:
        summary = PortfolioSummary(
            label=label,
            tickers=tickers,
            scenario_name=scenario.scenario_name.lower(),
            expected_value=scenario.metrics.expected_value,
            var_95=scenario.metrics.var_95,
            prob_loss_20pct=scenario.metrics.prob_loss_20pct,
            sharpe_ratio=scenario.metrics.sharpe_ratio,
            annualised_return=float(getattr(scenario.metrics, 'annualised_return', 0) or 0),
            annualised_vol=scenario.metrics.annualised_vol,
            top_exposure=top_exposure_ticker,
            top_exposure_score=top_exposure_score,
        )
        summaries.append(summary)

    return summaries


@router.post("/compare", response_model=CompareResponse)
def compare_portfolios(request: CompareRequest):
    """
    Compare two portfolios side-by-side under tariff stress scenarios.

    The safer portfolio is the one with the lower probability of a 20%+
    loss, averaged across the three scenarios.
    """
    summaries = {}
    for label, portfolio in (("A", request.portfolio_a), ("B", request.portfolio_b)):
        tickers, weights, scenario_results, _, exposure_data = _run_analysis(
            portfolio, label
        )
        summaries[label] = _build_portfolio_summaries(
            tickers, weights, scenario_results, exposure_data, label
        )
    summaries_a, summaries_b = summaries["A"], summaries["B"]

    # --- Determine winner based on average prob_loss_20pct across all scenarios ---
    avg_loss_a = sum(s.prob_loss_20pct for s in summaries_a) / len(summaries_a)
    avg_loss_b = sum(s.prob_loss_20pct for s in summaries_b) / len(summaries_b)

    diff = abs(avg_loss_a - avg_loss_b)

    if diff < 0.005:  # less than 0.5 percentage points difference
        winner = "TIE"
        winner_reason = (
            f"Both portfolios show essentially identical tariff risk "
            f"({avg_loss_a*100:.1f}% vs {avg_loss_b*100:.1f}% probability "
            f"of a 20%+ loss, averaged across scenarios). The difference is "
            f"within simulation noise and is not meaningful."
        )
    elif avg_loss_a < avg_loss_b:
        winner = "A"
        winner_reason = (
            f"Portfolio A has a {diff*100:.1f} point lower probability of "
            f"a 20%+ loss, averaged across the three scenarios "
            f"({avg_loss_a*100:.1f}% vs {avg_loss_b*100:.1f}%)."
        )
    else:
        winner = "B"
        winner_reason = (
            f"Portfolio B has a {diff*100:.1f} point lower probability of "
            f"a 20%+ loss, averaged across the three scenarios "
            f"({avg_loss_b*100:.1f}% vs {avg_loss_a*100:.1f}%)."
        )

    return CompareResponse(
        portfolio_a=summaries_a,
        portfolio_b=summaries_b,
        winner=winner,
        winner_reason=winner_reason,
    )