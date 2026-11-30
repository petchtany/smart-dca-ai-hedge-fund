"""Batch market data fetcher, split fundamentals/price cache, multi-currency & live FX, and technical scoring."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
import json
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any, Iterable
from urllib.parse import quote

import numpy as np
import pandas as pd
import yfinance as yf

from .config import (
    DEFAULT_FX_RATES,
    DEFAULT_FX_USD_THB,
    DEFAULT_SECTOR_FORWARD_PE,
    DEFAULT_TICKERS,
    PAPER_DIR,
    SECTOR_FORWARD_PE_BENCHMARKS,
    detect_currency,
)
from .storage import SmartDCAStore, get_store

logger = logging.getLogger(__name__)


def _read_text_safe(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "cp1252", "cp874"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _clean_num(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return None if (math.isnan(f) or math.isinf(f)) else f
    except (ValueError, TypeError):
        return None


def get_fx_rate_to_usd(
    currency: str,
    force_refresh: bool = False,
    store: SmartDCAStore | None = None,
) -> float | None:
    """Fetch live exchange rate (units of `currency` per 1 USD) with 1h SQLite cache."""
    code = (currency or "USD").upper().strip()
    if code == "USD":
        return 1.0

    st = store or get_store()
    pair = f"USD{code}"
    lo, hi = (20.0, 50.0) if code == "THB" else (0.05, 50000.0)

    if not force_refresh:
        cached = st.get_fx_rate(pair)
        if cached and lo <= cached <= hi:
            return round(cached, 4 if code != "THB" else 2)

    yahoo_symbol = f"{code}=X"
    try:
        df = yf.Ticker(yahoo_symbol).history(period="5d", interval="1d")
        if df is None or df.empty:
            df = _fetch_chart_direct(yahoo_symbol, period="5d")
        if df is not None and not df.empty:
            val = _clean_num(df["Close"].iloc[-1])
            if val and lo <= val <= hi:
                st.set_fx_rate(pair, val)
                return round(val, 4 if code != "THB" else 2)
    except Exception as exc:
        logger.warning("FX rate fetch failed for %s (%s): %s", pair, yahoo_symbol, exc)

    # Prefer the last known good live rate (any age) over hardcoded defaults that go stale
    stale = st.get_fx_rate(pair, max_age_sec=-1)
    if stale and lo <= stale <= hi:
        logger.warning("Using last known FX rate for %s: %s (live fetch unavailable)", pair, stale)
        return round(stale, 4 if code != "THB" else 2)

    fallback = DEFAULT_FX_RATES.get(code)
    if fallback is not None:
        logger.warning("Using hardcoded fallback FX rate for %s: %s (may be outdated)", pair, fallback)
        return fallback
    return None


def get_fx_rates(
    currencies: Iterable[str],
    force_refresh: bool = False,
    store: SmartDCAStore | None = None,
) -> dict[str, float]:
    """Fetch currency-per-1-USD rates for all requested currencies."""
    st = store or get_store()
    codes = sorted({(c or "USD").upper().strip() for c in currencies if c} | {"USD", "THB"})
    rates: dict[str, float] = {"USD": 1.0}
    for code in codes:
        if code == "USD":
            continue
        rate = get_fx_rate_to_usd(code, force_refresh=force_refresh, store=st)
        if rate is not None and rate > 0:
            rates[code] = rate
    if "THB" not in rates:
        rates["THB"] = DEFAULT_FX_USD_THB
    return rates


def get_usd_thb_rate(force_refresh: bool = False, store: SmartDCAStore | None = None) -> float:
    """Fetch live USD/THB exchange rate via Yahoo Finance (THB=X) with 1h SQLite cache."""
    rate = get_fx_rate_to_usd("THB", force_refresh=force_refresh, store=store)
    return round(rate, 2) if rate is not None else DEFAULT_FX_USD_THB


def fetch_fx_timing_zone(force_refresh: bool = False, store: SmartDCAStore | None = None) -> dict[str, Any]:
    """Analyze USD/THB against its 1-year EMA200 & 52W range to guide THB->USD currency timing."""
    st = store or get_store()
    if not force_refresh:
        cached = st.get_price_analysis("__FX_TIMING_USDTHB__", max_age_sec=3600)
        if cached is not None:
            return cached

    frames = _batch_download_ohlcv(["THB=X"], period="1y")
    df = frames.get("THB=X")
    if df is None or df.empty or len(df) < 30:
        cur_rate = get_usd_thb_rate(force_refresh=False, store=st)
        return {
            "rate": cur_rate,
            "ema200": None,
            "dist_ema200_pct": None,
            "low_52w": None,
            "high_52w": None,
            "pos_52w_pct": None,
            "zone": "THB_NEUTRAL",
            "label": f"⚖️ USD/THB ฿{cur_rate:.2f} (กรอบปกติ)",
            "advice": "แลกเงินทยอยตามรอบ DCA ปกติ",
            "color": "#38bdf8",
        }

    close_s = df["Close"].dropna()
    cur_rate = round(float(close_s.iloc[-1]), 2)
    ema200 = round(float(close_s.ewm(span=200, adjust=False).mean().iloc[-1]), 2)
    low_52w = round(float(close_s.min()), 2)
    high_52w = round(float(close_s.max()), 2)
    dist_pct = round(((cur_rate - ema200) / ema200) * 100.0, 2) if ema200 > 0 else 0.0
    rng = max(high_52w - low_52w, 0.01)
    pos_pct = round(max(0.0, min(100.0, ((cur_rate - low_52w) / rng) * 100.0)), 1)

    if dist_pct <= -2.0 or pos_pct <= 25.0:
        zone = "THB_STRONG"
        label = f"💵 บาทแข็ง (฿{cur_rate:.2f} vs EMA200 ฿{ema200:.2f})"
        advice = "ดอลลาร์ถูกกว่าค่าเฉลี่ย 1 ปี — จังหวะดีแลก USD / เพิ่มสัดส่วนหุ้นสหรัฐฯ"
        color = "#22c55e"
    elif dist_pct >= 2.5 or pos_pct >= 75.0:
        zone = "THB_WEAK"
        label = f"⚠️ บาทอ่อน (฿{cur_rate:.2f} vs EMA200 ฿{ema200:.2f})"
        advice = "ดอลลาร์แพงกว่าค่าเฉลี่ย 1 ปี — ชะลอแลกเงินก้อนใหญ่หรือเน้นหุ้นไทยบางส่วน"
        color = "#f59e0b"
    else:
        zone = "THB_NEUTRAL"
        label = f"⚖️ ค่าเงินปกติ (฿{cur_rate:.2f} vs EMA200 ฿{ema200:.2f})"
        advice = "USD/THB อยู่ในกรอบกลางรอบ 1 ปี — แลกเงินตามวินัย DCA ปกติ"
        color = "#38bdf8"

    info = {
        "rate": cur_rate,
        "ema200": ema200,
        "dist_ema200_pct": dist_pct,
        "low_52w": low_52w,
        "high_52w": high_52w,
        "pos_52w_pct": pos_pct,
        "zone": zone,
        "label": label,
        "advice": advice,
        "color": color,
    }
    st.set_price_analysis("__FX_TIMING_USDTHB__", info)
    return info


def fetch_macro_radar(force_refresh: bool = False, store: SmartDCAStore | None = None) -> dict[str, Any]:
    """Fetch global macro indicators (^VIX, ^TNX 10Y yield, ^GSPC vs EMA200) via crumb-free chart API."""
    st = store or get_store()
    if not force_refresh:
        cached = st.get_price_analysis("__MACRO_RADAR__")
        if cached is not None:
            return cached

    frames = _batch_download_ohlcv(["^VIX", "^TNX", "^GSPC"], period="1y")

    vix = None
    vix_chg = None
    if "^VIX" in frames and not frames["^VIX"].empty:
        vdf = frames["^VIX"]
        vix = round(float(vdf["Close"].iloc[-1]), 2)
        if len(vdf) >= 2:
            prev = float(vdf["Close"].iloc[-2])
            if prev > 0:
                vix_chg = round(((vix - prev) / prev) * 100.0, 1)

    us10y = None
    if "^TNX" in frames and not frames["^TNX"].empty:
        us10y = round(float(frames["^TNX"]["Close"].iloc[-1]), 2)

    sp500 = None
    sp500_ema200 = None
    sp500_dist_ema200 = None
    sp500_dd = None
    if "^GSPC" in frames and len(frames["^GSPC"]) >= 30:
        sdf = frames["^GSPC"].copy()
        sdf["EMA200"] = sdf["Close"].ewm(span=200, adjust=False).mean()
        sp500 = round(float(sdf["Close"].iloc[-1]), 2)
        sp500_ema200 = round(float(sdf["EMA200"].iloc[-1]), 2)
        if sp500_ema200 > 0:
            sp500_dist_ema200 = round(((sp500 - sp500_ema200) / sp500_ema200) * 100.0, 1)
        high_52w = float(sdf["High"].max())
        if high_52w > 0:
            sp500_dd = round(((sp500 - high_52w) / high_52w) * 100.0, 1)

    # Classify Market Regime for Smart DCA
    if (vix is not None and vix >= 25.0) or (sp500_dist_ema200 is not None and sp500_dist_ema200 <= -3.0):
        regime = "EXTREME_FEAR"
        regime_label = "🔥 ตลาดกลัวหนัก (Fear / Panic)"
        regime_advice = "จังหวะทองของสาย Smart DCA! เพิ่มงบช้อนหุ้นคุณภาพดีที่ลงมาชนแนวรับ"
        regime_color = "#22c55e"
    elif (vix is not None and vix >= 18.0) or (sp500_dist_ema200 is not None and sp500_dist_ema200 <= 1.5):
        regime = "CAUTIOUS_DIP"
        regime_label = "🎯 ตลาดเริ่มย่อ (Cautious Dip)"
        regime_advice = "ทยอยสะสมตามบันได ไม้ 1–2 เน้นหุ้นที่ Dip Score สูงและงบโตแกร่ง"
        regime_color = "#38bdf8"
    elif (vix is not None and vix < 14.0) and (sp500_dist_ema200 is not None and sp500_dist_ema200 >= 10.0):
        regime = "GREED_OVERHEATED"
        regime_label = "⚠️ ตลาดร้อนแรง (Greed / Overheated)"
        regime_advice = "อย่ารีบไล่ราคา ออมตามวินัยขั้นต่ำและเก็บเงินสดสำรองไว้รอจังหวะย่อ"
        regime_color = "#f59e0b"
    else:
        regime = "NEUTRAL"
        regime_label = "⚖️ ตลาดปกติ (Neutral)"
        regime_advice = "ออม DCA ตามแผนปกติ และตั้ง Limit Order ดักรับตามแนวรับแต่ละตัว"
        regime_color = "#60a5fa"

    macro = {
        "vix": vix,
        "vix_chg_pct": vix_chg,
        "us10y": us10y,
        "sp500": sp500,
        "sp500_ema200": sp500_ema200,
        "sp500_dist_ema200_pct": sp500_dist_ema200,
        "sp500_drawdown_pct": sp500_dd,
        "regime": regime,
        "regime_label": regime_label,
        "regime_advice": regime_advice,
        "regime_color": regime_color,
    }
    st.set_price_analysis("__MACRO_RADAR__", macro)
    return macro


def load_latest_fund_signals(
    store: SmartDCAStore | None = None,
) -> tuple[str | None, list[str], dict[str, float], dict[str, list[dict]]]:
    """Load latest AI Hedge Fund signals & universe merged with SQLite watchlist."""
    import yaml

    st = store or get_store()
    merged_weights: dict[str, float] = {}
    signals_by_ticker: dict[str, list[dict]] = {}
    all_tickers: list[str] = []
    latest_fund_name: str | None = None

    if PAPER_DIR.is_dir():
        files: list[tuple[float, str, Path]] = []
        fund_yamls: list[tuple[float, str, Path]] = []
        for fund_dir in PAPER_DIR.iterdir():
            if not fund_dir.is_dir():
                continue
            fy = fund_dir / "fund.yaml"
            if fy.is_file():
                fund_yamls.append((fy.stat().st_mtime, fund_dir.name, fy))
            ledger_dir = fund_dir / "ledger"
            if ledger_dir.is_dir():
                for f in ledger_dir.glob("*.json"):
                    files.append((f.stat().st_mtime, fund_dir.name, f))

        files.sort(key=lambda x: x[0])
        fund_yamls.sort(key=lambda x: x[0])

        for _, f_name, fy_path in fund_yamls:
            try:
                ydata = yaml.safe_load(_read_text_safe(fy_path)) or {}
                for tkr in ydata.get("universe") or []:
                    if tkr not in all_tickers:
                        all_tickers.append(tkr)
                latest_fund_name = f_name
            except Exception:
                continue

        for _, f_name, f_path in files:
            try:
                data = json.loads(_read_text_safe(f_path))
                for tkr in data.get("universe") or []:
                    if tkr not in all_tickers:
                        all_tickers.append(tkr)
                decision = data.get("decision") or {}
                w = decision.get("final_weights") or {}
                if w:
                    merged_weights.update(w)
                    latest_fund_name = f_name
                for strat in decision.get("strategies") or []:
                    for sig in strat.get("signals") or []:
                        tkr = sig.get("ticker")
                        if tkr and sig.get("reasoning"):
                            signals_by_ticker.setdefault(tkr, [])
                            existing = [
                                s for s in signals_by_ticker[tkr] if s.get("model_name") != sig.get("model_name")
                            ]
                            existing.append(sig)
                            signals_by_ticker[tkr] = existing
            except Exception:
                continue

    if not all_tickers:
        all_tickers = list(DEFAULT_TICKERS)

    wl = st.load_watchlist()
    for tkr in wl["added"]:
        if tkr not in all_tickers:
            all_tickers.append(tkr)
    removed_set = set(wl["removed"])
    all_tickers = [t for t in all_tickers if t not in removed_set]

    return latest_fund_name, (all_tickers or list(DEFAULT_TICKERS)), merged_weights, signals_by_ticker


def compute_volume_profile_supports(df: pd.DataFrame, close: float, bins: int = 24) -> list[float]:
    low_min = float(df["Low"].min())
    high_max = float(df["High"].max())
    if high_max <= low_min:
        return []
    edges = np.linspace(low_min, high_max, bins + 1)
    typical_price = (df["High"] + df["Low"] + df["Close"]) / 3.0
    vol = df["Volume"].fillna(0).values
    tp = typical_price.values

    bin_vols = np.zeros(bins)
    for i in range(bins):
        mask = (tp >= edges[i]) & (tp < edges[i + 1])
        bin_vols[i] = vol[mask].sum()

    centers = (edges[:-1] + edges[1:]) / 2.0
    below_indices = [i for i in range(bins) if centers[i] < close * 0.99]
    below_indices.sort(key=lambda idx: bin_vols[idx], reverse=True)
    return [float(centers[i]) for i in below_indices[:3]]


def _extract_next_earnings_date(t: yf.Ticker, info: dict[str, Any]) -> tuple[str | None, int | None]:
    """Extract upcoming earnings date (YYYY-MM-DD) and days remaining from yfinance."""
    today = date.today()
    candidates: list[date] = []

    try:
        cal = t.calendar
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)):
                for item in ed:
                    if hasattr(item, "date"):
                        candidates.append(item.date())
                    elif isinstance(item, date):
                        candidates.append(item)
            elif hasattr(ed, "date"):
                candidates.append(ed.date())
            elif isinstance(ed, date):
                candidates.append(ed)
    except Exception:
        pass

    if not candidates:
        ts = info.get("earningsTimestamp") or info.get("earningsTimestampStart")
        if ts:
            try:
                candidates.append(datetime.fromtimestamp(float(ts)).date())
            except Exception:
                pass

    future = sorted(d for d in candidates if d >= today)
    if future:
        nxt = future[0]
        return nxt.isoformat(), (nxt - today).days
    return None, None


def _extract_quarterly_trend_and_dilution(t: yf.Ticker) -> tuple[list[dict[str, Any]], float | None]:
    """Extract last 4 quarters Revenue/Net Income/Margin AND share count change % (buyback vs SBC dilution)."""
    rows: list[dict[str, Any]] = []
    dilution_pct: float | None = None
    try:
        stmt = t.quarterly_income_stmt
        if stmt is None or stmt.empty:
            return rows, None

        rev_row = None
        for key in ("Total Revenue", "Operating Revenue", "Revenue"):
            if key in stmt.index:
                rev_row = stmt.loc[key]
                break

        ni_row = None
        for key in ("Net Income", "Net Income Common Stockholders", "Net Income Continuous Operations"):
            if key in stmt.index:
                ni_row = stmt.loc[key]
                break

        shares_row = None
        for key in ("Diluted Average Shares", "Basic Average Shares"):
            if key in stmt.index:
                shares_row = stmt.loc[key]
                break

        cols = list(stmt.columns)[:4]
        share_vals: list[float] = []
        for col in reversed(cols):  # oldest -> newest
            q_label = col.strftime("%Y-%m-%d") if hasattr(col, "strftime") else str(col)[:10]
            rev = _clean_num(rev_row[col]) if rev_row is not None and col in rev_row.index else None
            ni = _clean_num(ni_row[col]) if ni_row is not None and col in ni_row.index else None
            margin = round((ni / rev) * 100.0, 1) if (rev and rev > 0 and ni is not None) else None
            if rev is not None or ni is not None:
                rows.append({"date": q_label, "revenue": rev, "net_income": ni, "net_margin_pct": margin})
            if shares_row is not None and col in shares_row.index:
                sv = _clean_num(shares_row[col])
                if sv and sv > 0:
                    share_vals.append(sv)

        if len(share_vals) >= 2 and share_vals[0] > 0:
            # Annualize if fewer than 4 quarters available
            raw_chg = (share_vals[-1] - share_vals[0]) / share_vals[0]
            span_q = max(1, len(share_vals) - 1)
            annualized = ((1.0 + raw_chg) ** (4.0 / span_q) - 1.0) * 100.0
            if -40.0 <= annualized <= 100.0:
                dilution_pct = round(annualized, 2)
    except Exception:
        pass
    return rows, dilution_pct


def _extract_quarterly_trend(t: yf.Ticker) -> list[dict[str, Any]]:
    rows, _ = _extract_quarterly_trend_and_dilution(t)
    return rows


def _normalize_dividend_yield(info: dict[str, Any]) -> float | None:
    """Return dividend yield as a decimal ratio (e.g. 0.065 for 6.5%), normalizing yfinance unit quirks."""
    trailing = _clean_num(info.get("trailingAnnualDividendYield"))
    if trailing is not None and 0.0 <= trailing <= 0.30:
        return round(trailing, 4)
    raw = _clean_num(info.get("dividendYield"))
    if raw is None or raw < 0:
        return None
    if raw > 0.30:
        raw = raw / 100.0
    return round(raw, 4) if raw <= 0.30 else None


def _extract_eps_surprises(t: yf.Ticker) -> list[dict[str, Any]]:
    """Extract last 4 quarters EPS Actual vs Estimate and Surprise %."""
    items: list[dict[str, Any]] = []
    try:
        eh = t.earnings_history
        if eh is None or eh.empty:
            return items
        for idx, row in eh.tail(4).iterrows():
            q_str = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
            est = _clean_num(row.get("epsEstimate"))
            act = _clean_num(row.get("epsActual"))
            surp = _clean_num(row.get("surprisePercent"))
            if surp is not None and abs(surp) <= 5.0:
                surp = round(surp * 100.0, 1)
            elif surp is not None:
                surp = round(surp, 1)
            if est is not None or act is not None:
                beat = (act >= est) if (act is not None and est is not None) else None
                items.append({"date": q_str, "estimate": est, "actual": act, "surprise_pct": surp, "beat": beat})
    except Exception:
        pass
    return items


_CRUMB_LOCK = threading.Lock()
_CRUMB_BLOCKED_UNTIL: float = 0.0
_CRUMB_CONSECUTIVE_EMPTY: int = 0
_CRUMB_EMPTY_THRESHOLD = 2


def _reset_crumb_breaker() -> None:
    """Reset the Yahoo crumb circuit breaker state (used in tests and recovery)."""
    global _CRUMB_BLOCKED_UNTIL, _CRUMB_CONSECUTIVE_EMPTY
    with _CRUMB_LOCK:
        _CRUMB_BLOCKED_UNTIL = 0.0
        _CRUMB_CONSECUTIVE_EMPTY = 0


def _is_crumb_rate_limit_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if status in (401, 429):
        return True
    msg = str(exc).lower()
    return any(tok in msg for tok in ("429", "401", "too many requests", "unauthorized", "invalid crumb", "crumb"))


def _empty_fundamentals_fallback(ticker: str) -> dict[str, Any]:
    cur_code, cur_sym = detect_currency(ticker, None)
    return {
        "company_name": ticker,
        "sector": "Unknown",
        "currency": cur_code,
        "currency_symbol": cur_sym,
        "headlines": [],
        "quarterly_trend": [],
        "eps_surprises": [],
    }


def _fetch_fundamentals_for_ticker(
    ticker: str,
    force_refresh: bool = False,
    store: SmartDCAStore | None = None,
) -> dict[str, Any]:
    """Fetch slow Yahoo Finance `.info`, `.news`, 4Q income trend, EPS surprises, and next earnings date (24h SQLite cache)."""
    global _CRUMB_BLOCKED_UNTIL, _CRUMB_CONSECUTIVE_EMPTY

    st = store or get_store()
    if not force_refresh:
        cached = st.get_fundamentals(ticker)
        if cached is not None and "quarterly_trend" in cached:
            return cached

    # Thread-safe circuit breaker: only skip crumb calls when Yahoo recently returned 429/401
    with _CRUMB_LOCK:
        blocked = time.monotonic() < _CRUMB_BLOCKED_UNTIL
    if blocked:
        stale = st.get_fundamentals(ticker, max_age_sec=-1)
        if stale is not None:
            return stale
        return _empty_fundamentals_fallback(ticker)

    t = yf.Ticker(ticker)
    info: dict[str, Any] = {}
    crumb_error = False
    try:
        raw_info = t.info
        info = raw_info if isinstance(raw_info, dict) else {}
    except Exception as exc:
        logger.warning("Yahoo .info fetch failed for %s: %s", ticker, exc)
        crumb_error = _is_crumb_rate_limit_error(exc)

    info_has_data = bool(
        info.get("longName")
        or info.get("shortName")
        or info.get("forwardPE")
        or info.get("trailingPE")
        or info.get("targetMeanPrice")
    )

    if not info_has_data:
        with _CRUMB_LOCK:
            if crumb_error:
                _CRUMB_BLOCKED_UNTIL = time.monotonic() + 600.0
                logger.warning("Tripping Yahoo crumb circuit breaker for 10m after auth/rate-limit error on %s", ticker)
            elif not info:
                # Only trip on consecutive completely-empty dicts (avoids tripping on a single ETF/delisted ticker)
                _CRUMB_CONSECUTIVE_EMPTY += 1
                if _CRUMB_CONSECUTIVE_EMPTY >= _CRUMB_EMPTY_THRESHOLD:
                    _CRUMB_BLOCKED_UNTIL = time.monotonic() + 600.0
                    logger.warning(
                        "Tripping Yahoo crumb circuit breaker for 10m after %d consecutive empty .info responses",
                        _CRUMB_CONSECUTIVE_EMPTY,
                    )
        stale = st.get_fundamentals(ticker, max_age_sec=-1)
        if stale is not None:
            return stale
        return _empty_fundamentals_fallback(ticker)

    with _CRUMB_LOCK:
        _CRUMB_CONSECUTIVE_EMPTY = 0

    try:
        raw_news = t.news or []
    except Exception as exc:
        logger.debug("Yahoo .news fetch failed for %s: %s", ticker, exc)
        raw_news = []

    headlines: list[str] = []
    for n in raw_news[:5]:
        if isinstance(n, dict):
            content = n.get("content") if isinstance(n.get("content"), dict) else n
            title = content.get("title") or n.get("title")
            if title:
                headlines.append(str(title))

    next_earnings_date, days_to_earnings = _extract_next_earnings_date(t, info)
    quarterly_trend, share_dilution_pct = _extract_quarterly_trend_and_dilution(t)
    eps_surprises = _extract_eps_surprises(t)

    has_real_info = info_has_data or bool(quarterly_trend)
    if not has_real_info:
        # Yahoo crumb 429/401 on shared cloud IP: keep last known good fundamentals instead of wiping!
        stale = st.get_fundamentals(ticker, max_age_sec=-1)
        if stale is not None:
            return stale

    cur_code, cur_sym = detect_currency(ticker, info.get("currency"))
    fcf_val = _clean_num(info.get("freeCashflow"))
    mcap_val = _clean_num(info.get("marketCap"))
    fcf_yield_pct = round((fcf_val / mcap_val) * 100.0, 2) if (fcf_val is not None and mcap_val and mcap_val > 0) else None
    div_yield = _normalize_dividend_yield(info)
    bundle = {
        "company_name": info.get("longName") or info.get("shortName") or ticker,
        "sector": info.get("sector") or "Unknown",
        "currency": cur_code,
        "currency_symbol": cur_sym,
        "market_cap": mcap_val,
        "trailing_pe": _clean_num(info.get("trailingPE")),
        "forward_pe": _clean_num(info.get("forwardPE")),
        "peg_ratio": _clean_num(info.get("pegRatio")),
        "ev_to_ebitda": _clean_num(info.get("enterpriseToEbitda")),
        "price_to_sales": _clean_num(info.get("priceToSalesTrailing12Months")),
        "dividend_yield": div_yield,
        "payout_ratio": _clean_num(info.get("payoutRatio")),
        "roe": _clean_num(info.get("returnOnEquity")),
        "gross_margin": _clean_num(info.get("grossMargins")),
        "op_margin": _clean_num(info.get("operatingMargins")),
        "profit_margin": _clean_num(info.get("profitMargins")),
        "rev_growth": _clean_num(info.get("revenueGrowth")),
        "earn_growth": _clean_num(info.get("earningsGrowth")),
        "debt_to_eq": _clean_num(info.get("debtToEquity")),
        "fcf": fcf_val,
        "fcf_yield_pct": fcf_yield_pct,
        "share_dilution_pct": share_dilution_pct,
        "beta": _clean_num(info.get("beta")),
        "recommendation": str(info.get("recommendationKey") or "").upper(),
        "target_mean": _clean_num(info.get("targetMeanPrice")),
        "target_low": _clean_num(info.get("targetLowPrice")),
        "target_high": _clean_num(info.get("targetHighPrice")),
        "num_analysts": int(info.get("numberOfAnalystOpinions") or 0),
        "headlines": headlines,
        "next_earnings_date": next_earnings_date,
        "days_to_earnings": days_to_earnings,
        "quarterly_trend": quarterly_trend,
        "eps_surprises": eps_surprises,
    }
    if has_real_info:
        st.set_fundamentals(ticker, bundle)
    return bundle


def _fetch_chart_direct(ticker: str, period: str = "1y", auto_adjust: bool = False) -> pd.DataFrame | None:
    """Crumb-free fallback using Yahoo Finance v8 chart API (works even when crumb endpoint returns 429 on Render)."""
    try:
        import requests

        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(ticker, safe='')}"
        resp = requests.get(
            url,
            params={"range": period, "interval": "1d"},
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning("Direct chart API failed for %s: HTTP %s", ticker, resp.status_code)
            return None
        res_list = (resp.json().get("chart") or {}).get("result") or []
        if not res_list:
            return None
        r0 = res_list[0]
        timestamps = r0.get("timestamp") or []
        quote_data = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
        adj_list = (r0.get("indicators") or {}).get("adjclose") or []
        adjclose = adj_list[0].get("adjclose") if adj_list else None
        if not timestamps or not quote_data.get("close"):
            return None

        dates = pd.to_datetime(timestamps, unit="s", utc=True).tz_convert(None).normalize()
        closes = quote_data.get("close")
        opens = quote_data.get("open") or closes
        highs = quote_data.get("high") or closes
        lows = quote_data.get("low") or closes
        vols = quote_data.get("volume") or [0] * len(timestamps)

        df = pd.DataFrame(
            {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
            index=dates,
        ).dropna(subset=["Close"])

        if auto_adjust and adjclose and len(adjclose) == len(timestamps):
            adj_s = pd.Series(adjclose, index=dates).reindex(df.index)
            ratio = (adj_s / df["Close"]).replace([np.inf, -np.inf], np.nan).fillna(1.0)
            for col in ("Open", "High", "Low", "Close"):
                df[col] = df[col] * ratio

        return df if not df.empty else None
    except Exception as exc:
        logger.warning("Direct chart API error for %s: %s", ticker, exc)
        return None


def _batch_download_ohlcv(tickers: list[str], period: str = "1y", auto_adjust: bool = False) -> dict[str, pd.DataFrame]:
    """Download OHLCV for multiple tickers in a single batched yfinance call with crumb-free fallback."""
    if not tickers:
        return {}

    frames: dict[str, pd.DataFrame] = {}
    if len(tickers) == 1:
        tkr = tickers[0]
        try:
            df = yf.Ticker(tkr).history(period=period, interval="1d", auto_adjust=auto_adjust)
            if df is not None and not df.empty:
                frames[tkr] = df.dropna(subset=["Close"])
        except Exception as exc:
            logger.warning("yfinance single-ticker history failed for %s: %s", tkr, exc)
        if tkr not in frames:
            df_direct = _fetch_chart_direct(tkr, period=period, auto_adjust=auto_adjust)
            if df_direct is not None:
                frames[tkr] = df_direct
        return frames

    try:
        raw = yf.download(
            tickers=tickers,
            period=period,
            interval="1d",
            group_by="ticker",
            auto_adjust=auto_adjust,
            threads=True,
            progress=False,
        )
        if raw is not None and not raw.empty:
            if isinstance(raw.columns, pd.MultiIndex):
                top_level = set(raw.columns.get_level_values(0))
                for tkr in tickers:
                    if tkr in top_level:
                        sub = raw[tkr].dropna(subset=["Close"])
                        if not sub.empty:
                            frames[tkr] = sub
            else:
                sub = raw.dropna(subset=["Close"])
                if not sub.empty:
                    frames[tickers[0]] = sub
    except Exception:
        pass

    # Fallback for any ticker missing from the batch call (including crumb-free direct chart API)
    missing = [t for t in tickers if t not in frames]
    if missing:
        def _single(tkr: str) -> tuple[str, pd.DataFrame | None]:
            try:
                df = yf.Ticker(tkr).history(period=period, interval="1d", auto_adjust=auto_adjust)
                if df is not None and not df.empty:
                    return tkr, df.dropna(subset=["Close"])
            except Exception:
                pass
            df_direct = _fetch_chart_direct(tkr, period=period, auto_adjust=auto_adjust)
            return tkr, df_direct

        with ThreadPoolExecutor(max_workers=min(3, len(missing))) as pool:
            for tkr, df in pool.map(_single, missing):
                if df is not None:
                    frames[tkr] = df
    return frames


def compute_wilder_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Compute Wilder's smoothed RSI (matching TradingView / standard brokers)."""
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta.clip(upper=0.0))
    avg_gain = gain.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    both_zero = (avg_gain == 0.0) & (avg_loss == 0.0)
    only_gain = (avg_gain > 0.0) & (avg_loss == 0.0)
    rsi = rsi.mask(only_gain, 100.0)
    rsi = rsi.mask(both_zero, 50.0)
    return rsi


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Compute Wilder's Average True Range (ATR) to scale support tiers to each stock's volatility."""
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            (df["High"] - df["Low"]).abs(),
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()


def compute_support_tiers(
    close: float,
    high_52w: float,
    low_52w: float,
    low_60d: float,
    ema50: float,
    ema100: float,
    ema200: float,
    bb_lower: float | None = None,
    vp_node_1: float | None = None,
    atr: float | None = None,
) -> dict[str, float]:
    """Compute Fibonacci retracements and ATR-adaptive 3-tier Buy-the-Dip limit ladder (shared by live & backtest)."""
    swing_range = max(high_52w - low_52w, close * 0.05)
    fib_382 = high_52w - 0.382 * swing_range
    fib_500 = high_52w - 0.500 * swing_range
    fib_618 = high_52w - 0.618 * swing_range

    vp1 = vp_node_1 if (vp_node_1 is not None and not math.isnan(vp_node_1)) else fib_382
    bb_l = bb_lower if (bb_lower is not None and not math.isnan(bb_lower)) else close * 0.96

    # Volatility unit: 1 ATR clamped to [0.8%, 8.0%] of price (adapts automatically from low-vol PTT.BK to high-vol IONQ)
    if atr is not None and not math.isnan(atr) and atr > 0 and close > 0:
        unit = max(close * 0.008, min(close * 0.08, float(atr)))
    else:
        unit = close * 0.025

    t1_default = max(0.01, close - 1.0 * unit)
    t1_floor = max(0.01, close - 2.2 * unit)
    t1_candidates = [p for p in (bb_l, fib_382, ema50, vp1, t1_default) if t1_floor <= p <= close * 1.002]
    tier1_price = max(t1_candidates) if t1_candidates else t1_default

    t2_ceiling = max(0.01, tier1_price - 1.1 * unit)
    t2_floor = max(0.01, tier1_price - 3.2 * unit)
    t2_default = max(0.01, tier1_price - 1.4 * unit)
    t2_candidates = [p for p in (ema200, fib_500, low_60d, ema100, t2_default) if t2_floor <= p <= t2_ceiling]
    tier2_price = max(t2_candidates) if t2_candidates else t2_default

    t3_ceiling = max(0.01, tier2_price - 1.2 * unit)
    t3_floor = max(0.01, tier2_price - 4.0 * unit)
    t3_default = max(0.01, tier2_price - 1.6 * unit)
    t3_candidates = [p for p in (fib_618, low_52w * 1.04, t3_default) if t3_floor <= p <= t3_ceiling]
    tier3_price = max(t3_candidates) if t3_candidates else t3_default

    # Guarantee strict descending ladder > 0
    tier1_price = max(0.03, tier1_price)
    tier2_price = max(0.02, min(tier2_price, tier1_price * 0.99))
    tier3_price = max(0.01, min(tier3_price, tier2_price * 0.99))

    return {
        "swing_range": swing_range,
        "fib_382": fib_382,
        "fib_500": fib_500,
        "fib_618": fib_618,
        "vp_node_1": vp1,
        "atr_unit": unit,
        "tier1_price": tier1_price,
        "tier2_price": tier2_price,
        "tier3_price": tier3_price,
    }


def compute_technical_dip_score(drawdown_pct: float, rsi: float, close: float, ema200: float) -> float:
    """Compute the technical portion of Dip Score (shared by live Dashboard and historical Backtest)."""
    score = 45.0
    if drawdown_pct <= -25:
        score += 15
    elif drawdown_pct <= -15:
        score += 10
    elif drawdown_pct <= -8:
        score += 5
    elif drawdown_pct >= -3:
        score -= 10

    if rsi <= 30:
        score += 15
    elif rsi <= 40:
        score += 10
    elif rsi >= 70:
        score -= 15

    if close <= ema200:
        score += 8
    return score


def compute_quality_score(fundamentals: dict[str, Any]) -> dict[str, Any]:
    """Evaluate business quality (0-100) and detect Value Traps using growth, margins, FCF, debt, dilution, dividends, and EPS beats."""
    rev_growth = fundamentals.get("rev_growth")
    earn_growth = fundamentals.get("earn_growth")
    roe = fundamentals.get("roe")
    gross_margin = fundamentals.get("gross_margin")
    op_margin = fundamentals.get("op_margin")
    fcf = fundamentals.get("fcf")
    debt_to_eq = fundamentals.get("debt_to_eq")
    dividend_yield = fundamentals.get("dividend_yield")
    payout_ratio = fundamentals.get("payout_ratio")
    share_dilution_pct = fundamentals.get("share_dilution_pct")
    eps_surprises = fundamentals.get("eps_surprises") or []
    quarterly_trend = fundamentals.get("quarterly_trend") or []

    metrics_present = sum(
        1
        for v in (rev_growth, earn_growth, roe, gross_margin, op_margin, fcf, debt_to_eq, dividend_yield)
        if v is not None
    )
    has_fundamentals = metrics_present >= 2 or len(quarterly_trend) >= 2

    if not has_fundamentals:
        return {
            "quality_score": 50,
            "quality_gate": "NO_DATA",
            "quality_label": "ℹ️ รอข้อมูลพื้นฐาน",
            "red_flags": [],
            "rule_of_40": None,
            "has_fundamentals": False,
        }

    q = 50.0
    red_flags: list[str] = []

    if rev_growth is not None:
        if rev_growth >= 0.20:
            q += 12
        elif rev_growth >= 0.08:
            q += 6
        elif rev_growth < -0.10:
            q -= 16
            red_flags.append(f"รายได้หดตัวแรง ({rev_growth * 100:.1f}%)")
        elif rev_growth < -0.03:
            q -= 10
            red_flags.append(f"รายได้หดตัว ({rev_growth * 100:.1f}%)")

    if earn_growth is not None:
        if earn_growth >= 0.20:
            q += 10
        elif earn_growth >= 0.05:
            q += 5
        elif earn_growth < -0.15:
            q -= 12
            red_flags.append(f"กำไรหดตัว ({earn_growth * 100:.1f}%)")

    if roe is not None:
        if roe >= 0.20:
            q += 10
        elif roe >= 0.12:
            q += 5
        elif roe < 0:
            q -= 10
            red_flags.append(f"ROE ติดลบ ({roe * 100:.1f}%)")

    if op_margin is not None:
        if op_margin >= 0.20:
            q += 8
        elif op_margin >= 0.10:
            q += 4
        elif op_margin < 0:
            q -= 12
            red_flags.append(f"Operating Margin ติดลบ ({op_margin * 100:.1f}%)")

    if gross_margin is not None:
        if gross_margin >= 0.50:
            q += 5
        elif gross_margin < 0.15:
            q -= 5

    if fcf is not None:
        if fcf > 0:
            q += 8
        elif fcf < 0:
            q -= 12
            red_flags.append("กระแสเงินสดอิสระ (FCF) ติดลบ")

    if debt_to_eq is not None:
        # Yahoo Finance reports debtToEquity as percentage (e.g. 150 = 1.5x)
        if debt_to_eq <= 60:
            q += 6
        elif debt_to_eq > 350:
            q -= 16
            red_flags.append(f"หนี้สินต่อทุนสูงมาก (D/E {debt_to_eq:.0f}%)")
        elif debt_to_eq > 200:
            q -= 10
            red_flags.append(f"หนี้สินต่อทุนสูง (D/E {debt_to_eq:.0f}%)")

    if len(eps_surprises) >= 3:
        beats = sum(1 for e in eps_surprises if e.get("beat") is True)
        beat_rate = beats / len(eps_surprises)
        if beat_rate >= 0.75:
            q += 6
        elif beat_rate <= 0.25:
            q -= 10
            red_flags.append(f"งบต่ำกว่าคาดบ่อย (Beat {beats}/{len(eps_surprises)})")

    if len(quarterly_trend) >= 3:
        first_rev = quarterly_trend[0].get("revenue")
        last_rev = quarterly_trend[-1].get("revenue")
        if first_rev and last_rev and first_rev > 0:
            chg = (last_rev - first_rev) / first_rev
            if chg >= 0.10:
                q += 4
            elif chg <= -0.10:
                q -= 6

    # Shareholder yield: buybacks vs heavy SBC/equity dilution
    if share_dilution_pct is not None:
        if share_dilution_pct <= -1.5:
            q += 5
        elif share_dilution_pct >= 3.5:
            q -= 8
            red_flags.append(f"ออกหุ้นเพิ่มทุน/SBC Dilute (+{share_dilution_pct:.1f}%/ปี)")

    # Credit sustainable dividend payers (e.g. Thai value/dividend stocks like PTT.BK)
    if dividend_yield is not None and dividend_yield >= 0.035:
        if payout_ratio is None or payout_ratio <= 0.85:
            q += 6
        elif payout_ratio > 1.05:
            q -= 4
            red_flags.append(f"จ่ายปันผลเกินกำไร (Payout {payout_ratio * 100:.0f}%)")

    rule_of_40: float | None = None
    if rev_growth is not None and op_margin is not None:
        rule_of_40 = round((rev_growth + op_margin) * 100.0, 1)

    quality_score = max(10, min(99, int(round(q))))
    if quality_score < 40 or len(red_flags) >= 3:
        gate = "VALUE_TRAP"
        label = "⚠️ ระวัง Value Trap"
    elif quality_score >= 72:
        gate = "HIGH_QUALITY"
        label = "💎 พื้นฐานแกร่ง"
    else:
        gate = "SOLID"
        label = "✅ พื้นฐานปกติ"

    return {
        "quality_score": quality_score,
        "quality_gate": gate,
        "quality_label": label,
        "red_flags": red_flags,
        "rule_of_40": rule_of_40,
        "has_fundamentals": True,
    }


def compute_stabilization_status(df: pd.DataFrame, drawdown_pct: float) -> tuple[str, str]:
    """Distinguish a Falling Knife from a Stabilizing Base or Uptrend using EMA20/EMA50 slope and RSI turn."""
    if df is None or len(df) < 25:
        return "CONSOLIDATING", "⚖️ พักตัว"

    close_s = df["Close"]
    low_s = df["Low"]
    ema20 = close_s.ewm(span=20, adjust=False).mean()
    ema50 = close_s.ewm(span=50, adjust=False).mean()
    rsi_s = df["RSI"] if "RSI" in df.columns else compute_wilder_rsi(close_s, period=14)

    close = float(close_s.iloc[-1])
    e20 = float(ema20.iloc[-1])
    e50 = float(ema50.iloc[-1])
    e50_prev = float(ema50.iloc[-6]) if len(ema50) >= 6 else e50
    min_close_10d = float(close_s.tail(10).min())
    rsi_now = float(rsi_s.iloc[-1]) if not pd.isna(rsi_s.iloc[-1]) else 50.0
    rsi_5d_min = float(rsi_s.tail(6).min()) if not rsi_s.tail(6).isna().all() else rsi_now
    ret_3d = ((close - float(close_s.iloc[-4])) / float(close_s.iloc[-4])) * 100.0 if len(close_s) >= 4 and float(close_s.iloc[-4]) > 0 else 0.0

    # Falling Knife: below EMA20 < EMA50, EMA50 sloping down, hugging 10d closing low with negative 3d momentum
    if close < e20 < e50 and e50 <= e50_prev and close <= min_close_10d * 1.02 and rsi_now < 40.0 and ret_3d <= -1.0:
        return "FALLING_KNIFE", "🔪 กำลังร่วง (ระวังรับมีด)"

    # Stabilizing Base: stock is in a meaningful dip (<= -8%), and either reclaimed EMA20 or RSI turned up >= +3 pts off oversold
    if drawdown_pct <= -8.0 and (
        close >= e20 or (rsi_5d_min <= 40.0 and rsi_now >= rsi_5d_min + 3.0 and close > min_close_10d * 1.02)
    ):
        return "STABILIZING_BASE", "🟢 เริ่มตั้งฐาน/ฟื้นตัว"

    if close > e20 > e50 and e50 >= e50_prev:
        return "UPTREND", "📈 แนวโน้มขาขึ้น"

    return "CONSOLIDATING", "⚖️ พักตัวออกข้าง"


def get_dca_allocation_profile(
    dip_score: int,
    macro_regime: str | None = None,
    days_to_earnings: int | None = None,
    quality_gate: str | None = None,
    trim_signal: bool = False,
    stabilization_status: str | None = None,
) -> tuple[float, tuple[float, float, float, float]]:
    """Return (dca_multiplier, (p_now, p_tier1, p_tier2, p_tier3)) using Core DCA + Capped Dip Reserve.

    Core Buy-Now stays high (55%-75%) in normal/uptrend regimes to eliminate Cash Drag,
    while Macro Fear/Greed, Earnings Guard (<=7 days), Falling Knife filter, Value Trap Gate, and Trim adjust sizing.
    """
    if quality_gate == "VALUE_TRAP":
        mult = 0.5
        p_now, p_t1, p_t2, p_t3 = 0.25, 0.25, 0.30, 0.20
    elif trim_signal:
        mult = 0.5
        p_now, p_t1, p_t2, p_t3 = 0.40, 0.25, 0.20, 0.15
    elif dip_score >= 82:
        mult = 2.0
        p_now, p_t1, p_t2, p_t3 = 0.55, 0.25, 0.15, 0.05
    elif dip_score >= 68:
        mult = 1.5
        p_now, p_t1, p_t2, p_t3 = 0.60, 0.25, 0.10, 0.05
    elif dip_score >= 48:
        mult = 1.0
        p_now, p_t1, p_t2, p_t3 = 0.75, 0.15, 0.07, 0.03
    else:
        mult = 0.75
        p_now, p_t1, p_t2, p_t3 = 0.65, 0.20, 0.10, 0.05

    # Macro Radar sizing link (active only when stock is not gated as Value Trap)
    if quality_gate != "VALUE_TRAP":
        if macro_regime == "EXTREME_FEAR":
            mult = min(2.0, round(mult * 1.15, 2))
            shift = min(0.10, p_t3 + p_t2 * 0.5)
            p_now += shift
            take_t3 = min(p_t3, shift)
            p_t3 -= take_t3
            p_t2 = max(0.0, p_t2 - (shift - take_t3))
        elif macro_regime == "GREED_OVERHEATED":
            mult = max(0.5, round(mult * 0.85, 2))
            shift = min(0.15, p_now - 0.30) if p_now > 0.30 else 0.0
            p_now -= shift
            p_t1 += shift * 0.5
            p_t2 += shift * 0.5

    # Anti-Knife-Catching filter: when actively plunging, move 30% of Buy-Now into Limit Tiers 1-2
    if stabilization_status == "FALLING_KNIFE":
        knife_shift = p_now * 0.30
        p_now -= knife_shift
        p_t1 += knife_shift * 0.55
        p_t2 += knife_shift * 0.45

    # Earnings Guard: within 7 days of earnings, shift half of Buy-Now to Limit Tiers 1-2
    if days_to_earnings is not None and 0 <= days_to_earnings <= 7:
        guard_shift = p_now * 0.5
        p_now -= guard_shift
        p_t1 += guard_shift * 0.6
        p_t2 += guard_shift * 0.4

    total = p_now + p_t1 + p_t2 + p_t3
    if total > 0:
        p_now, p_t1, p_t2, p_t3 = p_now / total, p_t1 / total, p_t2 / total, p_t3 / total
    return mult, (round(p_now, 4), round(p_t1, 4), round(p_t2, 4), round(p_t3, 4))


def compute_dip_metrics(
    ticker: str,
    df: pd.DataFrame,
    fundamentals: dict[str, Any],
    signals: list[dict] | None = None,
    macro: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Compute technicals, ATR 3-tier ladder, Dual-Axis Quality & Dip Score, Trim/Earnings guards, and chart series."""
    if df is None or df.empty or len(df) < 30:
        return None

    df = df.copy()
    df["EMA50"] = df["Close"].ewm(span=50, adjust=False).mean()
    df["EMA100"] = df["Close"].ewm(span=100, adjust=False).mean()
    df["EMA200"] = df["Close"].ewm(span=200, adjust=False).mean()

    sma20 = df["Close"].rolling(20).mean()
    std20 = df["Close"].rolling(20).std()
    bb_lower = float((sma20 - 2.0 * std20).iloc[-1])

    df["RSI"] = compute_wilder_rsi(df["Close"], period=14)
    df["ATR"] = compute_atr(df, period=14)

    close = float(df["Close"].iloc[-1])
    ema50 = float(df["EMA50"].iloc[-1])
    ema100 = float(df["EMA100"].iloc[-1])
    ema200 = float(df["EMA200"].iloc[-1])
    rsi_raw = float(df["RSI"].iloc[-1])
    rsi = rsi_raw if not math.isnan(rsi_raw) else 50.0
    atr_raw = float(df["ATR"].iloc[-1])
    atr = atr_raw if (not math.isnan(atr_raw) and atr_raw > 0) else close * 0.025
    atr_pct = round((atr / close) * 100.0, 2) if close > 0 else 2.5

    high_52w = float(df["High"].max())
    low_52w = float(df["Low"].min())
    low_60d = float(df["Low"].tail(60).min())
    drawdown_pct = ((close - high_52w) / high_52w) * 100.0
    dist_ema200_pct = ((close - ema200) / ema200) * 100.0

    vp_supports = compute_volume_profile_supports(df, close)
    vp_node_1_raw = vp_supports[0] if vp_supports else None
    tiers = compute_support_tiers(
        close=close,
        high_52w=high_52w,
        low_52w=low_52w,
        low_60d=low_60d,
        ema50=ema50,
        ema100=ema100,
        ema200=ema200,
        bb_lower=bb_lower,
        vp_node_1=vp_node_1_raw,
        atr=atr,
    )
    swing_range = tiers["swing_range"]
    pos_52w_pct = max(2.0, min(98.0, ((close - low_52w) / swing_range) * 100.0))
    fib_382 = tiers["fib_382"]
    fib_500 = tiers["fib_500"]
    fib_618 = tiers["fib_618"]
    vp_node_1 = tiers["vp_node_1"]
    tier1_price = tiers["tier1_price"]
    tier2_price = tiers["tier2_price"]
    tier3_price = tiers["tier3_price"]

    target_mean = fundamentals.get("target_mean")
    wall_st_upside = ((target_mean - close) / close * 100.0) if (target_mean and close > 0) else None

    # Overheated / Trim Signal (protects against chasing blow-off tops)
    trim_signal = bool(
        (rsi >= 72.0 and wall_st_upside is not None and wall_st_upside < 0.0)
        or (rsi >= 78.0 and drawdown_pct >= -2.0)
    )
    trim_label = "🔥 ร้อนแรงเกินเป้า — ชะลอซื้อ / พิจารณาแบ่งทำกำไร" if trim_signal else ""

    dist_to_t1_pct = ((close - tier1_price) / close) * 100.0
    if trim_signal:
        hit_status = "overheated"
        hit_label = "🔥 ร้อนแรง (พิจารณา Trim)"
    elif close <= tier2_price * 1.02:
        hit_status = "hit_t2"
        hit_label = "🔥 แตะโซนไม้ 2 แล้ว!"
    elif close <= tier1_price * 1.02 or rsi <= 36.0:
        hit_status = "hit_t1"
        hit_label = "🎯 แตะโซนช้อนไม้ 1 แล้ว!"
    else:
        hit_status = "waiting"
        hit_label = f"⏳ รอย่ออีก -{dist_to_t1_pct:.1f}% ถึงไม้ 1"

    peg_ratio = fundamentals.get("peg_ratio")
    forward_pe = fundamentals.get("forward_pe")
    earn_growth = fundamentals.get("earn_growth")
    roe = fundamentals.get("roe")
    fcf = fundamentals.get("fcf")
    sector = fundamentals.get("sector") or "Unknown"

    # Axis 1: Business Quality Score & Value Trap Gate
    q_info = compute_quality_score(fundamentals)
    quality_score = q_info["quality_score"]
    quality_gate = q_info["quality_gate"]
    quality_label = q_info["quality_label"]
    quality_red_flags = q_info["red_flags"]
    rule_of_40 = q_info["rule_of_40"]

    # Axis 2: Technical Dip + Growth/Sector-Aware Valuation Score
    score = compute_technical_dip_score(drawdown_pct, rsi, close, ema200)

    if peg_ratio is not None:
        if 0 < peg_ratio <= 1.0:
            score += 12
        elif 1.0 < peg_ratio <= 1.6:
            score += 6
        elif peg_ratio > 2.8:
            score -= 8

    # Sector-relative Forward P/E instead of rigid global P/E cutoffs
    sector_pe_bench = SECTOR_FORWARD_PE_BENCHMARKS.get(sector, DEFAULT_SECTOR_FORWARD_PE)
    pe_vs_sector: float | None = None
    if forward_pe is not None and forward_pe > 0:
        pe_vs_sector = round(forward_pe / sector_pe_bench, 2)
        if pe_vs_sector <= 0.75:
            score += 10
        elif pe_vs_sector <= 1.0:
            score += 5
        elif pe_vs_sector > 1.65:
            score -= 8

    # Rule of 40 bonus (Revenue Growth % + Operating Margin %)
    if rule_of_40 is not None:
        if rule_of_40 >= 60:
            score += 8
        elif rule_of_40 >= 40:
            score += 5
        elif rule_of_40 < 10:
            score -= 6

    # Institutional valuation: FCF Yield, EV/EBITDA, and Dividend Yield
    fcf_yield_pct = fundamentals.get("fcf_yield_pct")
    if fcf_yield_pct is None and fcf is not None and fundamentals.get("market_cap"):
        mcap = float(fundamentals["market_cap"])
        if mcap > 0:
            fcf_yield_pct = round((float(fcf) / mcap) * 100.0, 2)
    if fcf_yield_pct is not None:
        if fcf_yield_pct >= 5.0:
            score += 8
        elif fcf_yield_pct >= 2.5:
            score += 4
        elif fcf_yield_pct < 0.0:
            score -= 6

    ev_to_ebitda = fundamentals.get("ev_to_ebitda")
    if ev_to_ebitda is not None and ev_to_ebitda > 0:
        if ev_to_ebitda <= 12.0:
            score += 6
        elif ev_to_ebitda > 35.0:
            score -= 5

    dividend_yield = fundamentals.get("dividend_yield")
    payout_ratio = fundamentals.get("payout_ratio")
    if dividend_yield is not None and dividend_yield >= 0.035 and (payout_ratio is None or payout_ratio <= 0.85):
        score += 5

    # Anti-knife-catching stabilization check
    stab_status, stab_label = compute_stabilization_status(df, drawdown_pct)
    if stab_status == "FALLING_KNIFE":
        score -= 5
    elif stab_status == "STABILIZING_BASE":
        score += 4

    if wall_st_upside is not None:
        if wall_st_upside >= 35:
            score += 10
        elif wall_st_upside >= 15:
            score += 5
        elif wall_st_upside < 0:
            score -= 10

    # Blend Quality Score into overall Dip Score (rewards quality compounders, penalizes weak fundamentals)
    if q_info["has_fundamentals"]:
        score += (quality_score - 50.0) * 0.25

    # Blend AI Hedge Fund committee conviction [-1, +1] up to ±6 points when available
    if signals:
        vals = [float(s.get("value", 0.0)) for s in signals if s.get("value") is not None]
        if vals:
            avg_conv = sum(vals) / len(vals)
            score += max(-6.0, min(6.0, avg_conv * 6.0))

    dip_score = max(10, min(99, int(round(score))))
    if quality_gate == "VALUE_TRAP":
        dip_score = min(dip_score, 55)

    days_to_earnings = fundamentals.get("days_to_earnings")
    earnings_guard_active = bool(days_to_earnings is not None and 0 <= days_to_earnings <= 7)
    macro_regime = (macro or {}).get("regime") if isinstance(macro, dict) else None

    dca_mult_num, alloc_splits = get_dca_allocation_profile(
        dip_score=dip_score,
        macro_regime=macro_regime,
        days_to_earnings=days_to_earnings,
        quality_gate=quality_gate,
        trim_signal=trim_signal,
        stabilization_status=stab_status,
    )

    if quality_gate == "VALUE_TRAP":
        dca_mult = "0.5x (⚠️ ระวัง Value Trap — พื้นฐานอ่อนแอ)"
        dca_mult_en = "0.5x (VALUE TRAP WARNING - Weak Fundamentals)"
        zone_color = "#ef4444"
        zone_style = "bold red"
    elif trim_signal:
        dca_mult = "0.5x (🔥 ร้อนแรง — ชะลอซื้อ/พิจารณา Trim)"
        dca_mult_en = "0.5x (OVERHEATED - Slow DCA / Consider Trim)"
        zone_color = "#f97316"
        zone_style = "bold yellow"
    elif dip_score >= 82:
        dca_mult = f"{dca_mult_num:.1f}x (ออมเพิ่ม + ปล่อยสำรองช้อน!)"
        dca_mult_en = f"{dca_mult_num:.1f}x (CONVICTION BUY THE DIP)"
        zone_color = "#22c55e"
        zone_style = "bold green"
    elif dip_score >= 68:
        dca_mult = f"{dca_mult_num:.1f}x (ออมเพิ่มสะสมโซนย่อ)"
        dca_mult_en = f"{dca_mult_num:.1f}x (ACCUMULATE DIP)"
        zone_color = "#4ade80"
        zone_style = "bold green"
    elif dip_score >= 48:
        dca_mult = f"{dca_mult_num:.1f}x (Core DCA ปกติ)"
        dca_mult_en = f"{dca_mult_num:.1f}x (CORE DCA + DIP RESERVE)"
        zone_color = "#38bdf8"
        zone_style = "bold cyan"
    else:
        dca_mult = f"{dca_mult_num:.2g}x (Core ลดลง — เก็บสำรองรอย่อ)"
        dca_mult_en = f"{dca_mult_num:.2g}x (BUILD DIP RESERVE - Valuation Rich)"
        zone_color = "#f59e0b"
        zone_style = "bold yellow"

    candles = []
    ema50_series = []
    ema200_series = []
    markers = []
    last_marker_idx = -10

    for i, (idx, row) in enumerate(df.iterrows()):
        d_str = idx.strftime("%Y-%m-%d")
        o, h, l, c = float(row["Open"]), float(row["High"]), float(row["Low"]), float(row["Close"])
        e50, e200 = float(row["EMA50"]), float(row["EMA200"])
        r_val = float(row["RSI"]) if not math.isnan(float(row["RSI"])) else 50.0

        candles.append({"time": d_str, "open": round(o, 2), "high": round(h, 2), "low": round(l, 2), "close": round(c, 2)})
        ema50_series.append({"time": d_str, "value": round(e50, 2)})
        ema200_series.append({"time": d_str, "value": round(e200, 2)})

        if i - last_marker_idx >= 12:
            if r_val <= 32.0:
                markers.append(
                    {
                        "time": d_str,
                        "position": "belowBar",
                        "color": "#22c55e",
                        "shape": "arrowUp",
                        "text": f"Buy Dip (RSI {r_val:.0f})",
                    }
                )
                last_marker_idx = i
            elif l <= e200 * 1.01 and c >= e200 and i > 30:
                markers.append(
                    {
                        "time": d_str,
                        "position": "belowBar",
                        "color": "#38bdf8",
                        "shape": "arrowUp",
                        "text": "EMA200 Dip",
                    }
                )
                last_marker_idx = i

    cur_code = fundamentals.get("currency") or "USD"
    cur_sym = fundamentals.get("currency_symbol") or "$"

    return {
        "ticker": ticker,
        "company_name": fundamentals.get("company_name") or ticker,
        "sector": fundamentals.get("sector") or "Unknown",
        "currency": cur_code,
        "currency_symbol": cur_sym,
        "close": close,
        "high_52w": high_52w,
        "low_52w": low_52w,
        "pos_52w_pct": round(pos_52w_pct, 1),
        "drawdown_pct": drawdown_pct,
        "ema50": ema50,
        "ema100": ema100,
        "ema200": ema200,
        "dist_ema200_pct": dist_ema200_pct,
        "fib_382": round(fib_382, 2),
        "fib_500": round(fib_500, 2),
        "fib_618": round(fib_618, 2),
        "vp_node_1": round(vp_node_1, 2),
        "rsi": rsi,
        "atr": round(atr, 2),
        "atr_pct": atr_pct,
        "trailing_pe": fundamentals.get("trailing_pe"),
        "forward_pe": forward_pe,
        "sector_pe_bench": sector_pe_bench,
        "pe_vs_sector": pe_vs_sector,
        "peg_ratio": peg_ratio,
        "ev_to_ebitda": ev_to_ebitda,
        "price_to_sales": fundamentals.get("price_to_sales"),
        "dividend_yield": dividend_yield,
        "payout_ratio": payout_ratio,
        "fcf_yield_pct": fcf_yield_pct,
        "share_dilution_pct": fundamentals.get("share_dilution_pct"),
        "stabilization_status": stab_status,
        "stabilization_label": stab_label,
        "rule_of_40": rule_of_40,
        "roe": roe,
        "gross_margin": fundamentals.get("gross_margin"),
        "op_margin": fundamentals.get("op_margin"),
        "profit_margin": fundamentals.get("profit_margin"),
        "rev_growth": fundamentals.get("rev_growth"),
        "earn_growth": earn_growth,
        "debt_to_eq": fundamentals.get("debt_to_eq"),
        "fcf": fcf,
        "beta": fundamentals.get("beta"),
        "recommendation": fundamentals.get("recommendation") or "",
        "next_earnings_date": fundamentals.get("next_earnings_date"),
        "days_to_earnings": days_to_earnings,
        "earnings_guard_active": earnings_guard_active,
        "quarterly_trend": fundamentals.get("quarterly_trend") or [],
        "eps_surprises": fundamentals.get("eps_surprises") or [],
        "target_mean": target_mean,
        "target_low": fundamentals.get("target_low"),
        "target_high": fundamentals.get("target_high"),
        "num_analysts": fundamentals.get("num_analysts") or 0,
        "wall_st_upside": wall_st_upside,
        "headlines": fundamentals.get("headlines") or [],
        "quality_score": quality_score,
        "quality_gate": quality_gate,
        "quality_label": quality_label,
        "quality_red_flags": quality_red_flags,
        "trim_signal": trim_signal,
        "trim_label": trim_label,
        "dip_score": dip_score,
        "dca_mult": dca_mult,
        "dca_mult_en": dca_mult_en,
        "dca_mult_num": dca_mult_num,
        "alloc_splits": {
            "now": alloc_splits[0],
            "t1": alloc_splits[1],
            "t2": alloc_splits[2],
            "t3": alloc_splits[3],
        },
        "zone_color": zone_color,
        "zone_style": zone_style,
        "hit_status": hit_status,
        "hit_label": hit_label,
        "tier1_price": round(tier1_price, 2),
        "tier2_price": round(tier2_price, 2),
        "tier3_price": round(tier3_price, 2),
        "tier1_disc": ((tier1_price - high_52w) / high_52w) * 100.0,
        "tier2_disc": ((tier2_price - high_52w) / high_52w) * 100.0,
        "tier3_disc": ((tier3_price - high_52w) / high_52w) * 100.0,
        "candles": candles,
        "ema50_series": ema50_series,
        "ema200_series": ema200_series,
        "markers": markers,
    }


