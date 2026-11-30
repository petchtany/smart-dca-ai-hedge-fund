"""Unit tests for smart_dca reliability, security, market data, FX, backtesting, and HTML report generation."""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from smart_dca import backtest, market_data, report, server, storage


def _make_ohlcv(prices: list[float], start: str = "2023-01-02", low_mult: float = 0.98, high_mult: float = 1.02) -> pd.DataFrame:
    dates = pd.bdate_range(start=start, periods=len(prices))
    close = np.asarray(prices, dtype=float)
    return pd.DataFrame(
        {
            "Open": close,
            "High": close * high_mult,
            "Low": close * low_mult,
            "Close": close,
            "Volume": np.full(len(prices), 1_000_000.0),
        },
        index=dates,
    )


# ---------------------------------------------------------------------------
# 1. Storage: Safe Supabase Watchlist Sync
# ---------------------------------------------------------------------------

def test_supabase_watchlist_push_upserts_before_pruning(tmp_path: Path) -> None:
    calls: list[tuple[str, dict]] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(("POST", {"url": url, "json": json, "headers": headers}))
        return SimpleNamespace(status_code=201)

    def fake_delete(url, params=None, headers=None, timeout=None):
        calls.append(("DELETE", {"url": url, "params": params}))
        return SimpleNamespace(status_code=204)

    with patch("requests.get", return_value=SimpleNamespace(status_code=200, json=lambda: [])):
        st = storage.SmartDCAStore(
            db_path=tmp_path / "test.db",
            supabase_url="https://example.supabase.co",
            supabase_key="test-key",
        )

    with patch("requests.post", side_effect=fake_post), patch("requests.delete", side_effect=fake_delete):
        ok = st._push_watchlist_to_supabase({"added": ["NVDA", "PTT.BK"], "removed": ["TSLA"]})

    assert ok is True
    assert [c[0] for c in calls] == ["POST", "DELETE"]
    delete_filter = calls[1][1]["params"]["ticker"]
    assert delete_filter.startswith("not.in.(")
    for tkr in ('"NVDA"', '"PTT.BK"', '"TSLA"'):
        assert tkr in delete_filter


def test_supabase_watchlist_push_does_not_delete_when_upsert_fails(tmp_path: Path) -> None:
    delete_mock = MagicMock()

    with patch("requests.get", return_value=SimpleNamespace(status_code=200, json=lambda: [])):
        st = storage.SmartDCAStore(
            db_path=tmp_path / "test.db",
            supabase_url="https://example.supabase.co",
            supabase_key="test-key",
        )

    with (
        patch("requests.post", return_value=SimpleNamespace(status_code=500)),
        patch("requests.delete", delete_mock),
    ):
        ok = st._push_watchlist_to_supabase({"added": ["NVDA"], "removed": []})

    assert ok is False
    delete_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Server Security: Proxy IP extraction, Rate Limiter, Auth
# ---------------------------------------------------------------------------

def test_extract_client_ip_blocks_xff_spoofing() -> None:
    # Attacker sends fake leftmost IP; trusted reverse proxy appends real client IP at the right
    headers = {"X-Forwarded-For": "1.2.3.4, 203.0.113.55"}
    assert server.extract_client_ip(headers, "10.0.0.1", trust_proxy=True, trusted_hops=1) == "203.0.113.55"

    # With two trusted hops (e.g. CDN -> Render), picks second from right
    headers_2 = {"X-Forwarded-For": "9.9.9.9, 198.51.100.7, 10.0.0.2"}
    assert server.extract_client_ip(headers_2, "10.0.0.1", trust_proxy=True, trusted_hops=2) == "198.51.100.7"

    # When trust_proxy=False, ignore X-Forwarded-For completely
    assert server.extract_client_ip(headers, "127.0.0.1", trust_proxy=False) == "127.0.0.1"


def test_rate_limiter_and_auth() -> None:
    limiter = server.SlidingWindowRateLimiter(max_requests=2, window_sec=60)
    assert limiter.allow("203.0.113.1") is True
    assert limiter.allow("203.0.113.1") is True
    assert limiter.allow("203.0.113.1") is False
    assert limiter.allow("203.0.113.2") is True

    assert server.is_authorized_request({"X-API-Key": "secret123"}, expected_token="secret123") is True
    assert server.is_authorized_request({"Authorization": "Bearer secret123"}, expected_token="secret123") is True
    assert server.is_authorized_request({"X-API-Key": "wrong"}, expected_token="secret123") is False


# ---------------------------------------------------------------------------
# 3. Market Data: Single-ticker fallback, Circuit Breaker, Wilder RSI, Sector, FX
# ---------------------------------------------------------------------------

def test_batch_download_single_ticker_falls_back_to_direct_chart() -> None:
    expected_df = _make_ohlcv([100.0 + i for i in range(40)])

    fake_ticker = MagicMock()
    fake_ticker.history.return_value = pd.DataFrame()

    with (
        patch("smart_dca.market_data.yf.Ticker", return_value=fake_ticker),
        patch("smart_dca.market_data._fetch_chart_direct", return_value=expected_df) as direct_mock,
    ):
        frames = market_data._batch_download_ohlcv(["NVDA"], period="1y")

    assert "NVDA" in frames
    assert len(frames["NVDA"]) == 40
    direct_mock.assert_called_once_with("NVDA", period="1y", auto_adjust=False)


def test_fetch_chart_direct_url_encodes_ticker() -> None:
    captured_urls: list[str] = []

    def fake_get(url, params=None, headers=None, timeout=None):
        captured_urls.append(url)
        return SimpleNamespace(status_code=404, json=lambda: {})

    with patch("requests.get", side_effect=fake_get):
        res = market_data._fetch_chart_direct("^VIX", period="1y")

    assert res is None
    assert len(captured_urls) == 1
    assert captured_urls[0].endswith("/%5EVIX")


def test_crumb_circuit_breaker_does_not_trip_on_single_partial_ticker(tmp_path: Path) -> None:
    market_data._reset_crumb_breaker()
    st = storage.SmartDCAStore(db_path=tmp_path / "cb.db", supabase_url="", supabase_key="", github_token="", gist_id="")

    def make_fake_ticker(symbol: str):
        t = MagicMock()
        if symbol == "PARTIAL_ETF":
            # Non-empty dict without forwardPE/longName (e.g. odd ticker/ETF)
            t.info = {"symbol": "PARTIAL_ETF", "quoteType": "ETF"}
        else:
            t.info = {"longName": "NVIDIA Corp", "sector": "Technology", "forwardPE": 28.0, "currency": "USD"}
            t.news = []
            t.calendar = None
            t.quarterly_income_stmt = None
            t.earnings_history = None
        return t

    with patch("smart_dca.market_data.yf.Ticker", side_effect=make_fake_ticker):
        f1 = market_data._fetch_fundamentals_for_ticker("PARTIAL_ETF", store=st)
        f2 = market_data._fetch_fundamentals_for_ticker("NVDA", store=st)

    assert f1["sector"] == "Unknown"
    assert f2["company_name"] == "NVIDIA Corp"
    assert f2["forward_pe"] == 28.0


