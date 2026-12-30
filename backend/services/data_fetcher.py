"""
Data fetching service for the Tariff Stress Tester.

Responsible for one thing only: given a list of tickers,
fetch 2 years of daily adjusted close prices from Yahoo Finance
and return the log returns and covariance matrix.

No simulation logic lives here. No exposure logic lives here.
This module fetches and transforms raw price data — nothing else.
"""

import time

import numpy as np
import pandas as pd
import yfinance as yf

MIN_HISTORY_DAYS = 252
PRICE_CACHE_TTL_S = 3600
DOWNLOAD_ATTEMPTS = 3

# ticker -> (fetched_at, close price Series)
_price_cache: dict[str, tuple[float, pd.Series]] = {}


class DataUnavailableError(Exception):
    """Yahoo Finance returned nothing at all (outage or rate limit)."""


def _download_closes(tickers: list[str]) -> dict[str, pd.Series]:
    """One Yahoo download. Returns only the tickers that actually have data."""
    # threads=False: parallel downloads can hit "database is locked" in
    # yfinance's cache on a fresh container, silently dropping a ticker.
    raw = yf.download(
        tickers=tickers,
        period="2y",
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if raw is None or raw.empty:
        return {}

    if isinstance(raw.columns, pd.MultiIndex):
        closes = raw["Close"]
    else:
        closes = raw[["Close"]].rename(columns={"Close": tickers[0]})

    return {
        t: closes[t].dropna()
        for t in tickers
        if t in closes.columns and closes[t].notna().any()
    }


def _get_closes(tickers: list[str]) -> dict[str, pd.Series]:
    """Cached close prices, retrying any ticker Yahoo failed to return."""
    now = time.time()
    found = {
        t: _price_cache[t][1]
        for t in tickers
        if t in _price_cache and now - _price_cache[t][0] < PRICE_CACHE_TTL_S
    }

    for attempt in range(DOWNLOAD_ATTEMPTS):
        pending = [t for t in tickers if t not in found]
        if not pending:
            break
        if attempt:
            time.sleep(attempt)
        try:
            fetched = _download_closes(pending)
        except Exception as e:
            print(f"[data_fetcher] download attempt {attempt + 1} failed: {e}")
            continue
        for t, series in fetched.items():
            _price_cache[t] = (time.time(), series)
            found[t] = series

    return found


def fetch_price_data(tickers: list[str]) -> pd.DataFrame:
    """
    Fetch 2 years of daily adjusted close prices for a list of tickers.

    Args:
        tickers: List of uppercase stock ticker symbols e.g. ['AAPL', 'NVDA']

    Returns:
        DataFrame with dates as index and tickers as columns IN THE ORDER
        REQUESTED (the simulation matches columns to weights by position).

    Raises:
        ValueError: If a ticker is unknown or has insufficient price history.
        DataUnavailableError: If no ticker could be fetched at all.
    """
    closes = _get_closes(tickers)

    if not closes:
        raise DataUnavailableError(
            "Could not get market data from Yahoo Finance. Check the symbols, "
            "or try again in a minute."
        )

    missing = [t for t in tickers if t not in closes]
    if missing:
        raise ValueError(
            f"Could not fetch price data for: {', '.join(missing)}. "
            f"Check the symbol, or try again in a minute."
        )

    short = [t for t in tickers if len(closes[t]) < MIN_HISTORY_DAYS]
    if short:
        raise ValueError(
            f"Insufficient price history for: {', '.join(short)}. "
            f"At least {MIN_HISTORY_DAYS} trading days (1 year) are needed."
        )

    # Forward-fill market holidays, then keep only dates where every ticker
    # has traded. No back-filling: that would invent flat returns.
    prices = pd.DataFrame({t: closes[t] for t in tickers}).sort_index()
    prices = prices.ffill().dropna()

    if len(prices) < MIN_HISTORY_DAYS:
        raise ValueError(
            f"Insufficient overlapping price history. Got {len(prices)} days, "
            f"need at least {MIN_HISTORY_DAYS}."
        )

    return prices


def compute_log_returns(prices: pd.DataFrame) -> pd.DataFrame:
    """
    Compute daily log returns from price data.

    We use log returns (not simple returns) because they are:
    1. Time-additive: log returns over multiple days sum correctly
    2. Normally distributed: better statistical properties for simulation
    3. Symmetric: a 50% loss and 100% gain are equal in magnitude

    Formula: r_t = ln(P_t / P_{t-1})

    Args:
        prices: DataFrame of adjusted close prices

    Returns:
        DataFrame of daily log returns, same shape minus the first row
    """
    log_returns = np.log(prices / prices.shift(1)).dropna()
    return log_returns


def compute_covariance_matrix(log_returns: pd.DataFrame) -> pd.DataFrame:
    """
    Compute the annualised covariance matrix of daily log returns.

    This is the critical methodological choice in the simulation.
    We do NOT assume independence between holdings. The covariance
    matrix captures how stocks move together — essential for accurate
    portfolio risk modelling.

    A portfolio of NVDA + AMD (both semiconductors, highly correlated)
    is far riskier than a portfolio of NVDA + JNJ (different sectors,
    low correlation). The covariance matrix encodes this difference.

    Annualised by multiplying daily covariance by 252 trading days.

    Args:
        log_returns: DataFrame of daily log returns

    Returns:
        Annualised covariance matrix as a DataFrame
    """
    daily_cov = log_returns.cov()
    annualised_cov = daily_cov * 252
    return annualised_cov


def compute_mean_returns(log_returns: pd.DataFrame) -> pd.Series:
    """
    Compute annualised mean daily log returns for each ticker.

    These represent the historical expected return for each holding,
    before any scenario adjustments are applied.

    Annualised by multiplying daily mean by 252 trading days.

    Args:
        log_returns: DataFrame of daily log returns

    Returns:
        Series of annualised mean returns, indexed by ticker
    """
    annualised_means = log_returns.mean() * 252
    return annualised_means


def get_portfolio_data(tickers: list[str]) -> dict:
    """
    Master function: fetch prices and compute all statistical inputs
    needed by the risk engine.

    This is the only function the router calls. It orchestrates the
    four steps above and returns everything in one dictionary.

    Args:
        tickers: List of uppercase stock ticker symbols

    Returns:
        Dictionary containing:
            - prices: raw price DataFrame
            - log_returns: daily log returns DataFrame
            - mean_returns: annualised mean returns Series
            - cov_matrix: annualised covariance matrix DataFrame
            - n_days: number of trading days in the dataset
    """
    prices = fetch_price_data(tickers)
    log_returns = compute_log_returns(prices)
    mean_returns = compute_mean_returns(log_returns)
    cov_matrix = compute_covariance_matrix(log_returns)

    return {
        "prices": prices,
        "log_returns": log_returns,
        "mean_returns": mean_returns,
        "cov_matrix": cov_matrix,
        "n_days": len(log_returns),
    }


SECTOR_NAME_MAP = {
    "Technology":             "Technology",
    "Information Technology": "Technology",
    "Healthcare":             "Health Care",
    "Health Care":            "Health Care",
    "Pharmaceuticals":        "Health Care",
    "Biotechnology":          "Health Care",
    "Drug Manufacturers":     "Health Care",
    "Medical Devices":        "Health Care",
    "Financial Services":     "Financials",
    "Financials":             "Financials",
    "Banks":                  "Financials",
    "Insurance":              "Financials",
    "Asset Management":       "Financials",
    "Consumer Cyclical":      "Consumer Discretionary",
    "Consumer Discretionary": "Consumer Discretionary",
    "Automotive":             "Consumer Discretionary",
    "Retail":                 "Consumer Discretionary",
    "Consumer Defensive":     "Consumer Staples",
    "Consumer Staples":       "Consumer Staples",
    "Grocery Stores":         "Consumer Staples",
    "Beverages":              "Consumer Staples",
    "Industrials":            "Industrials",
    "Aerospace & Defense":    "Industrials",
    "Basic Materials":        "Industrials",
    "Chemicals":              "Industrials",
    "Energy":                 "Energy",
    "Oil & Gas":              "Energy",
    "Real Estate":            "Real Estate",
    "Utilities":              "Utilities",
    "Communication Services": "Communication Services",
    "Telecommunications":     "Communication Services",
    "Media":                  "Communication Services",
}


# Sectors for widely held tickers. Yahoo's company-profile endpoint is often
# blocked from cloud hosts, so these must not depend on a network call.
_STATIC_SECTOR_TICKERS = {
    "Technology": "AAPL MSFT NVDA AVGO ORCL CRM AMD ADBE CSCO ACN IBM INTC QCOM TXN INTU NOW AMAT MU LRCX KLAC ADI PANW SNPS CDNS CRWD PLTR ANET DELL HPQ SMCI MRVL ARM TSM ASML SAP SONY SHOP SNOW",
    "Communication Services": "GOOGL GOOG META NFLX DIS CMCSA VZ T TMUS CHTR EA TTWO WBD SPOT RDDT BIDU",
    "Consumer Discretionary": "AMZN TSLA HD MCD NKE LOW SBUX BKNG TJX CMG MAR GM F ABNB ORLY AZO YUM LULU TM BABA PDD JD RIVN EBAY",
    "Consumer Staples": "WMT PG KO PEP COST PM MO MDLZ CL TGT KMB GIS KHC KR SYY STZ HSY",
    "Health Care": "JNJ LLY UNH PFE MRK ABBV TMO ABT DHR BMY AMGN MDT GILD CVS ISRG VRTX REGN SYK BSX CI ELV ZTS MRNA NVO AZN NVS",
    "Financials": "JPM BAC WFC GS MS C BLK SCHW AXP SPGI V MA PYPL COF USB PNC TFC BK CB PGR MMC ICE CME BRK-A BRK-B COIN",
    "Energy": "XOM CVX COP SLB EOG MPC PSX VLO OXY WMB KMI OKE HAL DVN BP SHEL",
    "Industrials": "CAT BA HON UNP GE RTX LMT DE UPS FDX MMM NOC GD ETN EMR ITW CSX NSC WM UBER LIN APD SHW FCX NEM NUE DOW",
    "Utilities": "NEE DUK SO D AEP EXC SRE XEL ED PEG CEG",
    "Real Estate": "PLD AMT EQIX CCI PSA O SPG WELL DLR",
}
STATIC_SECTORS = {
    ticker: sector
    for sector, tickers in _STATIC_SECTOR_TICKERS.items()
    for ticker in tickers.split()
}

# Successful lookups only. A failed lookup must be retried next time.
_sector_cache: dict[str, str] = {}


def _sector_from_info(ticker: str) -> str | None:
    return yf.Ticker(ticker).info.get("sector")


def _sector_from_search(ticker: str) -> str | None:
    for quote in yf.Search(ticker, max_results=5, news_count=0).quotes:
        if quote.get("symbol") == ticker:
            return quote.get("sector")
    return None


def get_sector_for_ticker(ticker: str) -> str:
    """
    Look up the GICS sector for a ticker.

    Order: built-in table, then Yahoo's profile endpoint, then Yahoo's
    search endpoint. Yahoo names like 'Healthcare' are normalised to the
    SECTOR_EXPOSURE_MAP keys.

    Returns 'Unknown' for ETFs, unrecognised sectors or failed lookups.
    """
    if ticker in STATIC_SECTORS:
        return STATIC_SECTORS[ticker]
    if ticker in _sector_cache:
        return _sector_cache[ticker]

    for lookup in (_sector_from_info, _sector_from_search):
        try:
            sector = SECTOR_NAME_MAP.get(lookup(ticker))
        except Exception as e:
            print(f"[data_fetcher] {lookup.__name__}({ticker}) failed: {e}")
            continue
        if sector:
            _sector_cache[ticker] = sector
            return sector

    return "Unknown"
