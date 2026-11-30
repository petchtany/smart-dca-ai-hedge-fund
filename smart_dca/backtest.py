"""Historical Smart DCA vs Fixed DCA backtester (point-in-time 3-tier limit ladder, TWRR MaxDD, XIRR, fees & cash yield)."""

from __future__ import annotations

from datetime import date
import logging
import math
from typing import Any

import numpy as np
import pandas as pd

from .market_data import (
    _batch_download_ohlcv,
    compute_atr,
    compute_support_tiers,
    compute_technical_dip_score,
    compute_wilder_rsi,
    get_dca_allocation_profile,
)

logger = logging.getLogger(__name__)

DEFAULT_FEE_BPS = 10.0             # 0.10% brokerage + spread per trade
DEFAULT_CASH_ANNUAL_YIELD = 0.03   # 3.0% annual yield on idle dry-powder cash (T-bill / MMF)
DEFAULT_MAX_RESERVE_MONTHS = 2.0   # Cap Dip Reserve at 2 months of budget to prevent bull-market Cash Drag


def _compute_max_drawdown(nav_series: list[float]) -> float:
    """Compute peak-to-trough max drawdown (%) on a unitized NAV series."""
    if not nav_series:
        return 0.0
    arr = np.asarray(nav_series, dtype=float)
    peaks = np.maximum.accumulate(arr)
    valid = peaks > 0
    if not np.any(valid):
        return 0.0
    dd = ((arr[valid] - peaks[valid]) / peaks[valid]) * 100.0
    return float(np.min(dd))


def compute_xirr(cashflows: list[tuple[date, float]]) -> float | None:
    """Compute annualized Money-Weighted Return (XIRR, as percentage) via bracketed bisection."""
    if len(cashflows) < 2:
        return None
    has_neg = any(cf < 0 for _, cf in cashflows)
    has_pos = any(cf > 0 for _, cf in cashflows)
    if not (has_neg and has_pos):
        return None

    sorted_cf = sorted(cashflows, key=lambda x: x[0])
    d0 = sorted_cf[0][0]
    total_days = (sorted_cf[-1][0] - d0).days
    if total_days <= 0:
        return None

    times = [(d - d0).days / 365.0 for d, _ in sorted_cf]
    amounts = [cf for _, cf in sorted_cf]

    def _npv(rate: float) -> float:
        base = 1.0 + rate
        if base <= 0.0:
            return float("inf")
        total = 0.0
        for cf, t in zip(amounts, times):
            total += cf / (base ** t)
        return total

    lo = -0.999
    hi = 5.0
    f_lo = _npv(lo)
    f_hi = _npv(hi)

    # Expand upper bracket if extreme multi-bagger return exceeds 500%/yr
    while f_lo * f_hi > 0 and hi < 1000.0:
        hi *= 2.0
        f_hi = _npv(hi)

    if f_lo * f_hi > 0:
        return None

    for _ in range(80):
        mid = (lo + hi) / 2.0
        f_mid = _npv(mid)
        if abs(f_mid) < 1e-9 or (hi - lo) < 1e-9:
            return round(mid * 100.0, 2)
        if f_lo * f_mid <= 0:
            hi = mid
            f_hi = f_mid
        else:
            lo = mid
            f_lo = f_mid
    return round(((lo + hi) / 2.0) * 100.0, 2)


def _to_date(idx: Any) -> date:
    if hasattr(idx, "date"):
        return idx.date()
    return pd.Timestamp(idx).date()