def test_crumb_circuit_breaker_trips_on_429_error(tmp_path: Path) -> None:
    market_data._reset_crumb_breaker()
    st = storage.SmartDCAStore(db_path=tmp_path / "cb429.db", supabase_url="", supabase_key="", github_token="", gist_id="")

    bad_ticker = MagicMock()
    type(bad_ticker).info = property(lambda self: (_ for _ in ()).throw(RuntimeError("HTTP 429 Too Many Requests")))

    with patch("smart_dca.market_data.yf.Ticker", return_value=bad_ticker) as ticker_cls:
        f1 = market_data._fetch_fundamentals_for_ticker("AAPL", store=st)
        # Second call should short-circuit without calling yf.Ticker again
        f2 = market_data._fetch_fundamentals_for_ticker("MSFT", store=st)

    assert f1["sector"] == "Unknown"
    assert f2["sector"] == "Unknown"
    assert ticker_cls.call_count == 1
    market_data._reset_crumb_breaker()


def test_compute_wilder_rsi_accuracy() -> None:
    # Monotonically rising prices -> RSI = 100
    rising = pd.Series([100.0 + i for i in range(30)])
    rsi_up = market_data.compute_wilder_rsi(rising, period=14)
    assert float(rsi_up.iloc[-1]) == pytest.approx(100.0)

    # Flat prices -> RSI = 50
    flat = pd.Series([100.0] * 30)
    rsi_flat = market_data.compute_wilder_rsi(flat, period=14)
    assert float(rsi_flat.iloc[-1]) == pytest.approx(50.0)

    # Wilder's smoothing differs from naive SMA on oscillating data and stays bounded [0, 100]
    osc = pd.Series([100, 102, 101, 105, 103, 106, 104, 108, 102, 99, 97, 101, 103, 100, 98, 96, 99, 102, 101, 104], dtype=float)
    rsi_wilder = market_data.compute_wilder_rsi(osc, period=14)
    val = float(rsi_wilder.iloc[-1])
    assert 0.0 <= val <= 100.0


def test_default_sector_is_unknown_in_compute_dip_metrics() -> None:
    df = _make_ohlcv([35.0 + 0.1 * np.sin(i / 5.0) for i in range(80)])
    res = market_data.compute_dip_metrics("PTT.BK", df, {"company_name": "PTT PCL", "currency": "THB", "currency_symbol": "฿"})
    assert res is not None
    assert res["sector"] == "Unknown"


def test_get_fx_rates_supports_multiple_currencies(tmp_path: Path) -> None:
    st = storage.SmartDCAStore(db_path=tmp_path / "fx.db", supabase_url="", supabase_key="", github_token="", gist_id="")
    st.set_fx_rate("USDTHB", 34.25)
    st.set_fx_rate("USDJPY", 151.5)
    st.set_fx_rate("USDHKD", 7.78)

    rates = market_data.get_fx_rates(["USD", "THB", "JPY", "HKD"], store=st)
    assert rates["USD"] == 1.0
    assert rates["THB"] == 34.25
    assert rates["JPY"] == 151.5
    assert rates["HKD"] == 7.78


# ---------------------------------------------------------------------------
# 4. Backtest Engine: XIRR, TWRR MaxDD, 3-Tier Limit Ladder, Benchmark
# ---------------------------------------------------------------------------

def test_compute_xirr_known_return() -> None:
    # Invest $1000, get $1100 exactly 365 days later -> +10.00%/yr
    cfs = [(date(2024, 1, 1), -1000.0), (date(2024, 12, 31), 1100.0)]
    xirr = backtest.compute_xirr(cfs)
    assert xirr is not None
    assert xirr == pytest.approx(10.0, abs=0.05)


def test_backtest_twrr_max_drawdown_not_masked_by_inflows() -> None:
    # 60 warm-up days at $100, then 60 days rising to $100, then drop 50% to $50 and hold
    prices = [100.0] * 100 + list(np.linspace(100.0, 50.0, 40)) + [50.0] * 40
    df = _make_ohlcv(prices, start="2023-01-02", low_mult=0.99, high_mult=1.01)

    res = backtest.backtest_ticker_dca("TEST", df, monthly_budget=1000.0, fee_bps=0.0, cash_annual_yield=0.0)
    assert res is not None
    # True TWRR MaxDD for Fixed DCA on a -50% crash must be ~ -50% (not masked by monthly cash inflows!)
    assert res["fixed_max_dd_pct"] == pytest.approx(-50.0, abs=1.5)
    # Output must be cleanly JSON-serializable
    json.dumps(res)


def test_backtest_limit_ladder_fills_and_benchmark() -> None:
    # Oscillating market with realistic pullbacks so limit tiers get triggered
    rng = np.random.default_rng(42)
    t = np.arange(320)
    prices = 100.0 * np.exp(0.0005 * t + 0.14 * np.sin(t / 15.0) + rng.normal(0, 0.005, size=len(t)))
    df_stock = _make_ohlcv(prices.tolist(), start="2023-01-02", low_mult=0.96, high_mult=1.03)
    df_bench = _make_ohlcv((4000.0 * np.exp(0.0003 * t)).tolist(), start="2023-01-02", low_mult=0.99, high_mult=1.01)

    with patch("smart_dca.backtest._batch_download_ohlcv", return_value={"NVDA": df_stock, "^GSPC": df_bench}):
        bt = backtest.run_portfolio_backtest(["NVDA"], period="2y", monthly_budget_per_ticker=1000.0)

    assert bt["summary"]["count"] == 1
    row = bt["tickers"][0]
    assert row["dip_deployments"] > 0
    assert row["fixed_xirr_pct"] is not None
    assert row["smart_xirr_pct"] is not None
    assert bt["benchmark"] is not None
    assert bt["benchmark"]["ticker"] == "^GSPC"
    assert bt["assumptions"]["fee_bps"] == backtest.DEFAULT_FEE_BPS
    json.dumps(bt)


# ---------------------------------------------------------------------------
# 5. Report: Multi-currency FX rates & Backtest XIRR/Benchmark rendering
# ---------------------------------------------------------------------------

