"""
Monte Carlo simulation engine for the Tariff Stress Tester.

This is the core of the project. It takes portfolio parameters,
applies tariff scenario adjustments, and simulates 10,000 portfolio
paths over 180 trading days using correlated multivariate normal
returns.

Critical methodological choice: holdings are simulated jointly using the
full covariance matrix. This models the fact that stocks in the same sector
tend to move together, especially under macro shocks like tariff escalation.
Assuming independence would dramatically underestimate portfolio risk.
"""

import numpy as np
import pandas as pd

from services.exposure import SectorExposure, Scenario

# Simulation constants — these are architectural decisions
N_SIMULATIONS = 10_000          # number of Monte Carlo paths
HORIZON_DAYS = 180              # total simulation horizon
CHECKPOINTS = [30, 90, 180]     # days at which we snapshot portfolio value
TRADING_DAYS_PER_YEAR = 252
RISK_FREE_RATE = 0.045          # annualised, ~current US 10yr yield
RANDOM_SEED = 42                # same inputs always give the same results


def _apply_scenario_adjustments(
    mean_returns: np.ndarray,
    cov: np.ndarray,
    mean_factors: np.ndarray,
    vol_multipliers: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Apply tariff multipliers to annualised parameters.

    mean_returns are mean LOG returns. The tariff shock applies to the
    expected (arithmetic) return, mu = log_mean + variance / 2, and the
    result is converted back to log drift with the stressed variance.
    Without this, raising volatility would raise expected portfolio value.

    The shock is mu + factor * |mu|, so a negative factor always lowers the
    return, including when the historical return is already negative.

    Returns:
        (adjusted expected returns, adjusted covariance), both annualised
    """
    expected = mean_returns + np.diag(cov) / 2
    adj_expected = expected + mean_factors * np.abs(expected)
    adj_cov = cov * np.outer(vol_multipliers, vol_multipliers)
    return adj_expected, adj_cov


def _run_simulation(
    adj_expected: np.ndarray,
    cov: np.ndarray,
    vol_multipliers: np.ndarray,
    weights: np.ndarray,
    initial_value: float,
) -> dict:
    """
    Simulate buy-and-hold portfolio values at each checkpoint day.

    Daily log returns are i.i.d. multivariate normal, so the return over k
    days is exactly normal with k times the daily mean and covariance. We
    draw once per checkpoint interval instead of once per day.

    Returns:
        Dictionary mapping checkpoint day to an array of N_SIMULATIONS values
    """
    # Square root of the historical covariance (eigh tolerates near-singular
    # matrices). Scenarios only rescale its rows, so all three share the same
    # random shocks and differ purely because of the tariff assumptions.
    eigenvalues, eigenvectors = np.linalg.eigh(cov)
    root = eigenvectors * np.sqrt(np.clip(eigenvalues, 0, None))
    root = root * vol_multipliers[:, None]

    daily_drift = (
        adj_expected - np.sum(root ** 2, axis=1) / 2
    ) / TRADING_DAYS_PER_YEAR

    rng = np.random.default_rng(RANDOM_SEED)
    cumulative = np.zeros((N_SIMULATIONS, len(weights)))
    snapshots = {}
    previous_day = 0

    for day in CHECKPOINTS:
        step = day - previous_day
        shocks = rng.standard_normal((N_SIMULATIONS, len(weights)))
        cumulative += daily_drift * step + (
            shocks @ root.T
        ) * np.sqrt(step / TRADING_DAYS_PER_YEAR)
        snapshots[day] = np.exp(cumulative) @ (weights * initial_value)
        previous_day = day

    return snapshots


def _compute_metrics(
    terminal_values: np.ndarray,
    initial_value: float,
    adj_expected: np.ndarray,
    adj_cov: np.ndarray,
    weights: np.ndarray,
) -> dict:
    """
    Compute scalar risk metrics from the terminal value distribution.

    Returns:
        Dictionary of risk metrics matching the RiskMetrics schema
    """
    # VaR: loss at the 5th percentile of terminal values
    var_threshold = np.percentile(terminal_values, 5)
    var_95 = initial_value - var_threshold

    # CVaR: average loss in the worst 5% of cases
    tail_values = terminal_values[terminal_values <= var_threshold]
    cvar_95 = initial_value - np.mean(tail_values)

    ann_return = float(weights @ adj_expected)
    ann_vol = float(np.sqrt(weights @ adj_cov @ weights))
    sharpe = (ann_return - RISK_FREE_RATE) / ann_vol if ann_vol > 0 else 0.0

    return {
        "expected_value":    float(np.mean(terminal_values)),
        "var_95":            float(var_95),
        "cvar_95":           float(cvar_95),
        "sharpe_ratio":      float(sharpe),
        "annualised_return": ann_return,
        "annualised_vol":    ann_vol,
        "prob_loss_10pct":   float(np.mean(terminal_values < initial_value * 0.90)),
        "prob_loss_20pct":   float(np.mean(terminal_values < initial_value * 0.80)),
    }


def _compute_fan_chart(snapshots: dict) -> dict:
    """
    Compute percentile bands from simulation snapshots.
    These feed directly into the ScenarioFanChart component.

    Args:
        snapshots: dict mapping day -> array of 10,000 portfolio values

    Returns:
        Dictionary with p5, p25, p50, p75, p95 bands
        Each is a list of values at [day 30, day 90, day 180]
    """
    percentiles = [5, 25, 50, 75, 95]
    result = {f"p{p}": [] for p in percentiles}
    result["days"] = CHECKPOINTS

    for day in CHECKPOINTS:
        vals = snapshots[day]
        for p in percentiles:
            result[f"p{p}"].append(float(np.percentile(vals, p)))

    return result


def run_scenario(
    mean_returns: pd.Series,
    cov_matrix: pd.DataFrame,
    tickers: list[str],
    weights: list[float],
    initial_value: float,
    scenario: Scenario,
    exposures: list[SectorExposure],
) -> dict:
    """
    Run the full Monte Carlo simulation for one scenario.

    Args:
        mean_returns:  annualised mean log returns from data_fetcher
        cov_matrix:    annualised covariance matrix from data_fetcher
        tickers:       list of ticker symbols
        weights:       portfolio weights as decimals
        initial_value: starting portfolio value in USD
        scenario:      'baseline', 'escalation', or 'trade_war'
        exposures:     sector exposure profile per ticker, same order

    Returns:
        Dictionary with 'fan_chart' and 'metrics' keys,
        matching ScenarioResult schema structure.
    """
    # Select by ticker so rows and columns always line up with the weights
    means = mean_returns.loc[tickers].to_numpy(dtype=float)
    cov = cov_matrix.loc[tickers, tickers].to_numpy(dtype=float)

    weights_array = np.array(weights, dtype=float)
    weights_array /= weights_array.sum()

    multipliers = [getattr(e, scenario.value) for e in exposures]
    mean_factors = np.array([m.mean_factor for m in multipliers])
    vol_multipliers = np.array([m.vol_multiplier for m in multipliers])

    adj_expected, adj_cov = _apply_scenario_adjustments(
        means, cov, mean_factors, vol_multipliers
    )
    snapshots = _run_simulation(
        adj_expected, cov, vol_multipliers, weights_array, initial_value
    )

    return {
        "fan_chart": _compute_fan_chart(snapshots),
        "metrics": _compute_metrics(
            snapshots[HORIZON_DAYS], initial_value,
            adj_expected, adj_cov, weights_array
        ),
    }