def backtest_ticker_dca(
    ticker: str,
    df: pd.DataFrame,
    monthly_budget: float = 1000.0,
    fee_bps: float = DEFAULT_FEE_BPS,
    cash_annual_yield: float = DEFAULT_CASH_ANNUAL_YIELD,
    max_reserve_months: float = DEFAULT_MAX_RESERVE_MONTHS,
    macro_regimes: dict[date, str] | None = None,
    include_cashflows: bool = False,
) -> dict[str, Any] | None:
    """Simulate Fixed DCA vs Core Smart DCA (Capped Dip Reserve + ATR 3-tier limit ladder) strictly point-in-time.

    - Invests Core DCA each month and caps idle Dip Reserve (`max_reserve_months`) to eliminate Cash Drag.
    - Uses Wilder RSI, ATR-scaled 3-tier support ladder, and optional historical Macro Regime sizing.
    - Computes Time-Weighted Max Drawdown (unitized NAV), annualized XIRR, trading fees, and idle cash yield.
    """
    if df is None or df.empty or len(df) < 120:
        return None

    df = df.copy().sort_index()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["EMA100"] = df["Close"].ewm(span=100, adjust=False).mean()
    df["EMA200"] = df["Close"].ewm(span=200, adjust=False).mean()
    df["High252"] = df["High"].rolling(252, min_periods=60).max()
    df["Low252"] = df["Low"].rolling(252, min_periods=60).min()
    df["Low60"] = df["Low"].rolling(60, min_periods=20).min()
    sma20 = df["Close"].rolling(20).mean()
    std20 = df["Close"].rolling(20).std()
    df["BB_Lower"] = sma20 - 2.0 * std20
    df["RSI"] = compute_wilder_rsi(df["Close"], period=14)
    df["ATR"] = compute_atr(df, period=14)

    # Start simulation after 60 trading days warm-up
    sim_df = df.iloc[60:].copy()
    if len(sim_df) < 40:
        return None

    fee_rate = max(0.0, float(fee_bps)) / 10000.0
    daily_cash_factor = 1.0 + max(0.0, float(cash_annual_yield)) / 252.0
    reserve_cap = max(0.0, float(max_reserve_months)) * monthly_budget

    fixed_shares = 0.0
    fixed_invested = 0.0
    fixed_units = 0.0
    fixed_nav: list[float] = []
    fixed_cashflows: list[tuple[date, float]] = []

    smart_shares = 0.0
    smart_cash = 0.0
    smart_contributed = 0.0
    smart_units = 0.0
    smart_nav: list[float] = []
    smart_cashflows: list[tuple[date, float]] = []
    smart_cash_interest = 0.0

    # Active monthly limit orders: list of [limit_price, planned_budget]
    active_limits: list[list[float]] = []
    last_month: tuple[int, int] | None = None
    dip_deployments = 0
    days_since_reserve_dip = 999

    for idx, row in sim_df.iterrows():
        dt = _to_date(idx)
        open_px = float(row["Open"]) if not math.isnan(float(row["Open"])) else float(row["Close"])
        low_px = float(row["Low"]) if not math.isnan(float(row["Low"])) else float(row["Close"])
        close = float(row["Close"])
        if close <= 0:
            continue

        ema50 = float(row["EMA50"])
        ema100 = float(row["EMA100"])
        ema200 = float(row["EMA200"])
        high252 = float(row["High252"]) if not math.isnan(float(row["High252"])) else close
        low252 = float(row["Low252"]) if not math.isnan(float(row["Low252"])) else close
        low60 = float(row["Low60"]) if not math.isnan(float(row["Low60"])) else close
        bb_lower = float(row["BB_Lower"]) if not math.isnan(float(row["BB_Lower"])) else close * 0.96
        rsi = float(row["RSI"]) if not math.isnan(float(row["RSI"])) else 50.0
        atr_val = float(row["ATR"]) if not math.isnan(float(row["ATR"])) else close * 0.025
        drawdown_pct = ((close - high252) / high252) * 100.0 if high252 > 0 else 0.0
        macro_reg = macro_regimes.get(dt) if macro_regimes else None
        days_since_reserve_dip += 1

        # Accrue daily yield on idle Smart DCA cash pool
        if smart_cash > 0 and daily_cash_factor > 1.0:
            interest = smart_cash * (daily_cash_factor - 1.0)
            smart_cash += interest
            smart_cash_interest += interest

        ym = (dt.year, dt.month)
        if ym != last_month:
            last_month = ym

            # --- Fixed DCA: issue units at pre-inflow NAV, then buy 100% at Close ---
            if fixed_units > 0:
                f_nav_pre = (fixed_shares * close) / fixed_units
                fixed_units += monthly_budget / f_nav_pre if f_nav_pre > 0 else monthly_budget
            else:
                fixed_units = monthly_budget
            fixed_net = monthly_budget * (1.0 - fee_rate)
            fixed_shares += fixed_net / close
            fixed_invested += monthly_budget
            fixed_cashflows.append((dt, -monthly_budget))

            # --- Smart DCA: issue units at pre-inflow NAV, add monthly budget to cash pool ---
            if smart_units > 0:
                s_nav_pre = (smart_shares * close + smart_cash) / smart_units
                smart_units += monthly_budget / s_nav_pre if s_nav_pre > 0 else monthly_budget
            else:
                smart_units = monthly_budget
            smart_cash += monthly_budget
            smart_contributed += monthly_budget
            smart_cashflows.append((dt, -monthly_budget))

            # Shared technical Dip Score & ATR-adaptive 3-tier support ladder (strictly point-in-time)
            raw_score = compute_technical_dip_score(drawdown_pct, rsi, close, ema200)
            tech_score = max(10, min(99, int(round(raw_score))))
            mult, (p_now, p_t1, p_t2, p_t3) = get_dca_allocation_profile(
                tech_score,
                macro_regime=macro_reg,
            )

            tiers = compute_support_tiers(
                close=close,
                high_52w=high252,
                low_52w=low252,
                low_60d=low60,
                ema50=ema50,
                ema100=ema100,
                ema200=ema200,
                bb_lower=bb_lower,
                vp_node_1=None,
                atr=atr_val,
            )

            month_alloc = min(smart_cash, monthly_budget * mult)
            core_buy = month_alloc * p_now
            planned_limits = month_alloc * (p_t1 + p_t2 + p_t3)

            # Capped Dip Reserve Sweep: if cash after this month's plan exceeds cap, sweep excess into Core Buy
            projected_reserve = smart_cash - core_buy - planned_limits
            if projected_reserve > reserve_cap:
                core_buy += (projected_reserve - reserve_cap)

            # 1. Core Market Buy slice at Close
            buy_now = min(smart_cash, core_buy)
            if buy_now > 0:
                smart_shares += (buy_now * (1.0 - fee_rate)) / close
                smart_cash -= buy_now

            # 2. Place ATR-scaled 3-tier Limit Orders valid for the remainder of the month
            active_limits = [
                [tiers["tier1_price"], month_alloc * p_t1],
                [tiers["tier2_price"], month_alloc * p_t2],
                [tiers["tier3_price"], month_alloc * p_t3],
            ]
        else:
            # Intra-month: check if daily Low hits any active limit tier (fill at min(Open, limit))
            if active_limits and smart_cash > 1e-6:
                remaining_limits: list[list[float]] = []
                for limit_px, planned_amt in active_limits:
                    if planned_amt > 1e-6 and low_px <= limit_px and smart_cash > 1e-6:
                        fill_px = min(open_px, limit_px)
                        if fill_px <= 0:
                            fill_px = limit_px
                        spend = min(smart_cash, planned_amt)
                        smart_shares += (spend * (1.0 - fee_rate)) / fill_px
                        smart_cash -= spend
                        dip_deployments += 1
                    else:
                        remaining_limits.append([limit_px, planned_amt])
                active_limits = remaining_limits

            # Opportunistic Dip Reserve release on severe oversold / Macro Extreme Fear
            if (
                smart_cash >= monthly_budget * 0.4
                and days_since_reserve_dip >= 10
                and (rsi <= 33.0 or (drawdown_pct <= -15.0 and close <= ema200) or macro_reg == "EXTREME_FEAR")
            ):
                deploy = smart_cash * 0.45
                smart_shares += (deploy * (1.0 - fee_rate)) / close
                smart_cash -= deploy
                dip_deployments += 1
                days_since_reserve_dip = 0

        if fixed_units > 0:
            fixed_nav.append((fixed_shares * close) / fixed_units)
        if smart_units > 0:
            smart_nav.append((smart_shares * close + smart_cash) / smart_units)

    final_close = float(sim_df["Close"].iloc[-1])
    end_dt = _to_date(sim_df.index[-1])
    fixed_final = fixed_shares * final_close
    smart_final = smart_shares * final_close + smart_cash

    fixed_ret = ((fixed_final - fixed_invested) / fixed_invested * 100.0) if fixed_invested > 0 else 0.0
    smart_ret = ((smart_final - smart_contributed) / smart_contributed * 100.0) if smart_contributed > 0 else 0.0
    fixed_avg_cost = (fixed_invested / fixed_shares) if fixed_shares > 0 else 0.0
    smart_spent = smart_contributed + smart_cash_interest - smart_cash
    smart_avg_cost = (smart_spent / smart_shares) if smart_shares > 0 else 0.0

    fixed_xirr = compute_xirr(fixed_cashflows + [(end_dt, fixed_final)])
    smart_xirr = compute_xirr(smart_cashflows + [(end_dt, smart_final)])
    xirr_alpha = (
        round(smart_xirr - fixed_xirr, 2)
        if (fixed_xirr is not None and smart_xirr is not None)
        else None
    )

    result: dict[str, Any] = {
        "ticker": ticker,
        "start_date": sim_df.index[0].strftime("%Y-%m-%d"),
        "end_date": sim_df.index[-1].strftime("%Y-%m-%d"),
        "months": int(round(fixed_invested / monthly_budget)),
        "total_contributed": round(fixed_invested, 2),
        "fixed_final_value": round(fixed_final, 2),
        "fixed_return_pct": round(fixed_ret, 2),
        "fixed_xirr_pct": fixed_xirr,
        "fixed_avg_cost": round(fixed_avg_cost, 2),
        "fixed_max_dd_pct": round(_compute_max_drawdown(fixed_nav), 2),
        "smart_final_value": round(smart_final, 2),
        "smart_return_pct": round(smart_ret, 2),
        "smart_xirr_pct": smart_xirr,
        "smart_avg_cost": round(smart_avg_cost, 2),
        "smart_cash_remaining": round(smart_cash, 2),
        "smart_max_dd_pct": round(_compute_max_drawdown(smart_nav), 2),
        "alpha_pct": round(smart_ret - fixed_ret, 2),
        "xirr_alpha_pct": xirr_alpha,
        "dip_deployments": dip_deployments,
    }
    if include_cashflows:
        result["_fixed_cashflows"] = fixed_cashflows + [(end_dt, fixed_final)]
        result["_smart_cashflows"] = smart_cashflows + [(end_dt, smart_final)]
    return result


