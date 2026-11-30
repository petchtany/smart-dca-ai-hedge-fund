"""Hardened HTTP API Server + Portfolio Sync Orchestrator (Auth, Rate Limit, Safe CORS, Validation, Sync Lock)."""

from __future__ import annotations

import base64
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import gzip
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import yfinance as yf

from .backtest import run_portfolio_backtest
from .cio import populate_cio_advices
from .config import (
    ADMIN_TOKEN,
    ALLOWED_ORIGIN,
    BACKTEST_CACHE_TTL_SEC,
    BIND_HOST,
    LOG_LEVEL,
    MAX_CONCURRENT_CONNECTIONS,
    MAX_PORTFOLIO_TICKERS,
    MAX_REQUEST_BODY_BYTES,
    MAX_TICKERS_PER_REQUEST,
    PAPER_DIR,
    PROTECT_READ,
    RATE_LIMIT_MAX_REQUESTS,
    RATE_LIMIT_WINDOW_SEC,
    ROOT_DIR,
    SOCKET_TIMEOUT_SEC,
    TRUSTED_PROXY_HOPS,
    TRUST_PROXY,
)
from .market_data import (
    _fetch_chart_direct,
    _read_text_safe,
    compute_portfolio_analytics,
    enrich_with_holdings,
    fetch_all_tickers_batch,
    fetch_fx_timing_zone,
    fetch_macro_radar,
    get_fx_rates,
    load_latest_fund_signals,
)
from .report import generate_html_report
from .storage import get_store

logger = logging.getLogger(__name__)
_SYNC_LOCK = threading.RLock()
_TICKER_RE = re.compile(r"^[A-Z0-9.\-^=]{1,15}$")


def configure_logging() -> None:
    """Configure structured logging for Smart DCA when no handler is attached yet."""
    root = logging.getLogger()
    if not root.handlers:
        level = getattr(logging, LOG_LEVEL, logging.INFO)
        logging.basicConfig(
            level=level,
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )


def extract_client_ip(
    headers: Any,
    peer_ip: str | None,
    trust_proxy: bool = TRUST_PROXY,
    trusted_hops: int = TRUSTED_PROXY_HOPS,
) -> str:
    """Extract client IP safely without trusting spoofable leftmost X-Forwarded-For values."""
    if trust_proxy:
        xff = (headers.get("X-Forwarded-For") or "").strip()
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if parts:
                hops = max(1, int(trusted_hops))
                return parts[-hops] if len(parts) >= hops else parts[0]
        x_real_ip = (headers.get("X-Real-IP") or "").strip()
        if x_real_ip:
            return x_real_ip
    return peer_ip or "unknown"


class SlidingWindowRateLimiter:
    """Thread-safe per-IP sliding-window rate limiter with automatic stale-IP pruning."""

    def __init__(
        self,
        max_requests: int = RATE_LIMIT_MAX_REQUESTS,
        window_sec: int = RATE_LIMIT_WINDOW_SEC,
        max_tracked_ips: int = 10_000,
    ) -> None:
        self.max_requests = max_requests
        self.window_sec = window_sec
        self.max_tracked_ips = max_tracked_ips
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self._ops = 0

    def allow(self, client_ip: str) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_sec
        with self._lock:
            self._ops += 1
            if self._ops % 200 == 0 or len(self._hits) >= self.max_tracked_ips:
                stale = [ip for ip, dq in self._hits.items() if not dq or dq[-1] < cutoff]
                for ip in stale:
                    del self._hits[ip]
                # Hard cap against extreme random-IP floods
                while len(self._hits) >= self.max_tracked_ips and client_ip not in self._hits:
                    oldest_ip = next(iter(self._hits))
                    del self._hits[oldest_ip]

            q = self._hits[client_ip]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer bounded by a semaphore to prevent Slowloris/thread exhaustion."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass: type, max_workers: int = MAX_CONCURRENT_CONNECTIONS) -> None:
        self._conn_sem = threading.Semaphore(max_workers)
        super().__init__(server_address, RequestHandlerClass)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(timeout=2.0):
            try:
                request.close()
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise


def validate_ticker(tkr: str) -> str | None:
    cleaned = tkr.upper().strip()
    if not cleaned or not _TICKER_RE.match(cleaned):
        return None
    return cleaned