def test_generate_html_report_embeds_fx_rates_and_backtest_fields(tmp_path: Path) -> None:
    df = _make_ohlcv([1500.0 + i * 2.0 for i in range(80)])
    metrics = market_data.compute_dip_metrics(
        "7203.T",
        df,
        {"company_name": "Toyota Motor", "sector": "Consumer Cyclical", "currency": "JPY", "currency_symbol": "¥"},
    )
    assert metrics is not None
    metrics["cio_advice"] = {"verdict_headline": "ทยอยสะสม", "dip_vs_trap_analysis": "พื้นฐานแกร่ง"}

    with patch.object(report, "ROOT_DIR", tmp_path):
        out = report.generate_html_report(
            [metrics],
            {},
            {},
            None,
            fx_usd_thb=34.5,
            fx_rates={"USD": 1.0, "THB": 34.5, "JPY": 152.0},
        )

    html = out.read_text(encoding="utf-8")
    assert "LIVE_FX_RATES" in html
    assert '"JPY": 152.0' in html
    assert "btBenchBox" in html
    assert "TWRR Max Drawdown" in html
    assert f'integrity="{report.LIGHTWEIGHT_CHARTS_SRI}"' in html
    assert 'crossorigin="anonymous"' in html
    assert 'id="tokenModal"' in html
    assert 'type="password" id="adminTokenInput"' in html
    assert 'class="disclaimer-footer"' in html
    assert "prompt('กรุณากรอก Admin Token" not in html
    assert "apiConnectErrorMessage" in html


# ---------------------------------------------------------------------------
# 6. Gemini Cooldown, FX Stale Fallback, Backtest Cache, Gzip & Cold-Start HTTP
# ---------------------------------------------------------------------------

def test_google_rotating_llm_cooldown_expires() -> None:
    from hedge_fund.llm import client as llm_client

    with llm_client._GOOGLE_LOCK:
        llm_client._GOOGLE_COOLDOWN_UNTIL.clear()

    llm_client._google_cooldown("gemini-2.5-flash", 60.0, now=1000.0)
    with llm_client._GOOGLE_LOCK:
        assert "gemini-2.5-flash" in llm_client._google_cooling_models(now=1030.0)
        # After 60s cooldown expires, model is automatically restored
        assert "gemini-2.5-flash" not in llm_client._google_cooling_models(now=1061.0)


def test_fx_rate_prefers_last_known_good_over_hardcoded_default(tmp_path: Path) -> None:
    st = storage.SmartDCAStore(db_path=tmp_path / "fx_stale.db", supabase_url="", supabase_key="", github_token="", gist_id="")
    # Insert an expired live rate (older than 1h TTL) distinct from DEFAULT_FX_USD_THB (34.5)
    with st._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO fx_cache (pair, rate, updated_at) VALUES (?, ?, ?)",
            ("USDTHB", 31.85, 1.0),
        )

    fake_ticker = MagicMock()
    fake_ticker.history.side_effect = RuntimeError("network down")
    with (
        patch("smart_dca.market_data.yf.Ticker", return_value=fake_ticker),
        patch("smart_dca.market_data._fetch_chart_direct", return_value=None),
    ):
        rate = market_data.get_fx_rate_to_usd("THB", store=st)

    assert rate == 31.85


def test_backtest_cache_hits_expires_and_skips_empty() -> None:
    server.clear_backtest_cache()
    sample = {"period": "3y", "tickers": [{"ticker": "NVDA"}], "summary": {"count": 1}}

    with patch("smart_dca.server.run_portfolio_backtest", return_value=sample) as bt_mock:
        res1, hit1 = server.get_backtest_cached(["NVDA", "AAPL"], "3y", ttl_sec=60.0, now=100.0)
        res2, hit2 = server.get_backtest_cached(["AAPL", "NVDA"], "3y", ttl_sec=60.0, now=120.0)
        res3, hit3 = server.get_backtest_cached(["NVDA", "AAPL"], "3y", ttl_sec=60.0, now=200.0)

    assert hit1 is False and hit2 is True and hit3 is False
    assert res1 == res2 == res3 == sample
    assert bt_mock.call_count == 2

    # Empty results must not be cached
    server.clear_backtest_cache()
    empty = {"period": "3y", "tickers": [], "summary": {}}
    with patch("smart_dca.server.run_portfolio_backtest", return_value=empty) as empty_mock:
        _, h1 = server.get_backtest_cached(["NVDA"], "3y", ttl_sec=60.0, now=100.0)
        _, h2 = server.get_backtest_cached(["NVDA"], "3y", ttl_sec=60.0, now=110.0)
    assert h1 is False and h2 is False
    assert empty_mock.call_count == 2
    server.clear_backtest_cache()


def test_maybe_gzip_compression() -> None:
    payload = ("Smart DCA Dashboard " * 200).encode("utf-8")
    compressed, was_gz = server.maybe_gzip(payload, "gzip, deflate, br")
    assert was_gz is True
    assert len(compressed) < len(payload)

    plain, was_gz2 = server.maybe_gzip(payload, "identity")
    assert was_gz2 is False
    assert plain == payload

    small, was_gz3 = server.maybe_gzip(b"tiny", "gzip")
    assert was_gz3 is False
    assert small == b"tiny"