def backtest_portfolio_cross_sectional(
    frames: dict[str, pd.DataFrame],
    tickers: list[str],
    monthly_budget_per_ticker: float = 1000.0,
    fee_bps: float = DEFAULT_FEE_BPS,
) -> dict[str, Any] | None:
    """Simulate 100%-invested Cross-Sectional Smart DCA vs Equal-Weight Fixed DCA (zero Cash Drag).

    Each month invests 100% of the total portfolio budget, tilting capital toward high-Dip-Score,
    stabilizing stocks and away from overheated stocks while keeping every stock within [0.4x, 2.5x] equal weight.
    """
    prepared: dict[str, pd.DataFrame] = {}
    for tkr in tickers:
        df = frames.get(tkr)
        if df is None or df.empty or len(df) < 120:
            continue
        d = df.copy().sort_index()
        d.index = pd.to_datetime(d.index).tz_localize(None).normalize()
        d = d[~d.index.duplicated(keep="last")]
        d["EMA20"] = d["Close"].ewm(span=20, adjust=False).mean()
        d["EMA50"] = d["Close"].ewm(span=50, adjust=False).mean()
        d["EMA200"] = d["Close"].ewm(span=200, adjust=False).mean()
        d["High252"] = d["High"].rolling(252, min_periods=60).max()
        d["MinClose10"] = d["Close"].rolling(10, min_periods=5).min()
        d["RSI"] = compute_wilder_rsi(d["Close"], period=14)
        d["RSI_5d_min"] = d["RSI"].rolling(6, min_periods=2).min()
        d["Ret3d"] = d["Close"].pct_change(3) * 100.0
        sim = d.iloc[60:]
        if len(sim) >= 40:
            prepared[tkr] = sim

    valid_tickers = list(prepared.keys())
    if len(valid_tickers) < 2:
        return None

    all_dates = sorted({dt for df in prepared.values() for dt in df.index})
    if len(all_dates) < 40:
        return None

    fee_rate = max(0.0, float(fee_bps)) / 10000.0
    eq_shares = {t: 0.0 for t in valid_tickers}
    cs_shares = {t: 0.0 for t in valid_tickers}
    last_close: dict[str, float] = {}

    eq_units = 0.0
    cs_units = 0.0
    eq_nav: list[float] = []
    cs_nav: list[float] = []
    cashflows: list[tuple[date, float]] = []
    total_contributed = 0.0
    last_month: tuple[int, int] | None = None
    months = 0

    for idx in all_dates:
        dt = _to_date(idx)
        for t in valid_tickers:
            df = prepared[t]
            if idx in df.index:
                c = float(df.loc[idx, "Close"])
                if not math.isnan(c) and c > 0:
                    last_close[t] = c

        active = [t for t in valid_tickers if t in last_close and last_close[t] > 0]
        if len(active) < 2:
            continue

        ym = (dt.year, dt.month)
        if ym != last_month:
            last_month = ym
            months += 1
            k = len(active)
            month_budget = monthly_budget_per_ticker * k
            total_contributed += month_budget
            cashflows.append((dt, -month_budget))

            # Pre-inflow valuation for unitized TWRR NAV
            eq_val_pre = sum(eq_shares[t] * last_close[t] for t in active)
            cs_val_pre = sum(cs_shares[t] * last_close[t] for t in active)
            if eq_units > 0 and eq_val_pre > 0:
                eq_units += month_budget / (eq_val_pre / eq_units)
            else:
                eq_units = month_budget
            if cs_units > 0 and cs_val_pre > 0:
                cs_units += month_budget / (cs_val_pre / cs_units)
            else:
                cs_units = month_budget

            # Equal-Weight Fixed DCA: 100% invested equally
            per_tkr = month_budget / k
            for t in active:
                eq_shares[t] += (per_tkr * (1.0 - fee_rate)) / last_close[t]

            # Cross-Sectional Smart DCA: 100% invested, tilted toward high Dip Score + stabilizing bases
            raw_weights: dict[str, float] = {}
            for t in active:
                df = prepared[t]
                row = df.loc[idx] if idx in df.index else df.loc[:idx].iloc[-1]
                close = last_close[t]
                ema20 = float(row["EMA20"])
                ema50 = float(row["EMA50"])
                ema200 = float(row["EMA200"])
                high252 = float(row["High252"]) if not math.isnan(float(row["High252"])) else close
                min_c10 = float(row["MinClose10"]) if not math.isnan(float(row["MinClose10"])) else close
                rsi = float(row["RSI"]) if not math.isnan(float(row["RSI"])) else 50.0
                rsi_min = float(row["RSI_5d_min"]) if not math.isnan(float(row["RSI_5d_min"])) else rsi
                ret3d = float(row["Ret3d"]) if not math.isnan(float(row["Ret3d"])) else 0.0
                dd = ((close - high252) / high252) * 100.0 if high252 > 0 else 0.0

                sc = compute_technical_dip_score(dd, rsi, close, ema200)
                if close < ema20 < ema50 and close <= min_c10 * 1.02 and rsi < 40.0 and ret3d <= -1.0:
                    sc -= 6.0  # Falling knife penalty
                elif dd <= -8.0 and (close >= ema20 or (rsi_min <= 40.0 and rsi >= rsi_min + 3.0 and close > min_c10 * 1.02)):
                    sc += 5.0  # Stabilizing base bonus
                raw_weights[t] = (max(sc - 25.0, 10.0) / 50.0) ** 1.6

            w_sum = sum(raw_weights.values()) or 1.0
            lo_cap = 0.4 / k
            hi_cap = 2.5 / k
            clamped = {t: max(lo_cap, min(hi_cap, raw_weights[t] / w_sum)) for t in active}
            c_sum = sum(clamped.values()) or 1.0
            for t in active:
                alloc = month_budget * (clamped[t] / c_sum)
                cs_shares[t] += (alloc * (1.0 - fee_rate)) / last_close[t]

        eq_val = sum(eq_shares[t] * last_close[t] for t in active)
        cs_val = sum(cs_shares[t] * last_close[t] for t in active)
        if eq_units > 0:
            eq_nav.append(eq_val / eq_units)
        if cs_units > 0:
            cs_nav.append(cs_val / cs_units)

    if total_contributed <= 0 or not eq_nav:
        return None

    end_dt = _to_date(all_dates[-1])
    eq_final = sum(eq_shares[t] * last_close.get(t, 0.0) for t in valid_tickers)
    cs_final = sum(cs_shares[t] * last_close.get(t, 0.0) for t in valid_tickers)
    eq_ret = ((eq_final - total_contributed) / total_contributed) * 100.0
    cs_ret = ((cs_final - total_contributed) / total_contributed) * 100.0
    eq_xirr = compute_xirr(cashflows + [(end_dt, eq_final)])
    cs_xirr = compute_xirr(cashflows + [(end_dt, cs_final)])
    xirr_alpha = round(cs_xirr - eq_xirr, 2) if (eq_xirr is not None and cs_xirr is not None) else None

    return {
        "tickers_count": len(valid_tickers),
        "months": months,
        "start_date": _to_date(all_dates[0]).isoformat(),
        "end_date": end_dt.isoformat(),
        "total_contributed": round(total_contributed, 2),
        "fixed_final_value": round(eq_final, 2),
        "fixed_return_pct": round(eq_ret, 2),
        "fixed_xirr_pct": eq_xirr,
        "fixed_max_dd_pct": round(_compute_max_drawdown(eq_nav), 2),
        "smart_final_value": round(cs_final, 2),
        "smart_return_pct": round(cs_ret, 2),
        "smart_xirr_pct": cs_xirr,
        "smart_max_dd_pct": round(_compute_max_drawdown(cs_nav), 2),
        "alpha_pct": round(cs_ret - eq_ret, 2),
        "xirr_alpha_pct": xirr_alpha,
        "cash_remaining": 0.0,
    }