def compute_portfolio_analytics(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute portfolio-level sector concentration and pairwise daily-return correlation warnings."""
    if not results:
        return {
            "sector_breakdown": [],
            "top_sector": None,
            "top_sector_pct": 0.0,
            "avg_correlation": None,
            "high_corr_pairs": [],
            "risk_level": "LOW",
            "warnings": [],
        }

    total = len(results)
    sector_counts: dict[str, int] = {}
    for r in results:
        sec = str(r.get("sector") or "Unknown")
        sector_counts[sec] = sector_counts.get(sec, 0) + 1

    sector_breakdown = sorted(
        (
            {"sector": sec, "count": cnt, "pct": round((cnt / total) * 100.0, 1)}
            for sec, cnt in sector_counts.items()
        ),
        key=lambda x: x["count"],
        reverse=True,
    )
    top_sec = sector_breakdown[0]["sector"] if sector_breakdown else None
    top_sec_pct = sector_breakdown[0]["pct"] if sector_breakdown else 0.0

    # Pairwise daily-return correlation from each stock's 1y candles
    series_map: dict[str, pd.Series] = {}
    for r in results:
        candles = r.get("candles") or []
        if len(candles) >= 30:
            s = pd.Series(
                [float(c["close"]) for c in candles],
                index=[c["time"] for c in candles],
            ).pct_change().dropna()
            if len(s) >= 20:
                series_map[str(r["ticker"])] = s

    avg_corr: float | None = None
    high_corr_pairs: list[dict[str, Any]] = []
    if len(series_map) >= 2:
        ret_df = pd.DataFrame(series_map)
        corr_mat = ret_df.corr(min_periods=20)
        tickers_list = list(corr_mat.columns)
        pair_vals: list[float] = []
        for i in range(len(tickers_list)):
            for j in range(i + 1, len(tickers_list)):
                v = corr_mat.iloc[i, j]
                if pd.notna(v):
                    fv = float(v)
                    pair_vals.append(fv)
                    if fv >= 0.65:
                        high_corr_pairs.append(
                            {"pair": f"{tickers_list[i]}–{tickers_list[j]}", "corr": round(fv, 2)}
                        )
        if pair_vals:
            avg_corr = round(sum(pair_vals) / len(pair_vals), 2)
        high_corr_pairs.sort(key=lambda x: x["corr"], reverse=True)

    warnings: list[str] = []
    if top_sec and top_sec != "Unknown" and top_sec_pct >= 50.0 and total >= 3:
        warnings.append(
            f"กระจุกตัวในกลุ่ม {top_sec} สูงถึง {top_sec_pct:.0f}% — หากกลุ่มนี้ปรับฐาน หุ้นหลายตัวอาจลงแตะไม้พร้อมกัน"
        )
    if avg_corr is not None and avg_corr >= 0.50:
        warnings.append(
            f"ความสัมพันธ์ราคาเฉลี่ยในพอร์ตสูง ({avg_corr:.2f}) — แนะนำกันเงินสำรองรวมเผื่อจังหวะตลาดเทขายพร้อมกัน"
        )
    value_traps = [r["ticker"] for r in results if r.get("quality_gate") == "VALUE_TRAP"]
    if value_traps:
        warnings.append(
            f"พบหุ้นติดเกณฑ์ระวัง Value Trap ({', '.join(value_traps)}) — ระบบล็อกตัวคูณไม่เกิน 0.5x อัตโนมัติ"
        )
    trim_list = [r["ticker"] for r in results if r.get("trim_signal")]
    if trim_list:
        warnings.append(
            f"หุ้นโซนร้อนแรงเกินเป้า ({', '.join(trim_list)}) — ควรชะลอการไล่ราคาหรือพิจารณาแบ่งทำกำไร"
        )

    if (top_sec_pct >= 60.0 and top_sec != "Unknown" and total >= 3) or (avg_corr is not None and avg_corr >= 0.55):
        risk_level = "HIGH"
    elif (top_sec_pct >= 40.0 and top_sec != "Unknown" and total >= 3) or (avg_corr is not None and avg_corr >= 0.40):
        risk_level = "MODERATE"
    else:
        risk_level = "DIVERSIFIED"

    return {
        "sector_breakdown": sector_breakdown,
        "top_sector": top_sec,
        "top_sector_pct": top_sec_pct,
        "avg_correlation": avg_corr,
        "high_corr_pairs": high_corr_pairs[:6],
        "risk_level": risk_level,
        "warnings": warnings,
    }


def enrich_with_holdings(
    results: list[dict[str, Any]],
    holdings: dict[str, dict[str, float]],
    fx_rates: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Attach real position market value, actual weight %, target drift, and rebalance action to each stock."""
    rates = fx_rates or {"USD": 1.0, "THB": DEFAULT_FX_USD_THB}
    total_mv_usd = 0.0
    total_cost_usd = 0.0
    mv_map: dict[str, float] = {}

    for r in results:
        tkr = str(r["ticker"]).upper().strip()
        h = holdings.get(tkr) or {}
        shares = max(0.0, float(h.get("shares") or 0.0))
        avg_cost = max(0.0, float(h.get("avg_cost") or 0.0))
        cur_code = str(r.get("currency") or "USD").upper()
        rate_per_usd = float(rates.get(cur_code) or 1.0)
        close = float(r.get("close") or 0.0)
        mv_usd = (shares * close) / rate_per_usd if (shares > 0 and rate_per_usd > 0) else 0.0
        cost_usd = (shares * avg_cost) / rate_per_usd if (shares > 0 and avg_cost > 0 and rate_per_usd > 0) else 0.0
        mv_map[tkr] = mv_usd
        total_mv_usd += mv_usd
        total_cost_usd += cost_usd

    overweight_tickers: list[str] = []
    underweight_tickers: list[str] = []

    for r in results:
        tkr = str(r["ticker"]).upper().strip()
        h = holdings.get(tkr) or {}
        shares = max(0.0, float(h.get("shares") or 0.0))
        avg_cost = max(0.0, float(h.get("avg_cost") or 0.0))
        target_w = max(0.0, min(100.0, float(h.get("target_weight_pct") or 0.0)))
        close = float(r.get("close") or 0.0)
        mv_usd = mv_map.get(tkr, 0.0)
        actual_w = round((mv_usd / total_mv_usd) * 100.0, 2) if total_mv_usd > 0 else 0.0
        drift = round(actual_w - target_w, 2) if (target_w > 0 and total_mv_usd > 0) else 0.0
        pnl_pct = round(((close - avg_cost) / avg_cost) * 100.0, 2) if (avg_cost > 0 and close > 0) else None

        if total_mv_usd > 0 and ((target_w > 0 and drift >= 5.0) or actual_w >= 25.0):
            action = "TRIM_OVERWEIGHT"
            action_label = f"⚖️ น้ำหนักเกินเป้า ({actual_w:.1f}% vs เป้า {target_w:.0f}%)" if target_w > 0 else f"⚖️ กินพอร์ตสูง ({actual_w:.1f}%)"
            overweight_tickers.append(tkr)
        elif total_mv_usd > 0 and target_w > 0 and drift <= -3.0:
            action = "UNDERWEIGHT_BUY"
            action_label = f"⚖️ ต่ำกว่าเป้า ({actual_w:.1f}% vs เป้า {target_w:.0f}%)"
            underweight_tickers.append(tkr)
        else:
            action = "ON_TARGET"
            action_label = ""

        r["holding_shares"] = shares
        r["holding_avg_cost"] = avg_cost
        r["holding_target_weight_pct"] = target_w
        r["holding_market_value_usd"] = round(mv_usd, 2)
        r["holding_actual_weight_pct"] = actual_w
        r["holding_weight_drift_pct"] = drift
        r["holding_unrealized_pnl_pct"] = pnl_pct
        r["rebalance_action"] = action
        r["rebalance_label"] = action_label

    total_pnl_pct = round(((total_mv_usd - total_cost_usd) / total_cost_usd) * 100.0, 2) if total_cost_usd > 0 else None
    return {
        "has_holdings": total_mv_usd > 0 or any(float(h.get("target_weight_pct") or 0) > 0 for h in holdings.values()),
        "total_market_value_usd": round(total_mv_usd, 2),
        "total_cost_usd": round(total_cost_usd, 2),
        "total_unrealized_pnl_pct": total_pnl_pct,
        "overweight_tickers": overweight_tickers,
        "underweight_tickers": underweight_tickers,
    }


def fetch_all_tickers_batch(
    tickers: list[str],
    force_refresh: bool = False,
    force_fundamentals: bool = False,
    signals_by_ticker: dict[str, list[dict]] | None = None,
    store: SmartDCAStore | None = None,
    macro: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Fetch all tickers using split SQLite caches + single batched OHLCV download."""
    st = store or get_store()
    sigs_map = signals_by_ticker or {}

    results_map: dict[str, dict[str, Any]] = {}
    stale_tickers: list[str] = []

    for tkr in tickers:
        if not force_refresh:
            cached = st.get_price_analysis(tkr)
            if cached is not None and "quality_score" in cached and "atr_pct" in cached and "stabilization_status" in cached:
                if "currency_symbol" not in cached:
                    cur_code, cur_sym = detect_currency(tkr, cached.get("currency"))
                    cached["currency"] = cur_code
                    cached["currency_symbol"] = cur_sym
                results_map[tkr] = cached
                continue
        stale_tickers.append(tkr)

    if stale_tickers:
        # 1. Batch download OHLCV for all stale tickers in one call
        ohlcv_map = _batch_download_ohlcv(stale_tickers, period="1y")

        # 2. Fetch fundamentals (cached 24h in SQLite, only hits Yahoo on cache miss!)
        def _get_f(tkr: str) -> tuple[str, dict[str, Any]]:
            return tkr, _fetch_fundamentals_for_ticker(tkr, force_refresh=force_fundamentals, store=st)

        fundamentals_map: dict[str, dict[str, Any]] = {}
        with ThreadPoolExecutor(max_workers=min(2, max(1, len(stale_tickers)))) as pool:
            for tkr, fund_data in pool.map(_get_f, stale_tickers):
                fundamentals_map[tkr] = fund_data

        # 3. Compute technicals + dual-axis quality/dip score and save to 30m price cache
        for tkr in stale_tickers:
            df = ohlcv_map.get(tkr)
            if df is None:
                continue
            res = compute_dip_metrics(
                tkr,
                df,
                fundamentals_map.get(tkr, {}),
                signals=sigs_map.get(tkr),
                macro=macro,
            )
            if res is not None:
                st.set_price_analysis(tkr, res)
                results_map[tkr] = res

    return [results_map[t] for t in tickers if t in results_map]