def test_http_cold_start_non_blocking_gzip_and_cached_backtest(tmp_path: Path) -> None:
    import threading
    import requests as req

    server.clear_backtest_cache()
    srv = server.create_api_server(host="127.0.0.1", port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        bg_mock = MagicMock(return_value=True)

        # 1. Missing trade_plan.html -> non-blocking 503 + triggers background refresh
        with (
            patch("smart_dca.server.ROOT_DIR", tmp_path),
            patch("smart_dca.server.PROTECT_READ", False),
            patch("smart_dca.server.trigger_background_refresh", bg_mock),
        ):
            r_cold = req.get(f"{base}/", timeout=5)
            assert r_cold.status_code == 503
            assert r_cold.headers.get("Retry-After") == "8"
            bg_mock.assert_called_once()

        # 2. Existing trade_plan.html -> 200 with gzip encoding
        (tmp_path / "trade_plan.html").write_text("<html><body>" + ("Smart DCA " * 300) + "</body></html>", encoding="utf-8")
        with (
            patch("smart_dca.server.ROOT_DIR", tmp_path),
            patch("smart_dca.server.PROTECT_READ", False),
        ):
            r_warm = req.get(f"{base}/", headers={"Accept-Encoding": "gzip"}, timeout=5)
            assert r_warm.status_code == 200
            assert r_warm.headers.get("Content-Encoding") == "gzip"
            assert "Smart DCA" in r_warm.text

        # 3. /api/backtest serves from TTL cache on second call
        fake_bt = {"period": "2y", "tickers": [{"ticker": "NVDA", "alpha_pct": 4.2}], "summary": {"count": 1}}
        with (
            patch("smart_dca.server.PROTECT_READ", False),
            patch("smart_dca.server.load_latest_fund_signals", return_value=(None, ["NVDA"], {}, {})),
            patch("smart_dca.server.run_portfolio_backtest", return_value=fake_bt) as bt_fn,
        ):
            b1 = req.get(f"{base}/api/backtest?period=2y", timeout=5)
            b2 = req.get(f"{base}/api/backtest?period=2y", timeout=5)
            assert b1.status_code == 200 and b1.json()["cached"] is False
            assert b2.status_code == 200 and b2.json()["cached"] is True
            assert bt_fn.call_count == 1
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
        server.clear_backtest_cache()


# ---------------------------------------------------------------------------
# 7. HTTP Integration: /api/refresh error handling & exact POST routing
# ---------------------------------------------------------------------------

def test_http_post_refresh_failure_and_exact_routing() -> None:
    import threading
    import requests as req

    srv = server.create_api_server(host="127.0.0.1", port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with patch("smart_dca.server.ADMIN_TOKEN", ""), patch("smart_dca.server.sync_report_quietly", return_value=None):
            r_fail = req.post(f"{base}/api/refresh", json={}, timeout=5)
            assert r_fail.status_code == 503
            assert r_fail.json()["ok"] is False

            # Exact path matching: /api/add-extra must return 404 (not match /api/add)
            r_404 = req.post(f"{base}/api/add-extra", json={"tickers": "AAPL"}, timeout=5)
            assert r_404.status_code == 404

        with patch("smart_dca.server.ADMIN_TOKEN", ""), patch(
            "smart_dca.server.sync_report_quietly", return_value=Path("trade_plan.html")
        ):
            r_ok = req.post(f"{base}/api/refresh", json={}, timeout=5)
            assert r_ok.status_code == 200
            assert r_ok.json()["ok"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 8. Strategy Upgrades 1-7: Core+Reserve, ATR Tiers, Macro/Earnings, Quality Gate,
#    Sector P/E, Portfolio Concentration/Correlation, Trim & CIO Bear Case
# ---------------------------------------------------------------------------

def test_backtest_reserve_cap_eliminates_cash_drag() -> None:
    # Steady bull trend where old strategy left 60-74% uninvested cash
    prices = [100.0 * (1.0012 ** i) for i in range(360)]
    df = _make_ohlcv(prices, start="2023-01-02", low_mult=0.995, high_mult=1.005)
    res = backtest.backtest_ticker_dca("BULL", df, monthly_budget=1000.0, max_reserve_months=2.0)
    assert res is not None
    # Uninvested cash must stay near/below the 2-month cap (<= 3000 with small yield/unfilled slice), NOT 60%+
    assert res["smart_cash_remaining"] <= 3500.0
    assert (res["smart_cash_remaining"] / res["total_contributed"]) < 0.25


def test_atr_scales_support_tiers_to_volatility() -> None:
    common = dict(close=100.0, high_52w=110.0, low_52w=85.0, low_60d=92.0, ema50=98.0, ema100=95.0, ema200=90.0)
    low_vol = market_data.compute_support_tiers(**common, atr=1.0)
    high_vol = market_data.compute_support_tiers(**common, atr=6.0)

    assert low_vol["tier1_price"] > low_vol["tier2_price"] > low_vol["tier3_price"] > 0
    assert high_vol["tier1_price"] > high_vol["tier2_price"] > high_vol["tier3_price"] > 0
    # High-volatility stock must have wider spacing between tiers than low-volatility stock
    low_gap = low_vol["tier1_price"] - low_vol["tier3_price"]
    high_gap = high_vol["tier1_price"] - high_vol["tier3_price"]
    assert high_gap > low_gap


def test_macro_and_earnings_guard_adjust_allocation_profile() -> None:
    mult_neutral, sp_neutral = market_data.get_dca_allocation_profile(60, macro_regime="NEUTRAL")
    mult_fear, sp_fear = market_data.get_dca_allocation_profile(60, macro_regime="EXTREME_FEAR")
    mult_greed, sp_greed = market_data.get_dca_allocation_profile(60, macro_regime="GREED_OVERHEATED")
    _, sp_earn = market_data.get_dca_allocation_profile(60, macro_regime="NEUTRAL", days_to_earnings=3)

    assert mult_fear > mult_neutral > mult_greed
    assert sp_fear[0] > sp_neutral[0] > sp_greed[0]
    # Earnings guard within 7 days cuts Buy-Now in half and shifts to Limit Tiers
    assert sp_earn[0] == pytest.approx(sp_neutral[0] * 0.5, abs=0.01)
    assert sum(sp_earn) == pytest.approx(1.0, abs=0.01)


def test_quality_score_and_value_trap_gate() -> None:
    # Crashing stock (-40% from high) with deteriorating fundamentals -> must trigger VALUE_TRAP gate
    prices = [100.0] * 40 + list(np.linspace(100.0, 58.0, 40))
    df = _make_ohlcv(prices)
    trap_fund = {
        "company_name": "TrapCo",
        "sector": "Technology",
        "rev_growth": -0.15,
        "earn_growth": -0.35,
        "roe": -0.10,
        "op_margin": -0.08,
        "fcf": -5e8,
        "debt_to_eq": 320.0,
        "eps_surprises": [{"beat": False}, {"beat": False}, {"beat": False}, {"beat": True}],
    }
    res_trap = market_data.compute_dip_metrics("TRAP", df, trap_fund)
    assert res_trap is not None
    assert res_trap["quality_gate"] == "VALUE_TRAP"
    assert res_trap["dca_mult_num"] == 0.5
    assert res_trap["dip_score"] <= 55

    # Strong compounder -> HIGH_QUALITY + Rule of 40
    good_fund = {
        "company_name": "Compounder Inc",
        "sector": "Technology",
        "rev_growth": 0.30,
        "earn_growth": 0.35,
        "roe": 0.35,
        "gross_margin": 0.72,
        "op_margin": 0.35,
        "fcf": 1e10,
        "debt_to_eq": 35.0,
        "eps_surprises": [{"beat": True}, {"beat": True}, {"beat": True}, {"beat": True}],
    }
    q = market_data.compute_quality_score(good_fund)
    assert q["quality_gate"] == "HIGH_QUALITY"
    assert q["quality_score"] >= 80
    assert q["rule_of_40"] == pytest.approx(65.0)


def test_sector_relative_pe_valuation() -> None:
    df = _make_ohlcv([100.0 + 0.5 * np.sin(i / 4.0) for i in range(80)])
    base = {"company_name": "X", "forward_pe": 20.0}
    res_tech = market_data.compute_dip_metrics("TECHX", df, {**base, "sector": "Technology"})
    res_energy = market_data.compute_dip_metrics("ENRGX", df, {**base, "sector": "Energy"})
    assert res_tech is not None and res_energy is not None
    # Forward P/E 20x is cheap for Technology (bench 28x) but expensive for Energy (bench 12x)
    assert res_tech["pe_vs_sector"] < 1.0
    assert res_energy["pe_vs_sector"] > 1.5
    assert res_tech["dip_score"] > res_energy["dip_score"]


def test_portfolio_analytics_and_trim_signal(tmp_path: Path) -> None:
    # Parabolic overbought stock above Wall St target -> triggers Trim signal
    parabolic = [100.0 * (1.008 ** i) for i in range(80)]
    df_hot = _make_ohlcv(parabolic)
    hot = market_data.compute_dip_metrics(
        "HOT",
        df_hot,
        {"company_name": "HotAI", "sector": "Technology", "target_mean": 150.0, "currency": "USD", "currency_symbol": "$"},
    )
    assert hot is not None
    assert hot["trim_signal"] is True
    assert hot["hit_status"] == "overheated"

    # Two highly correlated Tech stocks + one more Tech -> HIGH concentration & correlation warning
    rng = np.random.default_rng(7)
    shocks = rng.normal(0.001, 0.02, size=80)
    p1 = 100.0 * np.cumprod(1.0 + shocks)
    p2 = 200.0 * np.cumprod(1.0 + shocks * 0.95 + rng.normal(0, 0.003, size=80))
    m1 = market_data.compute_dip_metrics("NVDA", _make_ohlcv(p1.tolist()), {"company_name": "NVDA", "sector": "Technology"})
    m2 = market_data.compute_dip_metrics("AVGO", _make_ohlcv(p2.tolist()), {"company_name": "AVGO", "sector": "Technology"})
    assert m1 is not None and m2 is not None

    pa = market_data.compute_portfolio_analytics([hot, m1, m2])
    assert pa["top_sector"] == "Technology"
    assert pa["top_sector_pct"] == 100.0
    assert pa["risk_level"] == "HIGH"
    assert any("NVDA–AVGO" in p["pair"] for p in pa["high_corr_pairs"])
    assert len(pa["warnings"]) >= 2

    # CIO v4 fallback includes structured Bear Case, Verdict, and HTML report renders Risk Strip + Bear Case + Price at analysis
    from smart_dca import cio
    st = storage.SmartDCAStore(db_path=tmp_path / "cio.db", supabase_url="", supabase_key="", github_token="", gist_id="")
    with patch("smart_dca.cio.make_llm", side_effect=RuntimeError("offline")):
        hot["cio_advice"] = cio.generate_cio_thai_analysis(hot, [], force_refresh=True, store=st, portfolio_analytics=pa)
    assert hot["cio_advice"]["verdict"] in cio.VALID_VERDICTS
    assert hot["cio_advice"]["verdict"] == "WAIT"
    assert hot["cio_advice"]["confidence"] in cio.VALID_CONFIDENCE
    assert len(hot["cio_advice"]["bull_case"]) >= 2
    assert len(hot["cio_advice"]["bear_case"]) >= 2
    assert any("ร้อนแรง" in b for b in hot["cio_advice"]["bear_case"])
    assert hot["cio_advice"]["_meta"]["price_at_analysis"] == pytest.approx(hot["close"])

    with patch.object(report, "ROOT_DIR", tmp_path):
        out = report.generate_html_report([hot], {}, {}, None, portfolio_analytics=pa)
    html = out.read_text(encoding="utf-8")
    assert "risk-strip" in html
    assert "cio-bear-item" in html
    assert "ราคา ณ ตอนวิเคราะห์" in html
    assert "Quality" in html


# ---------------------------------------------------------------------------
# 9. Advanced Upgrades 1-4: Cross-Sectional Backtest, Holdings/Rebalance,
#    Institutional Fundamentals (FCF/Dilution/Dividend), Stabilization & FX Zone
# ---------------------------------------------------------------------------

def test_cross_sectional_backtest_zero_cash_drag() -> None:
    t = np.arange(320)
    p1 = 100.0 * np.exp(0.0008 * t + 0.12 * np.sin(t / 16.0))
    p2 = 100.0 * np.exp(0.0008 * t - 0.12 * np.sin(t / 16.0))
    frames = {
        "AAA": _make_ohlcv(p1.tolist(), start="2023-01-02"),
        "BBB": _make_ohlcv(p2.tolist(), start="2023-01-02"),
    }
    cs = backtest.backtest_portfolio_cross_sectional(frames, ["AAA", "BBB"], monthly_budget_per_ticker=1000.0)
    assert cs is not None
    assert cs["tickers_count"] == 2
    assert cs["cash_remaining"] == 0.0
    assert cs["fixed_xirr_pct"] is not None
    assert cs["smart_xirr_pct"] is not None
    # Opposite-phase oscillating stocks: cross-sectional tilting into dips should outperform equal-weight!
    assert cs["alpha_pct"] > 0.0
    json.dumps(cs)


def test_holdings_storage_enrichment_and_http_api(tmp_path: Path) -> None:
    import threading
    import requests as req

    st = storage.SmartDCAStore(db_path=tmp_path / "hold.db", supabase_url="", supabase_key="", github_token="", gist_id="")
    st.save_holdings(
        {
            "NVDA": {"shares": 100.0, "avg_cost": 100.0, "target_weight_pct": 50.0},
            "PTT.BK": {"shares": 3500.0, "avg_cost": 32.0, "target_weight_pct": 50.0},
        }
    )
    loaded = st.load_holdings()
    assert loaded["NVDA"]["shares"] == 100.0
    assert loaded["PTT.BK"]["target_weight_pct"] == 50.0

    # NVDA = 100 * $150 = $15,000 (83.3%); PTT.BK = 3500 * ฿30 / 35 = $3,000 (16.7%)
    results = [
        {"ticker": "NVDA", "close": 150.0, "currency": "USD"},
        {"ticker": "PTT.BK", "close": 30.0, "currency": "THB"},
    ]
    summary = market_data.enrich_with_holdings(results, loaded, fx_rates={"USD": 1.0, "THB": 35.0})
    assert summary["has_holdings"] is True
    assert summary["total_market_value_usd"] == pytest.approx(18000.0, abs=0.5)
    assert results[0]["rebalance_action"] == "TRIM_OVERWEIGHT"
    assert results[0]["holding_unrealized_pnl_pct"] == pytest.approx(50.0)
    assert results[1]["rebalance_action"] == "UNDERWEIGHT_BUY"

    # HTTP GET & POST /api/holdings
    srv = server.create_api_server(host="127.0.0.1", port=0)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with (
            patch("smart_dca.server.get_store", return_value=st),
            patch("smart_dca.server.ADMIN_TOKEN", ""),
            patch("smart_dca.server.PROTECT_READ", False),
            patch("smart_dca.server.sync_report_quietly", return_value=Path("trade_plan.html")),
        ):
            r_post = req.post(
                f"{base}/api/holdings",
                json={"holdings": [{"ticker": "NVDA", "shares": 25, "avg_cost": 110, "target_weight_pct": 40}]},
                timeout=5,
            )
            assert r_post.status_code == 200
            assert r_post.json()["ok"] is True

            r_get = req.get(f"{base}/api/holdings", timeout=5)
            assert r_get.status_code == 200
            assert r_get.json()["holdings"]["NVDA"]["shares"] == 25.0

            r_bad = req.post(
                f"{base}/api/holdings",
                json={"ticker": "NVDA", "shares": -5, "avg_cost": 100, "target_weight_pct": 10},
                timeout=5,
            )
            assert r_bad.status_code == 400
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_institutional_fundamentals_scoring() -> None:
    assert market_data._normalize_dividend_yield({"dividendYield": 6.5}) == pytest.approx(0.065)
    assert market_data._normalize_dividend_yield({"trailingAnnualDividendYield": 0.052}) == pytest.approx(0.052)

    df = _make_ohlcv([35.0 + 0.3 * np.sin(i / 5.0) for i in range(80)])
    # Shareholder-friendly dividend + buyback + high FCF yield stock
    good_val = {
        "company_name": "DivCo",
        "sector": "Energy",
        "rev_growth": 0.04,
        "earn_growth": 0.05,
        "roe": 0.14,
        "op_margin": 0.14,
        "fcf": 5e9,
        "market_cap": 7e10,
        "fcf_yield_pct": 7.1,
        "ev_to_ebitda": 8.5,
        "dividend_yield": 0.065,
        "payout_ratio": 0.55,
        "share_dilution_pct": -2.5,
    }
    # Heavily diluting stock with negative FCF yield
    diluting = {
        "company_name": "DiluteCo",
        "sector": "Energy",
        "rev_growth": 0.04,
        "earn_growth": 0.05,
        "roe": 0.14,
        "op_margin": 0.14,
        "fcf": -1e8,
        "fcf_yield_pct": -2.0,
        "ev_to_ebitda": 42.0,
        "share_dilution_pct": 5.5,
    }
    m_good = market_data.compute_dip_metrics("DIV", df, good_val)
    m_dil = market_data.compute_dip_metrics("DIL", df, diluting)
    assert m_good is not None and m_dil is not None
    assert m_good["quality_score"] > m_dil["quality_score"]
    assert m_good["dip_score"] > m_dil["dip_score"]
    assert any("Dilute" in f for f in m_dil["quality_red_flags"])


def test_stabilization_filter_and_fx_timing_zone(tmp_path: Path) -> None:
    # Steep plunge -> FALLING_KNIFE
    plunge = [100.0] * 50 + list(np.linspace(100.0, 62.0, 30))
    df_knife = _make_ohlcv(plunge, low_mult=0.985, high_mult=1.005)
    status_k, _ = market_data.compute_stabilization_status(df_knife, drawdown_pct=-38.0)
    assert status_k == "FALLING_KNIFE"

    _, sp_norm = market_data.get_dca_allocation_profile(75, stabilization_status="CONSOLIDATING")
    _, sp_knife = market_data.get_dca_allocation_profile(75, stabilization_status="FALLING_KNIFE")
    assert sp_knife[0] < sp_norm[0]

    # Plunge then bounce back above EMA20 -> STABILIZING_BASE
    rebound = [100.0] * 40 + list(np.linspace(100.0, 72.0, 25)) + list(np.linspace(73.0, 84.0, 15))
    df_base = _make_ohlcv(rebound)
    status_b, _ = market_data.compute_stabilization_status(df_base, drawdown_pct=-16.0)
    assert status_b == "STABILIZING_BASE"

    # USD/THB FX Timing Zone: strong THB (32.0 vs ~34.5 EMA200) -> THB_STRONG
    st = storage.SmartDCAStore(db_path=tmp_path / "fxz.db", supabase_url="", supabase_key="", github_token="", gist_id="")
    thb_strong_df = _make_ohlcv([35.0] * 180 + list(np.linspace(35.0, 31.8, 40)))
    with patch("smart_dca.market_data._batch_download_ohlcv", return_value={"THB=X": thb_strong_df}):
        fx_info = market_data.fetch_fx_timing_zone(force_refresh=True, store=st)
    assert fx_info["zone"] == "THB_STRONG"
    assert fx_info["dist_ema200_pct"] < -2.0

    # Verify HTML report embeds new UI blocks
    m = market_data.compute_dip_metrics("NVDA", df_base, {"company_name": "NVIDIA", "sector": "Technology", "fcf_yield_pct": 3.5})
    assert m is not None
    m["cio_advice"] = {"verdict_headline": "ทยอยสะสม", "bear_case_and_exit_trigger": "จับตางบ"}
    with patch.object(report, "ROOT_DIR", tmp_path):
        out = report.generate_html_report([m], {}, {}, None, fx_timing=fx_info)
    html = out.read_text(encoding="utf-8")
    assert "btCrossSectionalBox" in html
    assert "holdingsPanel" in html
    assert "FCF Yield" in html
    assert "บาทแข็ง" in html


# ---------------------------------------------------------------------------
# 10. Skeptical CIO Auditor v4, Currency Conversion, EPS Beat/Miss, Op Income
#     Anomaly Flags, Percentile Rank Calibration, ±5% Tier Labels & Validators
# ---------------------------------------------------------------------------

def test_adr_currency_conversion_tsm_twd_to_usd(tmp_path: Path) -> None:
    market_data._reset_crumb_breaker()
    st = storage.SmartDCAStore(db_path=tmp_path / "tsm.db", supabase_url="", supabase_key="", github_token="", gist_id="")

    cols = pd.to_datetime(["2025-12-31", "2025-09-30"])
    inc_df = pd.DataFrame(
        {
            cols[0]: [900_000_000_000.0, 420_000_000_000.0, 360_000_000_000.0],
            cols[1]: [800_000_000_000.0, 360_000_000_000.0, 310_000_000_000.0],
        },
        index=["Total Revenue", "Operating Income", "Net Income"],
    )

    fake_t = MagicMock()
    fake_t.info = {
        "longName": "Taiwan Semiconductor Manufacturing",
        "sector": "Technology",
        "industry": "Semiconductors",
        "currency": "USD",
        "financialCurrency": "TWD",
        "totalRevenue": 3_200_000_000_000.0,
        "freeCashflow": 960_000_000_000.0,
        "marketCap": 1_000_000_000_000.0,
        "forwardPE": 22.0,
    }
    fake_t.quarterly_income_stmt = inc_df
    fake_t.earnings_history = None
    fake_t.calendar = None
    fake_t.news = [{"content": {"title": "TSM ramps 2nm fabs"}}]

    with (
        patch("smart_dca.market_data.yf.Ticker", return_value=fake_t),
        patch("smart_dca.market_data.get_fx_rate_to_usd", side_effect=lambda c, store=None: 1.0 if c == "USD" else 32.0),
        patch("smart_dca.market_data._fetch_google_news_rss", return_value=[]),
    ):
        fund = market_data._fetch_fundamentals_for_ticker("TSM", force_refresh=True, store=st)

    assert fund["currency"] == "USD"
    assert fund["financial_currency"] == "TWD"
    assert fund["financial_currency_symbol"] == "$"
    assert fund["financial_currency_converted"] == "TWD->USD"
    # 900B TWD / 32 = 28.125B USD
    latest_q = fund["quarterly_trend"][-1]
    assert latest_q["revenue"] == pytest.approx(900e9 / 32.0, rel=1e-3)
    assert latest_q["operating_income"] == pytest.approx(420e9 / 32.0, rel=1e-3)
    assert fund["fcf"] == pytest.approx(960e9 / 32.0, rel=1e-3)
    assert fund["fcf_margin"] == pytest.approx(0.30, abs=0.01)


def test_compute_eps_surprise_consistent_formula_and_zero_neg_est() -> None:
    # Standard positive estimate: (actual - est) / |est| * 100
    pct1, diff1, beat1 = market_data.compute_eps_surprise(actual=2.20, estimate=2.00)
    assert beat1 is True
    assert pct1 == pytest.approx(10.0)
    assert diff1 == pytest.approx(0.20)

    # Negative estimate (e.g. IONQ): no exploding %, returns per-share diff instead
    pct_neg, diff_neg, beat_neg = market_data.compute_eps_surprise(actual=-0.10, estimate=-0.18)
    assert beat_neg is True
    assert pct_neg is None
    assert diff_neg == pytest.approx(0.08)

    # Near-zero estimate: avoids division blow-up
    pct_near, diff_near, _ = market_data.compute_eps_surprise(actual=0.04, estimate=0.01)
    assert pct_near is None
    assert diff_near == pytest.approx(0.03)


def test_quarterly_operating_income_and_anomaly_flags() -> None:
    cols = pd.to_datetime(["2025-12-31", "2025-09-30"])
    # Q4 has Net Income > 80% net margin & > 1.5x Op Income; Q3 has Net Margin < -100%
    inc_df = pd.DataFrame(
        {
            cols[0]: [100_000_000.0, 20_000_000.0, 95_000_000.0],
            cols[1]: [50_000_000.0, -30_000_000.0, -75_000_000.0],
        },
        index=["Total Revenue", "Operating Income", "Net Income"],
    )
    fake_t = MagicMock()
    fake_t.quarterly_income_stmt = inc_df
    trend, _ = market_data._extract_quarterly_trend_and_dilution(fake_t)
    assert len(trend) == 2
    assert trend[0]["operating_income"] == pytest.approx(-30_000_000.0)
    assert trend[0]["anomaly_flag"] is not None
    assert "-100%" in trend[0]["anomaly_flag"]
    assert trend[1]["operating_income"] == pytest.approx(20_000_000.0)
    assert trend[1]["anomaly_flag"] is not None
    assert "95.0%" in trend[1]["anomaly_flag"]
    assert "Operating Income" in trend[1]["anomaly_flag"]


def test_percentile_calibration_prevents_99_saturation_and_penalizes_risks() -> None:
    # Create 4 dipping stocks with different valuation / cyclical / earnings profiles
    dip_prices = [120.0] * 40 + list(np.linspace(120.0, 82.0, 40))
    df = _make_ohlcv(dip_prices)

    base = {
        "sector": "Technology",
        "rev_growth": 0.28,
        "earn_growth": 0.30,
        "roe": 0.32,
        "gross_margin": 0.65,
        "op_margin": 0.32,
        "fcf": 8e9,
        "debt_to_eq": 30.0,
        "forward_pe": 22.0,
        "peg_ratio": 1.1,
        "target_mean": 125.0,
    }
    clean = market_data.compute_dip_metrics("CLEAN", df, {**base, "company_name": "CleanTech"})
    rich_peg = market_data.compute_dip_metrics("RICH", df, {**base, "company_name": "RichTech", "peg_ratio": 3.2, "forward_pe": 48.0})
    near_earn = market_data.compute_dip_metrics("EARN", df, {**base, "company_name": "EarnSoon", "days_to_earnings": 10, "next_earnings_date": "2026-12-10"})
    cyc_peak = market_data.compute_dip_metrics(
        "MU", df, {**base, "company_name": "Micron", "industry": "Semiconductors", "forward_pe": 10.0, "op_margin": 0.35}
    )
    assert clean and rich_peg and near_earn and cyc_peak
    assert cyc_peak["is_cyclical"] is True
    assert near_earn["earnings_guard_active"] is True
    assert clean["raw_dip_score"] > rich_peg["raw_dip_score"]
    assert clean["raw_dip_score"] > near_earn["raw_dip_score"]
    assert clean["raw_dip_score"] > cyc_peak["raw_dip_score"]

    batch = [clean, rich_peg, near_earn, cyc_peak]
    market_data.apply_cross_sectional_percentile_scores(batch)
    scores = [x["dip_score"] for x in batch]
    assert max(scores) <= 94
    assert len(set(scores)) >= 3  # No multi-stock 99 saturation
    assert clean["dip_score"] > rich_peg["dip_score"]


def test_tier_reference_label_only_cites_levels_within_5_pct() -> None:
    refs = [
        ("Volume Node", 101.0),  # +1% from 100 -> INCLUDED
        ("Fib 38.2%", 96.5),     # -3.5% from 100 -> INCLUDED
        ("EMA 200", 75.0),       # -25% from 100 -> EXCLUDED
    ]
    lbl = market_data.build_tier_reference_label(100.0, refs, "$", close=108.0, atr=3.0, max_pct_diff=5.0)
    assert "Volume Node" in lbl
    assert "Fib 38.2%" in lbl
    assert "EMA 200" not in lbl

    # When nothing is within ±5%, falls back to ATR distance without citing far levels
    far_lbl = market_data.build_tier_reference_label(100.0, [("EMA 200", 70.0), ("Low 1 ปี", 60.0)], "$", close=110.0, atr=4.0, max_pct_diff=5.0)
    assert "EMA 200" not in far_lbl
    assert "Low 1 ปี" not in far_lbl
    assert "ATR" in far_lbl


def test_cio_validator_retries_on_hype_and_missing_bear_case(tmp_path: Path) -> None:
    from smart_dca import cio

    df = _make_ohlcv([100.0] * 40 + list(np.linspace(100.0, 86.0, 40)))
    info = market_data.compute_dip_metrics(
        "MU",
        df,
        {"company_name": "Micron", "sector": "Technology", "industry": "Semiconductors", "forward_pe": 11.0, "op_margin": 0.34, "headlines": []},
    )
    assert info is not None
    assert info["is_cyclical"] is True

    bad_resp = json.dumps(
        {
            "verdict": "ACCUMULATE",
            "confidence": "high",
            "headline": "โอกาสทองถูกมากซื้อเลย",
            "dip_cause": "ตลาดลง",
            "value_trap_check": ["ไม่ใช่ Value Trap แน่นอน"],
            "bull_case": ["โตดี"],
            "bear_case": [],
            "key_risks": ["ดอกเบี้ย"],
            "what_would_change_my_mind": "งบแย่",
            "dca_sizing_note": "ซื้อเลย",
            "data_quality_flags": [],
        },
        ensure_ascii=False,
    )
    good_resp = json.dumps(
        {
            "verdict": "ACCUMULATE_SMALL",
            "confidence": "low",
            "headline": "ทยอยสะสม MU ขนาดเล็กพร้อมเฝ้าระวังวัฏจักรหน่วยความจำ",
            "dip_cause": "ราคาปรับฐานตามกลุ่มเซมิคอนดักเตอร์ ไม่มีข้อมูลข่าว ผู้ใช้ควรตรวจเอง",
            "value_trap_check": [
                "ประมาณการกำไร: ไม่มีข้อมูล",
                "หุ้นวัฏจักร: Forward P/E ต่ำร่วมกับ margin สูงเป็นสัญญาณเตือนช่วงพีคของรอบ",
            ],
            "bull_case": ["อุปสงค์ HBM หนุนรายได้ระยะกลาง", "งบดุลและกระแสเงินสดแข็งแรงขึ้นในรอบนี้"],
            "bear_case": ["หากอุปทาน DRAM/HBM เพิ่มทัน margin อาจหดตัวแรง", "พอร์ตกระจุกตัวในกลุ่ม Technology เกิน 60%"],
            "key_risks": ["ไม่มีข้อมูลข่าว ผู้ใช้ควรตรวจเอง", "ความเสี่ยงวัฏจักรสินค้าโภคภัณฑ์และ US10Y"],
            "what_would_change_my_mind": "ถ้า Operating Margin ลดลง 2 ไตรมาสติดจะปรับเป็น WAIT",
            "dca_sizing_note": "ลดระดับจาก ACCUMULATE เป็น ACCUMULATE_SMALL เพราะกลุ่ม Technology เกิน 60%",
            "data_quality_flags": ["ไม่มีข้อมูลข่าว ผู้ใช้ควรตรวจเอง"],
        },
        ensure_ascii=False,
    )

    fake_llm = MagicMock()
    fake_llm.complete.side_effect = [bad_resp, good_resp]
    st = storage.SmartDCAStore(db_path=tmp_path / "val.db", supabase_url="", supabase_key="", github_token="", gist_id="")

    with patch("smart_dca.cio.make_llm", return_value=fake_llm):
        res = cio.generate_cio_thai_analysis(
            info,
            [],
            force_refresh=True,
            store=st,
            portfolio_sector_weights={"Technology": 75.0, "Energy": 25.0},
        )

    assert fake_llm.complete.call_count == 2
    assert res["verdict"] == "ACCUMULATE_SMALL"
    assert len(res["bear_case"]) >= 2
    assert res["_meta"]["refresh_reason"].startswith("retry_")


def test_batch_validator_caps_accumulate_ratio_at_70_percent(tmp_path: Path) -> None:
    from smart_dca import cio

    df = _make_ohlcv([100.0] * 40 + list(np.linspace(100.0, 84.0, 40)))
    items = []
    for idx, (tkr, sec, peg) in enumerate(
        [("AAA", "Healthcare", 1.0), ("BBB", "Industrials", 1.2), ("CCC", "Financial Services", 1.5), ("DDD", "Energy", 2.6)]
    ):
        m = market_data.compute_dip_metrics(tkr, df, {"company_name": tkr, "sector": sec, "peg_ratio": peg, "headlines": ["News headline"]})
        assert m is not None
        m["dip_score"] = 85 - idx * 5
        m["cio_advice"] = {
            "schema_version": 4,
            "verdict": "ACCUMULATE",
            "confidence": "medium",
            "headline": f"ทยอยสะสม {tkr}",
            "dip_cause": "ตลาดย่อ",
            "value_trap_check": ["ประมาณการกำไร: ไม่มีข้อมูล"],
            "bull_case": ["ข้อ 1", "ข้อ 2"],
            "bear_case": ["ข้อ 1", "ข้อ 2"],
            "key_risks": ["ข้อ 1", "ข้อ 2"],
            "what_would_change_my_mind": "งบหดตัว",
            "dca_sizing_note": "แบ่งไม้",
            "data_quality_flags": [],
            "_meta": {"fallback": True, "price_at_analysis": m["close"]},
        }
        items.append(m)

    st = storage.SmartDCAStore(db_path=tmp_path / "batch.db", supabase_url="", supabase_key="", github_token="", gist_id="")
    # 4/4 (100%) ACCUMULATE > 70% -> max allowed for n=4 is floor(2.8) = 2 -> must downgrade 2 weakest
    adjusted = cio.enforce_batch_accumulate_cap(items, {}, store=st)
    assert adjusted == 2
    acc_count = sum(1 for x in items if x["cio_advice"]["verdict"] == "ACCUMULATE")
    assert acc_count / len(items) <= 0.70
    assert items[3]["cio_advice"]["verdict"] == "ACCUMULATE_SMALL"


def test_report_renders_op_income_anomaly_eps_diff_and_tier_refs(tmp_path: Path) -> None:
    df = _make_ohlcv([120.0] * 40 + list(np.linspace(120.0, 95.0, 40)))
    m = market_data.compute_dip_metrics(
        "TSM",
        df,
        {
            "company_name": "TSMC",
            "sector": "Technology",
            "currency": "USD",
            "currency_symbol": "$",
            "financial_currency": "USD",
            "financial_currency_symbol": "$",
            "financial_currency_converted": "TWD→USD",
            "quarterly_trend": [
                {
                    "date": "2025-12-31",
                    "revenue": 25e9,
                    "operating_income": 10e9,
                    "net_income": 22e9,
                    "op_margin_pct": 40.0,
                    "net_margin_pct": 88.0,
                    "anomaly_flag": "Net Margin สูงผิดปกติ (>80% — อาจมีรายการพิเศษ)",
                }
            ],
            "eps_surprises": [
                {"date": "2025-12-31", "estimate": -0.15, "actual": -0.05, "surprise_pct": None, "surprise_diff": 0.10, "beat": True}
            ],
        },
    )
    assert m is not None
    m["cio_advice"] = {
        "schema_version": 4,
        "verdict": "ACCUMULATE_SMALL",
        "confidence": "medium",
        "headline": "ทยอยสะสม TSM ขนาดเล็ก",
        "dip_cause": "ตลาดปรับฐาน",
        "value_trap_check": ["ตรวจพบ Net Margin > 80% ให้ดู Operating Margin แทน"],
        "bull_case": ["รายได้โตดี", "ครองส่วนแบ่ง Foundry"],
        "bear_case": ["ความเสี่ยงภูมิรัฐศาสตร์", "วัฏจักร CapEx"],
        "key_risks": ["ข้อจำกัดส่งออก", "US10Y"],
        "what_would_change_my_mind": "งบหดตัว 2 ไตรมาสติด",
        "dca_sizing_note": "แบ่งไม้ตาม ATR",
        "data_quality_flags": ["แปลงงบ TWD→USD"],
        "_meta": {"price_at_analysis": 80.0, "as_of": "2026-11-30", "cached": False},
    }
    with patch.object(report, "ROOT_DIR", tmp_path):
        out = report.generate_html_report([m], {}, {}, None)
    html = out.read_text(encoding="utf-8")
    assert "แปลง TWD→USD" in html
    assert "กำไรดำเนินงาน" in html
    assert "Net Margin สูงผิดปกติ" in html
    assert "+$0.10/หุ้น" in html
    assert "ACCUMULATE_SMALL" in html
    assert "ราคา ณ ตอนวิเคราะห์: $80.00" in html
    assert "ราคาขยับ" in html
    assert "ข้อสังเกตคุณภาพข้อมูล" in html