def _build_historical_macro_regimes(bench_df: pd.DataFrame | None) -> dict[date, str]:
    """Classify point-in-time historical market regime from S&P 500 distance to EMA200."""
    if bench_df is None or bench_df.empty or len(bench_df) < 60:
        return {}
    bdf = bench_df.copy().sort_index()
    ema200 = bdf["Close"].ewm(span=200, adjust=False).mean()
    regimes: dict[date, str] = {}
    for idx, close_v, ema_v in zip(bdf.index, bdf["Close"], ema200):
        if pd.isna(close_v) or pd.isna(ema_v) or float(ema_v) <= 0:
            continue
        dist_pct = ((float(close_v) - float(ema_v)) / float(ema_v)) * 100.0
        dt = _to_date(idx)
        if dist_pct <= -3.0:
            regimes[dt] = "EXTREME_FEAR"
        elif dist_pct <= 1.5:
            regimes[dt] = "CAUTIOUS_DIP"
        elif dist_pct >= 12.0:
            regimes[dt] = "GREED_OVERHEATED"
        else:
            regimes[dt] = "NEUTRAL"
    return regimes


def run_portfolio_backtest(
    tickers: list[str],
    period: str = "3y",
    monthly_budget_per_ticker: float = 1000.0,
    fee_bps: float = DEFAULT_FEE_BPS,
    cash_annual_yield: float = DEFAULT_CASH_ANNUAL_YIELD,
    max_reserve_months: float = DEFAULT_MAX_RESERVE_MONTHS,
    benchmark_ticker: str | None = "^GSPC",
) -> dict[str, Any]:
    """Run Core Smart DCA vs Fixed DCA backtest across all tickers + optional S&P 500 benchmark."""
    download_list = list(tickers)
    if benchmark_ticker and benchmark_ticker not in download_list:
        download_list.append(benchmark_ticker)

    frames = _batch_download_ohlcv(download_list, period=period, auto_adjust=True)
    macro_regimes = _build_historical_macro_regimes(frames.get(benchmark_ticker)) if benchmark_ticker else {}

    rows: list[dict[str, Any]] = []
    agg_fixed_cf: list[tuple[date, float]] = []
    agg_smart_cf: list[tuple[date, float]] = []

    for tkr in tickers:
        df = frames.get(tkr)
        if df is None:
            continue
        res = backtest_ticker_dca(
            tkr,
            df,
            monthly_budget=monthly_budget_per_ticker,
            fee_bps=fee_bps,
            cash_annual_yield=cash_annual_yield,
            max_reserve_months=max_reserve_months,
            macro_regimes=macro_regimes,
            include_cashflows=True,
        )
        if res is not None:
            agg_fixed_cf.extend(res.pop("_fixed_cashflows", []))
            agg_smart_cf.extend(res.pop("_smart_cashflows", []))
            rows.append(res)

    benchmark_info: dict[str, Any] | None = None
    if benchmark_ticker and benchmark_ticker in frames:
        b_res = backtest_ticker_dca(
            benchmark_ticker,
            frames[benchmark_ticker],
            monthly_budget=monthly_budget_per_ticker,
            fee_bps=fee_bps,
            cash_annual_yield=cash_annual_yield,
            max_reserve_months=max_reserve_months,
        )
        if b_res is not None:
            benchmark_info = {
                "ticker": benchmark_ticker,
                "label": "S&P 500 Fixed DCA" if benchmark_ticker == "^GSPC" else f"{benchmark_ticker} Fixed DCA",
                "fixed_return_pct": b_res["fixed_return_pct"],
                "fixed_xirr_pct": b_res["fixed_xirr_pct"],
                "fixed_max_dd_pct": b_res["fixed_max_dd_pct"],
            }

    assumptions = {
        "fee_bps": fee_bps,
        "cash_annual_yield_pct": round(cash_annual_yield * 100.0, 2),
        "max_reserve_months": max_reserve_months,
        "strategy": "Core DCA + Capped Dip Reserve + ATR 3-tier ladder + Macro Regime",
    }

    if not rows:
        return {
            "period": period,
            "tickers": [],
            "summary": {},
            "benchmark": benchmark_info,
            "assumptions": assumptions,
        }

    tot_contrib = sum(r["total_contributed"] for r in rows)
    tot_fixed = sum(r["fixed_final_value"] for r in rows)
    tot_smart = sum(r["smart_final_value"] for r in rows)
    fixed_ret = ((tot_fixed - tot_contrib) / tot_contrib * 100.0) if tot_contrib > 0 else 0.0
    smart_ret = ((tot_smart - tot_contrib) / tot_contrib * 100.0) if tot_contrib > 0 else 0.0
    avg_fixed_dd = sum(r["fixed_max_dd_pct"] for r in rows) / len(rows)
    avg_smart_dd = sum(r["smart_max_dd_pct"] for r in rows) / len(rows)
    win_count = sum(1 for r in rows if r["alpha_pct"] > 0)

    port_fixed_xirr = compute_xirr(agg_fixed_cf)
    port_smart_xirr = compute_xirr(agg_smart_cf)
    port_xirr_alpha = (
        round(port_smart_xirr - port_fixed_xirr, 2)
        if (port_fixed_xirr is not None and port_smart_xirr is not None)
        else None
    )

    cross_sectional = backtest_portfolio_cross_sectional(
        frames,
        tickers,
        monthly_budget_per_ticker=monthly_budget_per_ticker,
        fee_bps=fee_bps,
    )

    return {
        "period": period,
        "monthly_budget_per_ticker": monthly_budget_per_ticker,
        "assumptions": assumptions,
        "benchmark": benchmark_info,
        "cross_sectional": cross_sectional,
        "tickers": sorted(rows, key=lambda x: x["alpha_pct"], reverse=True),
        "summary": {
            "count": len(rows),
            "total_contributed": round(tot_contrib, 2),
            "fixed_final_value": round(tot_fixed, 2),
            "fixed_return_pct": round(fixed_ret, 2),
            "fixed_xirr_pct": port_fixed_xirr,
            "smart_final_value": round(tot_smart, 2),
            "smart_return_pct": round(smart_ret, 2),
            "smart_xirr_pct": port_smart_xirr,
            "portfolio_alpha_pct": round(smart_ret - fixed_ret, 2),
            "portfolio_xirr_alpha_pct": port_xirr_alpha,
            "avg_fixed_max_dd_pct": round(avg_fixed_dd, 2),
            "avg_smart_max_dd_pct": round(avg_smart_dd, 2),
            "smart_wins": win_count,
        },
    }