def is_authorized_request(headers: Any, expected_token: str | None = None) -> bool:
    """Constant-time check for X-API-Key, Bearer token, or HTTP Basic Auth password when ADMIN_TOKEN is set."""
    token = expected_token if expected_token is not None else ADMIN_TOKEN
    if not token:
        return True
    provided = (headers.get("X-API-Key") or "").strip()
    if not provided:
        auth_hdr = (headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            provided = auth_hdr[7:].strip()
        elif auth_hdr.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8", errors="ignore")
                if ":" in decoded:
                    provided = decoded.split(":", 1)[1]
            except Exception:
                provided = ""
    if not provided:
        return False
    return hmac.compare_digest(provided, token)


def build_portfolio_snapshot(
    force_refresh: bool = False,
    force_fundamentals: bool = False,
    force_cio: bool = False,
    cli_tickers: list[str] | None = None,
) -> dict[str, Any]:
    """Fetch batch prices, split-cached fundamentals, live multi-currency FX rates, and smart-TTL CIO analyses."""
    store = get_store()
    if force_refresh:
        # Pull latest cloud updates (e.g. morning GitHub Actions fundamentals + CIO + holdings) before refreshing prices
        store.sync_from_cloud()
    fund_name, default_tickers, ai_weights, signals_by_ticker = load_latest_fund_signals(store=store)
    tickers = cli_tickers if cli_tickers else default_tickers
    macro = fetch_macro_radar(force_refresh=force_refresh, store=store)
    fx_timing = fetch_fx_timing_zone(force_refresh=force_refresh, store=store)
    results = fetch_all_tickers_batch(
        tickers,
        force_refresh=force_refresh,
        force_fundamentals=force_fundamentals,
        signals_by_ticker=signals_by_ticker,
        store=store,
        macro=macro,
    )
    currencies = {"USD", "THB"} | {str(r.get("currency") or "USD").upper() for r in results}
    fx_rates = get_fx_rates(currencies, force_refresh=force_refresh, store=store)
    fx_usd_thb = fx_rates.get("THB", 34.5)
    holdings = store.load_holdings()
    holdings_summary = enrich_with_holdings(results, holdings, fx_rates=fx_rates)
    portfolio_analytics = compute_portfolio_analytics(results)
    if results:
        populate_cio_advices(
            results,
            signals_by_ticker,
            force_refresh=force_cio,
            store=store,
            macro=macro,
            portfolio_analytics=portfolio_analytics,
            fx_timing=fx_timing,
        )
    return {
        "fund_name": fund_name,
        "tickers": tickers,
        "fx_usd_thb": fx_usd_thb,
        "fx_rates": fx_rates,
        "fx_timing": fx_timing,
        "macro": macro,
        "holdings": holdings,
        "holdings_summary": holdings_summary,
        "portfolio_analytics": portfolio_analytics,
        "ai_weights": ai_weights,
        "signals_by_ticker": signals_by_ticker,
        "results": results,
        "updated_at": datetime.now(timezone(timedelta(hours=7))).isoformat(timespec="seconds"),
    }


def sync_report_quietly(force_refresh: bool = False, force_cio: bool = False) -> Path | None:
    with _SYNC_LOCK:
        try:
            snap = build_portfolio_snapshot(force_refresh=force_refresh, force_cio=force_cio)
            if snap["results"]:
                return generate_html_report(
                    snap["results"],
                    snap["ai_weights"],
                    snap["signals_by_ticker"],
                    snap["fund_name"],
                    fx_usd_thb=snap["fx_usd_thb"],
                    fx_rates=snap.get("fx_rates"),
                    fx_timing=snap.get("fx_timing"),
                    macro=snap.get("macro"),
                    portfolio_analytics=snap.get("portfolio_analytics"),
                    holdings_summary=snap.get("holdings_summary"),
                )
            logger.warning("sync_report_quietly produced zero stock results")
        except Exception:
            logger.exception("Failed to sync Smart DCA report")
    return None


_BACKTEST_CACHE: dict[tuple[tuple[str, ...], str], tuple[float, dict[str, Any]]] = {}
_BACKTEST_LOCK = threading.Lock()
_BG_REFRESH_RUNNING = threading.Event()


def get_backtest_cached(
    tickers: list[str],
    period: str,
    ttl_sec: float = BACKTEST_CACHE_TTL_SEC,
    now: float | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return (backtest_result, cache_hit). Results are cached per (tickers, period) for `ttl_sec`.

    The lock is held while computing so concurrent identical requests don't each download 3-5y of history.
    """
    key = (tuple(sorted(set(tickers))), period)
    with _BACKTEST_LOCK:
        t = time.monotonic() if now is None else now
        cached = _BACKTEST_CACHE.get(key)
        if cached and (t - cached[0]) < ttl_sec:
            return cached[1], True
        result = run_portfolio_backtest(list(tickers), period=period)
        # Don't cache empty results (likely a transient Yahoo failure)
        if result.get("tickers"):
            for k in [k for k, (ts, _) in _BACKTEST_CACHE.items() if (t - ts) >= ttl_sec]:
                del _BACKTEST_CACHE[k]
            _BACKTEST_CACHE[key] = (t, result)
        return result, False


def clear_backtest_cache() -> None:
    with _BACKTEST_LOCK:
        _BACKTEST_CACHE.clear()


def trigger_background_refresh(force_refresh: bool = True) -> bool:
    """Regenerate the dashboard in a background thread. Returns False if a refresh is already running."""
    if _BG_REFRESH_RUNNING.is_set():
        return False
    _BG_REFRESH_RUNNING.set()

    def _run() -> None:
        try:
            sync_report_quietly(force_refresh=force_refresh)
        finally:
            _BG_REFRESH_RUNNING.clear()

    threading.Thread(target=_run, name="smart-dca-bg-refresh", daemon=True).start()
    return True


def maybe_gzip(data: bytes, accept_encoding: str | None, min_size: int = 1024) -> tuple[bytes, bool]:
    """Gzip-compress `data` when the client accepts gzip and the payload is large enough."""
    if len(data) < min_size or "gzip" not in (accept_encoding or "").lower():
        return data, False
    return gzip.compress(data, compresslevel=6), True


GENERATING_PAGE_HTML = """<!DOCTYPE html>
<html lang="th"><head><meta charset="utf-8"><meta http-equiv="refresh" content="8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Smart DCA — กำลังเตรียมข้อมูล</title>
<style>body{font-family:'Segoe UI',Tahoma,sans-serif;background:#090d16;color:#f1f5f9;display:flex;
align-items:center;justify-content:center;min-height:100vh;margin:0;text-align:center}
.box{max-width:420px;padding:24px}.muted{color:#94a3b8;font-size:14px}</style></head>
<body><div class="box"><h2>⏳ กำลังดึงราคาและวิเคราะห์หุ้น...</h2>
<p class="muted">ครั้งแรกอาจใช้เวลา 30–90 วินาที หน้านี้จะรีเฟรชอัตโนมัติ</p></div></body></html>
""".encode("utf-8")


def update_holdings_payload(payload: dict[str, Any]) -> tuple[bool, str, dict[str, dict[str, float]]]:
    """Validate and save user holdings & target weights (single ticker or full batch)."""
    import math

    def _valid_nonneg(val: Any, upper: float = 1e12) -> float | None:
        if val is None or val == "":
            return 0.0
        try:
            f = float(val)
            if math.isnan(f) or math.isinf(f) or f < 0 or f > upper:
                return None
            return f
        except (ValueError, TypeError):
            return None

    with _SYNC_LOCK:
        store = get_store()
        if isinstance(payload.get("holdings"), list):
            new_map: dict[str, dict[str, float]] = {}
            for item in payload["holdings"][:MAX_PORTFOLIO_TICKERS]:
                if not isinstance(item, dict):
                    continue
                tkr = validate_ticker(str(item.get("ticker") or ""))
                if not tkr:
                    return False, "รูปแบบชื่อหุ้นในพอร์ตไม่ถูกต้อง", {}
                sh = _valid_nonneg(item.get("shares"))
                ac = _valid_nonneg(item.get("avg_cost"))
                tw = _valid_nonneg(item.get("target_weight_pct"), upper=100.0)
                if sh is None or ac is None or tw is None:
                    return False, f"ตัวเลขพอร์ตของ {tkr} ไม่ถูกต้อง (ต้องเป็นค่าไม่ติดลบ)", {}
                new_map[tkr] = {"shares": sh, "avg_cost": ac, "target_weight_pct": tw}
            saved = store.save_holdings(new_map)
        else:
            tkr = validate_ticker(str(payload.get("ticker") or ""))
            if not tkr:
                return False, "กรุณาระบุชื่อหุ้นที่ถูกต้อง", {}
            sh = _valid_nonneg(payload.get("shares"))
            ac = _valid_nonneg(payload.get("avg_cost"))
            tw = _valid_nonneg(payload.get("target_weight_pct"), upper=100.0)
            if sh is None or ac is None or tw is None:
                return False, f"ตัวเลขพอร์ตของ {tkr} ไม่ถูกต้อง", {}
            saved = store.upsert_holding(tkr, sh, ac, tw)

        sync_report_quietly(force_refresh=False)
        return True, "บันทึกข้อมูลพอร์ตจริงและสัดส่วนเป้าหมายเรียบร้อยแล้ว", saved


def modify_portfolio_tickers(add: list[str] | None = None, remove: list[str] | None = None) -> tuple[bool, str]:
    """Validate and add/remove tickers from SQLite watchlist (and paper fund.yaml if present), then refresh report."""
    import yaml

    with _SYNC_LOCK:
        store = get_store()
        wl = store.load_watchlist()
        added_set = list(wl["added"])
        removed_set = set(wl["removed"])

        valid_added: list[str] = []
        if add:
            parsed_add: list[str] = []
            for raw_t in add:
                for tok in raw_t.replace(",", " ").split():
                    tkr = validate_ticker(tok)
                    if not tkr:
                        return False, f"รูปแบบชื่อหุ้น '{tok[:20]}' ไม่ถูกต้อง (ใช้ได้เฉพาะตัวอักษร ตัวเลข . - ^ =)"
                    parsed_add.append(tkr)
            if len(parsed_add) > MAX_TICKERS_PER_REQUEST:
                return False, f"เพิ่มหุ้นได้สูงสุดครั้งละ {MAX_TICKERS_PER_REQUEST} ตัว"

            _, current_tickers, _, _ = load_latest_fund_signals(store=store)
            if len(set(current_tickers) | set(parsed_add)) > MAX_PORTFOLIO_TICKERS:
                return False, f"พอร์ตมีหุ้นเกินขีดจำกัดสูงสุด ({MAX_PORTFOLIO_TICKERS} ตัว)"

            for tkr in parsed_add:
                df_check = yf.Ticker(tkr).history(period="1mo", interval="1d")
                if df_check is None or df_check.empty:
                    df_check = _fetch_chart_direct(tkr, period="1mo")
                if df_check is None or df_check.empty:
                    return False, f"ไม่พบข้อมูลหุ้น '{tkr}' บน Yahoo Finance (หากเป็นหุ้นไทยให้เติม .BK เช่น PTT.BK)"
                if tkr not in added_set:
                    added_set.append(tkr)
                removed_set.discard(tkr)
                valid_added.append(tkr)

        if remove:
            parsed_rem: list[str] = []
            for raw_t in remove:
                for tok in raw_t.replace(",", " ").split():
                    tkr = validate_ticker(tok)
                    if not tkr:
                        return False, f"รูปแบบชื่อหุ้น '{tok[:20]}' ไม่ถูกต้อง"
                    parsed_rem.append(tkr)
            for tkr in parsed_rem:
                if tkr in added_set:
                    added_set.remove(tkr)
                removed_set.add(tkr)

        wl["added"] = added_set
        wl["removed"] = sorted(removed_set)
        store.save_watchlist(wl)

        if PAPER_DIR.is_dir():
            for fund_dir in PAPER_DIR.iterdir():
                fy = fund_dir / "fund.yaml"
                if fy.is_file():
                    try:
                        ydata = yaml.safe_load(_read_text_safe(fy)) or {}
                        u = list(ydata.get("universe") or [])
                        for tkr in valid_added:
                            if tkr not in u:
                                u.append(tkr)
                        if remove:
                            for raw_t in remove:
                                for tok in raw_t.replace(",", " ").split():
                                    tkr = validate_ticker(tok)
                                    if tkr and tkr in u and len(u) > 1:
                                        u.remove(tkr)
                        ydata["universe"] = u
                        fy.write_text(yaml.safe_dump(ydata, sort_keys=False), encoding="utf-8")
                    except Exception:
                        pass

        sync_report_quietly(force_refresh=False)
        return True, "อัปเดตรายชื่อหุ้นและวิเคราะห์ด้วย AI เรียบร้อยแล้ว"


def create_api_server(host: str = BIND_HOST, port: int = 8765) -> BoundedThreadingHTTPServer:
    """Create a configured BoundedThreadingHTTPServer without starting the blocking loop."""
    configure_logging()
    limiter = SlidingWindowRateLimiter()
    actual_port = port

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            try:
                self.request.settimeout(SOCKET_TIMEOUT_SEC)
            except Exception:
                pass

        def log_message(self, format: str, *args) -> None:
            logger.info("%s - %s", self._client_ip(), format % args)

        def _client_ip(self) -> str:
            peer_ip = self.client_address[0] if self.client_address else None
            return extract_client_ip(self.headers, peer_ip, trust_proxy=TRUST_PROXY, trusted_hops=TRUSTED_PROXY_HOPS)

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://unpkg.com; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                "font-src https://fonts.gstatic.com; "
                "img-src 'self' data:; "
                "connect-src 'self' http://127.0.0.1:* http://localhost:*; "
                "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
            )

            origin = (self.headers.get("Origin") or "").strip()
            if ALLOWED_ORIGIN and origin == ALLOWED_ORIGIN:
                self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key, Authorization")
            elif origin in (f"http://127.0.0.1:{actual_port}", f"http://localhost:{actual_port}"):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key, Authorization")

        def _send_bytes(self, data: bytes, content_type: str, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
            body, gzipped = maybe_gzip(data, self.headers.get("Accept-Encoding"))
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Vary", "Accept-Encoding")
            if gzipped:
                self.send_header("Content-Encoding", "gzip")
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj: Any, status: int = 200) -> None:
            self._send_bytes(
                json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                "application/json; charset=utf-8",
                status=status,
            )

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self._send_security_headers()
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/api/health":
                st = get_store()
                self._send_json({
                    "ok": True,
                    "version": "4.1",
                    "auth_required": bool(ADMIN_TOKEN),
                    "protect_read": PROTECT_READ,
                    "supabase_sync": st.supabase_sync_enabled,
                    "gist_sync": st.gist_sync_enabled,
                })
                return

            if PROTECT_READ and ADMIN_TOKEN and not is_authorized_request(self.headers):
                self.send_response(401)
                self._send_security_headers()
                self.send_header("WWW-Authenticate", 'Basic realm="Smart DCA Dashboard"')
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Unauthorized")
                return

            if parsed.path == "/api/portfolio":
                include_candles = (qs.get("candles", ["0"])[0] == "1")
                force = (qs.get("refresh", ["0"])[0] == "1")
                if force:
                    if not is_authorized_request(self.headers):
                        self._send_json({"ok": False, "message": "Unauthorized"}, status=401)
                        return
                    if not limiter.allow(self._client_ip()):
                        self._send_json({"ok": False, "message": "Too many requests, please wait."}, status=429)
                        return
                snap = build_portfolio_snapshot(force_refresh=force)
                items = []
                for r in snap["results"]:
                    item = {k: v for k, v in r.items() if include_candles or k not in ("candles", "ema50_series", "ema200_series", "markers")}
                    items.append(item)
                self._send_json({
                    "ok": True,
                    "updated_at": snap["updated_at"],
                    "fx_usd_thb": snap["fx_usd_thb"],
                    "fx_rates": snap.get("fx_rates", {}),
                    "fx_timing": snap.get("fx_timing"),
                    "macro": snap.get("macro"),
                    "holdings": snap.get("holdings", {}),
                    "holdings_summary": snap.get("holdings_summary"),
                    "portfolio_analytics": snap.get("portfolio_analytics"),
                    "count": len(items),
                    "stocks": sorted(items, key=lambda x: x["dip_score"], reverse=True),
                })
                return

            if parsed.path == "/api/holdings":
                self._send_json({"ok": True, "holdings": get_store().load_holdings()})
                return

            if parsed.path == "/api/backtest":
                period = qs.get("period", ["3y"])[0]
                if period not in ("1y", "2y", "3y", "5y"):
                    period = "3y"
                _, tickers, _, _ = load_latest_fund_signals()
                key = (tuple(sorted(set(tickers))), period)
                with _BACKTEST_LOCK:
                    cached = _BACKTEST_CACHE.get(key)
                    is_warm = bool(cached and (time.monotonic() - cached[0]) < BACKTEST_CACHE_TTL_SEC)
                # Only rate-limit expensive cache misses
                if not is_warm and not limiter.allow(self._client_ip()):
                    self._send_json({"ok": False, "message": "Too many requests, please wait."}, status=429)
                    return
                bt, hit = get_backtest_cached(tickers, period)
                self._send_json({**bt, "cached": hit})
                return

            if parsed.path not in ("/", "/index.html"):
                self._send_json({"ok": False, "message": "Not found"}, status=404)
                return

            html_file = ROOT_DIR / "trade_plan.html"
            thai_tz = timezone(timedelta(hours=7))
            if not html_file.exists():
                # Never block the request on a full market-data + AI refresh (Render cold start timeouts)
                trigger_background_refresh(force_refresh=True)
                self._send_bytes(
                    GENERATING_PAGE_HTML,
                    "text/html; charset=utf-8",
                    status=503,
                    extra_headers={"Retry-After": "8", "Cache-Control": "no-store"},
                )
                return

            file_day = datetime.fromtimestamp(html_file.stat().st_mtime, tz=thai_tz).strftime("%Y-%m-%d")
            today_day = datetime.now(thai_tz).strftime("%Y-%m-%d")
            if file_day != today_day:
                # Serve yesterday's dashboard immediately; refresh happens in the background
                trigger_background_refresh(force_refresh=True)

            self._send_bytes(
                html_file.read_bytes(),
                "text/html; charset=utf-8",
                extra_headers={"Cache-Control": "no-cache"},
            )

        def do_POST(self) -> None:
            if not is_authorized_request(self.headers):
                self._send_json({"ok": False, "message": "Unauthorized: กรุณาระบุ Admin Token ที่ถูกต้อง"}, status=401)
                return

            if not limiter.allow(self._client_ip()):
                self._send_json({"ok": False, "message": "ส่งคำขอถี่เกินไป กรุณารอสักครู่แล้วลองใหม่"}, status=429)
                return

            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self._send_json({"ok": False, "message": "Invalid Content-Length"}, status=400)
                return

            if length < 0 or length > MAX_REQUEST_BODY_BYTES:
                self._send_json({"ok": False, "message": "Payload too large"}, status=413)
                return

            body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
            try:
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                self._send_json({"ok": False, "message": "Invalid JSON body"}, status=400)
                return

            req_path = urlparse(self.path).path
            raw_tickers = str(payload.get("tickers") or "")
            status_code = 200
            if req_path == "/api/add":
                ok, msg = modify_portfolio_tickers(add=[raw_tickers])
                status_code = 200 if ok else 400
            elif req_path == "/api/remove":
                ok, msg = modify_portfolio_tickers(remove=[raw_tickers])
                status_code = 200 if ok else 400
            elif req_path == "/api/holdings":
                ok, msg, saved = update_holdings_payload(payload)
                self._send_json({"ok": ok, "message": msg, "holdings": saved}, status=200 if ok else 400)
                return
            elif req_path == "/api/refresh":
                clear_backtest_cache()
                out_path = sync_report_quietly(force_refresh=True)
                if out_path is not None:
                    ok, msg = True, "อัปเดตราคาล่าสุดเรียบร้อยแล้ว"
                else:
                    ok, msg = False, "ไม่สามารถอัปเดตราคาล่าสุดได้ในขณะนี้ กรุณาลองใหม่อีกครั้ง"
                    status_code = 503
            else:
                self._send_json({"ok": False, "message": "Unknown endpoint"}, status=404)
                return

            self._send_json({"ok": ok, "message": msg}, status=status_code)

    server_inst = BoundedThreadingHTTPServer((host, actual_port), Handler)
    actual_port = server_inst.server_address[1]
    return server_inst


def serve_api(port: int = 8765) -> None:
    actual_port = int(os.environ.get("PORT", port))
    server_inst = create_api_server(host=BIND_HOST, port=actual_port)
    logger.info("Smart DCA Web API Server v4.1 (Hardened) running on %s:%s", BIND_HOST, actual_port)
    print(f"Smart DCA Web API Server v4.1 (Hardened) running on {BIND_HOST}:{actual_port} (Press Ctrl+C to stop)")
    server_inst.serve_forever()


def ensure_background_server(script_path: Path, port: int = 8765) -> bool:
    """Ensure the local API server on port 8765 is running in a detached background process."""
    import socket
    import subprocess

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return True

    try:
        py_exe = Path(sys.executable)
        pyw_exe = py_exe.with_name("pythonw.exe")
        exe_to_use = str(pyw_exe if pyw_exe.exists() else py_exe)
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        subprocess.Popen(
            [exe_to_use, str(script_path.resolve()), "--serve-only"],
            cwd=str(script_path.resolve().parent),
            creationflags=flags,
            close_fds=True,
        )
        time.sleep(0.6)
        return True
    except Exception:
        return False
