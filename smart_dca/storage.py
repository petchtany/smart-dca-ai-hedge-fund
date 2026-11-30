"""SQLite-backed persistent storage for watchlist, split caches, FX rates, and CIO analyses."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .config import (
    CACHE_DIR,
    CIO_CACHE_TTL_SEC,
    CIO_PRICE_DRIFT_PCT,
    DB_PATH,
    FUNDAMENTALS_CACHE_TTL_SEC,
    FX_CACHE_TTL_SEC,
    GITHUB_GIST_FILENAME,
    GITHUB_GIST_ID,
    GITHUB_TOKEN,
    LEGACY_CIO_CACHE_DIR,
    LEGACY_WATCHLIST_FILE,
    PRICE_CACHE_TTL_SEC,
    SUPABASE_KEY,
    SUPABASE_URL,
)

logger = logging.getLogger(__name__)
_DB_LOCK = threading.RLock()


class SmartDCAStore:
    """Thread-safe SQLite store with automatic migration from legacy JSON cache files."""

    def __init__(
        self,
        db_path: Path = DB_PATH,
        supabase_url: str | None = None,
        supabase_key: str | None = None,
        github_token: str | None = None,
        gist_id: str | None = None,
        gist_filename: str = GITHUB_GIST_FILENAME,
    ) -> None:
        self.db_path = db_path
        raw_sb_url = (SUPABASE_URL if supabase_url is None else supabase_url).strip().rstrip("/")
        if raw_sb_url.endswith("/rest/v1"):
            raw_sb_url = raw_sb_url[:-8].rstrip("/")
        self.supabase_url = raw_sb_url
        self.supabase_key = (SUPABASE_KEY if supabase_key is None else supabase_key).strip()
        self.github_token = GITHUB_TOKEN if github_token is None else github_token.strip()
        self.gist_id = GITHUB_GIST_ID if gist_id is None else gist_id.strip()
        self.gist_filename = gist_filename
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._migrate_legacy_files()
        if self.supabase_sync_enabled:
            self._pull_watchlist_from_supabase()
            self._pull_fundamentals_from_supabase()
            self._pull_cio_cache_from_supabase()
            self._pull_holdings_from_supabase()
        elif self.gist_sync_enabled:
            self._pull_watchlist_from_gist()

    @property
    def supabase_sync_enabled(self) -> bool:
        return bool(self.supabase_url and self.supabase_key)

    def sync_from_cloud(self) -> bool:
        """Pull latest watchlist, fundamentals, CIO caches, and holdings from Supabase (or Gist) into local SQLite."""
        if self.supabase_sync_enabled:
            ok_w = self._pull_watchlist_from_supabase()
            ok_f = self._pull_fundamentals_from_supabase()
            ok_c = self._pull_cio_cache_from_supabase()
            ok_h = self._pull_holdings_from_supabase()
            return ok_w or ok_f or ok_c or ok_h
        if self.gist_sync_enabled:
            return self._pull_watchlist_from_gist()
        return False

    @property
    def gist_sync_enabled(self) -> bool:
        return bool(self.github_token and self.gist_id)

    def _supabase_headers(self, prefer: str | None = None) -> dict[str, str]:
        hdrs = {
            "apikey": self.supabase_key,
            "Content-Type": "application/json",
        }
        # New Supabase sb_secret_/sb_publishable_ keys must NOT be sent as JWT Bearer tokens
        if self.supabase_key and not self.supabase_key.startswith(("sb_secret_", "sb_publishable_")):
            hdrs["Authorization"] = f"Bearer {self.supabase_key}"
        if prefer:
            hdrs["Prefer"] = prefer
        return hdrs

    @staticmethod
    def _iso_to_epoch(val: Any) -> float:
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str) and val:
            try:
                dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
                return dt.timestamp()
            except Exception:
                pass
        return time.time()

    def _pull_watchlist_from_supabase(self) -> bool:
        """Pull persistent watchlist from Supabase into local SQLite on startup."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            resp = requests.get(
                f"{self.supabase_url}/rest/v1/smart_dca_watchlist",
                params={"select": "ticker,status,updated_at", "order": "updated_at.asc"},
                headers=self._supabase_headers(),
                timeout=8,
            )
            if resp.status_code != 200:
                logger.warning("Supabase watchlist pull failed: HTTP %s", resp.status_code)
                return False
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                return False
            added = [str(r["ticker"]).upper().strip() for r in rows if r.get("status") == "added" and r.get("ticker")]
            removed = sorted(
                {str(r["ticker"]).upper().strip() for r in rows if r.get("status") == "removed" and r.get("ticker")}
            )
            self._write_watchlist_local({"added": added, "removed": removed})
            return True
        except Exception as exc:
            logger.warning("Supabase watchlist pull error: %s", exc)
            return False

    def _push_watchlist_to_supabase(self, wl: dict[str, list[str]]) -> bool:
        """Sync watchlist changes to Supabase safely (upsert first, then prune stale rows)."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            now_iso = datetime.now(timezone.utc).isoformat()
            rows_by_ticker: dict[str, dict[str, Any]] = {}
            for tkr in wl.get("added") or []:
                t = str(tkr).upper().strip()
                if t:
                    rows_by_ticker[t] = {"ticker": t, "status": "added", "updated_at": now_iso}
            for tkr in wl.get("removed") or []:
                t = str(tkr).upper().strip()
                if t:
                    rows_by_ticker[t] = {"ticker": t, "status": "removed", "updated_at": now_iso}

            rows = list(rows_by_ticker.values())
            url = f"{self.supabase_url}/rest/v1/smart_dca_watchlist"

            # 1. Upsert current state FIRST so a network failure never wipes the remote table.
            if rows:
                upsert_resp = requests.post(
                    url,
                    headers=self._supabase_headers(prefer="resolution=merge-duplicates"),
                    json=rows,
                    timeout=8,
                )
                if upsert_resp.status_code not in (200, 201, 204):
                    logger.warning(
                        "Supabase watchlist upsert failed (HTTP %s); aborting stale-row prune",
                        upsert_resp.status_code,
                    )
                    return False

                # 2. Prune only tickers no longer in the current watchlist.
                quoted = ",".join('"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"' for t in rows_by_ticker)
                del_resp = requests.delete(
                    url,
                    params={"ticker": f"not.in.({quoted})"},
                    headers=self._supabase_headers(),
                    timeout=8,
                )
                if del_resp.status_code not in (200, 204):
                    logger.warning("Supabase watchlist stale-row prune failed: HTTP %s", del_resp.status_code)
                    return False
                return True

            # Watchlist is intentionally empty: clear remote rows.
            del_resp = requests.delete(
                url,
                params={"ticker": "not.is.null"},
                headers=self._supabase_headers(),
                timeout=8,
            )
            if del_resp.status_code not in (200, 204):
                logger.warning("Supabase watchlist clear failed: HTTP %s", del_resp.status_code)
                return False
            return True
        except Exception as exc:
            logger.warning("Supabase watchlist push error: %s", exc)
            return False

    def _pull_fundamentals_from_supabase(self) -> bool:
        """Pull fundamentals cache from Supabase so cloud hosts (Render) avoid Yahoo crumb 429/401."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            resp = requests.get(
                f"{self.supabase_url}/rest/v1/smart_dca_fundamentals_cache",
                params={"select": "ticker,payload,updated_at"},
                headers=self._supabase_headers(),
                timeout=8,
            )
            if resp.status_code != 200:
                logger.warning("Supabase fundamentals pull failed: HTTP %s", resp.status_code)
                return False
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                return False
            with _DB_LOCK, self._connect() as conn:
                for r in rows:
                    tkr = str(r.get("ticker") or "").upper().strip()
                    payload = r.get("payload")
                    if not tkr or not isinstance(payload, dict):
                        continue
                    ts = self._iso_to_epoch(r.get("updated_at"))
                    conn.execute(
                        "INSERT OR REPLACE INTO fundamentals_cache (ticker, payload, updated_at) VALUES (?, ?, ?)",
                        (tkr, json.dumps(payload, ensure_ascii=False), ts),
                    )
            return True
        except Exception as exc:
            logger.warning("Supabase fundamentals pull error: %s", exc)
            return False

    def _push_fundamentals_to_supabase(self, ticker: str, data: dict[str, Any]) -> bool:
        """Upsert a ticker's fundamentals bundle into Supabase."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            row = {
                "ticker": ticker.upper().strip(),
                "payload": data,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            resp = requests.post(
                f"{self.supabase_url}/rest/v1/smart_dca_fundamentals_cache",
                headers=self._supabase_headers(prefer="resolution=merge-duplicates"),
                json=row,
                timeout=8,
            )
            if resp.status_code not in (200, 201, 204):
                logger.warning("Supabase fundamentals push failed for %s: HTTP %s", ticker, resp.status_code)
                return False
            return True
        except Exception as exc:
            logger.warning("Supabase fundamentals push error for %s: %s", ticker, exc)
            return False

    def _pull_cio_cache_from_supabase(self) -> bool:
        """Pull AI CIO analysis cache from Supabase into local SQLite so Render restarts stay warm."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            resp = requests.get(
                f"{self.supabase_url}/rest/v1/smart_dca_cio_cache",
                params={"select": "ticker,payload,price_at_analysis,updated_at"},
                headers=self._supabase_headers(),
                timeout=8,
            )
            if resp.status_code != 200:
                logger.warning("Supabase CIO cache pull failed: HTTP %s", resp.status_code)
                return False
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                return False
            with _DB_LOCK, self._connect() as conn:
                for r in rows:
                    tkr = str(r.get("ticker") or "").upper().strip()
                    payload = r.get("payload")
                    if not tkr or not isinstance(payload, dict) or not (payload.get("headline") or payload.get("verdict_headline")):
                        continue
                    price = r.get("price_at_analysis")
                    ts = self._iso_to_epoch(r.get("updated_at"))
                    conn.execute(
                        "INSERT OR REPLACE INTO cio_cache (ticker, payload, price_at_analysis, updated_at) VALUES (?, ?, ?, ?)",
                        (tkr, json.dumps(payload, ensure_ascii=False), price, ts),
                    )
            return True
        except Exception as exc:
            logger.warning("Supabase CIO cache pull error: %s", exc)
            return False

    def _push_cio_to_supabase(self, ticker: str, clean_advice: dict[str, Any], current_price: float | None) -> bool:
        """Upsert a single ticker's AI CIO analysis into Supabase."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            row = {
                "ticker": ticker.upper().strip(),
                "payload": clean_advice,
                "price_at_analysis": current_price,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            resp = requests.post(
                f"{self.supabase_url}/rest/v1/smart_dca_cio_cache",
                headers=self._supabase_headers(prefer="resolution=merge-duplicates"),
                json=row,
                timeout=8,
            )
            if resp.status_code not in (200, 201, 204):
                logger.warning("Supabase CIO push failed for %s: HTTP %s", ticker, resp.status_code)
                return False
            return True
        except Exception as exc:
            logger.warning("Supabase CIO push error for %s: %s", ticker, exc)
            return False

    def _pull_holdings_from_supabase(self) -> bool:
        """Best-effort pull of user holdings & target weights from Supabase `smart_dca_holdings`."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            resp = requests.get(
                f"{self.supabase_url}/rest/v1/smart_dca_holdings",
                params={"select": "ticker,shares,avg_cost,target_weight_pct,updated_at"},
                headers=self._supabase_headers(),
                timeout=8,
            )
            if resp.status_code != 200:
                logger.debug("Supabase holdings pull skipped/unavailable: HTTP %s", resp.status_code)
                return False
            rows = resp.json()
            if not isinstance(rows, list) or not rows:
                return False
            with _DB_LOCK, self._connect() as conn:
                for r in rows:
                    tkr = str(r.get("ticker") or "").upper().strip()
                    if not tkr:
                        continue
                    ts = self._iso_to_epoch(r.get("updated_at"))
                    conn.execute(
                        "INSERT OR REPLACE INTO holdings (ticker, shares, avg_cost, target_weight_pct, updated_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            tkr,
                            max(0.0, float(r.get("shares") or 0.0)),
                            max(0.0, float(r.get("avg_cost") or 0.0)),
                            max(0.0, min(100.0, float(r.get("target_weight_pct") or 0.0))),
                            ts,
                        ),
                    )
            return True
        except Exception as exc:
            logger.debug("Supabase holdings pull error: %s", exc)
            return False

    def _push_holdings_to_supabase(self, holdings: dict[str, dict[str, float]]) -> bool:
        """Best-effort upsert of user holdings & target weights into Supabase `smart_dca_holdings`."""
        if not self.supabase_sync_enabled:
            return False
        try:
            import requests

            now_iso = datetime.now(timezone.utc).isoformat()
            url = f"{self.supabase_url}/rest/v1/smart_dca_holdings"
            rows = [
                {
                    "ticker": tkr.upper().strip(),
                    "shares": max(0.0, float(h.get("shares") or 0.0)),
                    "avg_cost": max(0.0, float(h.get("avg_cost") or 0.0)),
                    "target_weight_pct": max(0.0, min(100.0, float(h.get("target_weight_pct") or 0.0))),
                    "updated_at": now_iso,
                }
                for tkr, h in holdings.items()
                if tkr.strip()
            ]
            if rows:
                resp = requests.post(
                    url,
                    headers=self._supabase_headers(prefer="resolution=merge-duplicates"),
                    json=rows,
                    timeout=8,
                )
                if resp.status_code not in (200, 201, 204):
                    logger.warning("Supabase holdings upsert failed: HTTP %s", resp.status_code)
                    return False
                quoted = ",".join('"' + r["ticker"].replace("\\", "\\\\").replace('"', '\\"') + '"' for r in rows)
                requests.delete(url, params={"ticker": f"not.in.({quoted})"}, headers=self._supabase_headers(), timeout=8)
                return True
            resp = requests.delete(url, params={"ticker": "not.is.null"}, headers=self._supabase_headers(), timeout=8)
            return resp.status_code in (200, 204)
        except Exception as exc:
            logger.warning("Supabase holdings push error: %s", exc)
            return False

    def _gist_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _pull_watchlist_from_gist(self) -> bool:
        """Load persistent watchlist.json from Private GitHub Gist into SQLite on startup."""
        if not self.gist_sync_enabled:
            return False
        try:
            import requests

            resp = requests.get(
                f"https://api.github.com/gists/{self.gist_id}",
                headers=self._gist_headers(),
                timeout=8,
            )
            if resp.status_code != 200:
                logger.warning("GitHub Gist watchlist pull failed: HTTP %s", resp.status_code)
                return False
            files = resp.json().get("files") or {}
            file_obj = files.get(self.gist_filename)
            if not file_obj or not file_obj.get("content"):
                return False
            data = json.loads(file_obj["content"])
            wl = {
                "added": [str(x).upper().strip() for x in (data.get("added") or []) if x],
                "removed": sorted({str(x).upper().strip() for x in (data.get("removed") or []) if x}),
            }
            self._write_watchlist_local(wl)
            return True
        except Exception as exc:
            logger.warning("GitHub Gist watchlist pull error: %s", exc)
            return False

    def _push_watchlist_to_gist(self, wl: dict[str, list[str]]) -> bool:
        """Persist watchlist.json to Private GitHub Gist so changes survive Render restarts."""
        if not self.gist_sync_enabled:
            return False
        try:
            import requests

            body = {
                "files": {
                    self.gist_filename: {
                        "content": json.dumps(wl, indent=2, ensure_ascii=False),
                    }
                }
            }
            resp = requests.patch(
                f"https://api.github.com/gists/{self.gist_id}",
                headers=self._gist_headers(),
                json=body,
                timeout=8,
            )
            if resp.status_code != 200:
                logger.warning("GitHub Gist watchlist push failed: HTTP %s", resp.status_code)
                return False
            return True
        except Exception as exc:
            logger.warning("GitHub Gist watchlist push error: %s", exc)
            return False

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with _DB_LOCK, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS watchlist (
                    ticker TEXT PRIMARY KEY,
                    status TEXT NOT NULL CHECK(status IN ('added', 'removed')),
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fundamentals_cache (
                    ticker TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS price_cache (
                    ticker TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cio_cache (
                    ticker TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    price_at_analysis REAL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fx_cache (
                    pair TEXT PRIMARY KEY,
                    rate REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS holdings (
                    ticker TEXT PRIMARY KEY,
                    shares REAL NOT NULL DEFAULT 0.0,
                    avg_cost REAL NOT NULL DEFAULT 0.0,
                    target_weight_pct REAL NOT NULL DEFAULT 0.0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def _migrate_legacy_files(self) -> None:
        with _DB_LOCK, self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'migrated_v1'").fetchone()
            if row:
                return

            now = time.time()
            # 1. Migrate legacy watchlist.json
            if LEGACY_WATCHLIST_FILE.exists():
                try:
                    data = json.loads(LEGACY_WATCHLIST_FILE.read_text(encoding="utf-8"))
                    for tkr in data.get("added") or []:
                        t = str(tkr).upper().strip()
                        if t:
                            conn.execute(
                                "INSERT OR REPLACE INTO watchlist (ticker, status, updated_at) VALUES (?, 'added', ?)",
                                (t, now),
                            )
                    for tkr in data.get("removed") or []:
                        t = str(tkr).upper().strip()
                        if t:
                            conn.execute(
                                "INSERT OR REPLACE INTO watchlist (ticker, status, updated_at) VALUES (?, 'removed', ?)",
                                (t, now),
                            )
                except Exception as exc:
                    logger.warning("Failed to migrate legacy watchlist %s: %s", LEGACY_WATCHLIST_FILE, exc)

            # 2. Migrate legacy CIO JSON files
            if LEGACY_CIO_CACHE_DIR.is_dir():
                for f in LEGACY_CIO_CACHE_DIR.glob("*_cio_v3.json"):
                    try:
                        tkr = f.name.replace("_cio_v3.json", "").upper().strip()
                        payload = json.loads(f.read_text(encoding="utf-8"))
                        if isinstance(payload, dict) and payload.get("verdict_headline"):
                            mtime = f.stat().st_mtime
                            conn.execute(
                                "INSERT OR IGNORE INTO cio_cache (ticker, payload, price_at_analysis, updated_at) VALUES (?, ?, NULL, ?)",
                                (tkr, json.dumps(payload, ensure_ascii=False), mtime),
                            )
                    except Exception as exc:
                        logger.warning("Failed to migrate legacy CIO cache %s: %s", f.name, exc)
                        continue

            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('migrated_v1', ?)", (str(now),))

    # --- Watchlist ---
    def load_watchlist(self) -> dict[str, list[str]]:
        with _DB_LOCK, self._connect() as conn:
            rows = conn.execute("SELECT ticker, status FROM watchlist ORDER BY updated_at ASC").fetchall()
        added = [r[0] for r in rows if r[1] == "added"]
        removed = sorted(r[0] for r in rows if r[1] == "removed")
        return {"added": added, "removed": removed}

    def _write_watchlist_local(self, wl: dict[str, list[str]]) -> None:
        now = time.time()
        with _DB_LOCK, self._connect() as conn:
            conn.execute("DELETE FROM watchlist")
            for idx, tkr in enumerate(wl.get("added") or []):
                t = str(tkr).upper().strip()
                if t:
                    conn.execute(
                        "INSERT OR REPLACE INTO watchlist (ticker, status, updated_at) VALUES (?, 'added', ?)",
                        (t, now + idx * 0.001),
                    )
            for tkr in wl.get("removed") or []:
                t = str(tkr).upper().strip()
                if t:
                    conn.execute(
                        "INSERT OR REPLACE INTO watchlist (ticker, status, updated_at) VALUES (?, 'removed', ?)",
                        (t, now),
                    )
        # Keep legacy JSON mirror in sync for easy inspection / git diffing
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            LEGACY_WATCHLIST_FILE.write_text(json.dumps(wl, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            logger.debug("Could not write legacy watchlist mirror: %s", exc)

    def save_watchlist(self, wl: dict[str, list[str]]) -> None:
        self._write_watchlist_local(wl)
        if self.supabase_sync_enabled:
            self._push_watchlist_to_supabase(wl)
        elif self.gist_sync_enabled:
            self._push_watchlist_to_gist(wl)

    # --- Fundamentals Cache (24h TTL) ---
    def get_fundamentals(self, ticker: str, max_age_sec: int = FUNDAMENTALS_CACHE_TTL_SEC) -> dict[str, Any] | None:
        t = ticker.upper().strip()
        with _DB_LOCK, self._connect() as conn:
            row = conn.execute(
                "SELECT payload, updated_at FROM fundamentals_cache WHERE ticker = ?", (t,)
            ).fetchone()
        if not row:
            return None
        if max_age_sec >= 0 and (time.time() - float(row[1])) > max_age_sec:
            return None
        try:
            return json.loads(row[0])
        except Exception:
            return None

    def set_fundamentals(self, ticker: str, data: dict[str, Any]) -> None:
        t = ticker.upper().strip()
        with _DB_LOCK, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fundamentals_cache (ticker, payload, updated_at) VALUES (?, ?, ?)",
                (t, json.dumps(data, ensure_ascii=False), time.time()),
            )
        if self.supabase_sync_enabled:
            self._push_fundamentals_to_supabase(t, data)

    # --- Price / Technical Result Cache (30m TTL) ---
    def get_price_analysis(self, ticker: str, max_age_sec: int = PRICE_CACHE_TTL_SEC) -> dict[str, Any] | None:
        t = ticker.upper().strip()
        with _DB_LOCK, self._connect() as conn:
            row = conn.execute(
                "SELECT payload, updated_at FROM price_cache WHERE ticker = ?", (t,)
            ).fetchone()
        if not row:
            return None
        if (time.time() - float(row[1])) > max_age_sec:
            return None
        try:
            return json.loads(row[0])
        except Exception:
            return None

    def set_price_analysis(self, ticker: str, data: dict[str, Any]) -> None:
        t = ticker.upper().strip()
        with _DB_LOCK, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO price_cache (ticker, payload, updated_at) VALUES (?, ?, ?)",
                (t, json.dumps(data, ensure_ascii=False), time.time()),
            )

    # --- CIO Analysis Cache (TTL + Price Drift Invalidation) ---
    def get_cio_analysis(
        self,
        ticker: str,
        current_price: float | None = None,
        max_age_sec: int = CIO_CACHE_TTL_SEC,
        max_price_drift_pct: float = CIO_PRICE_DRIFT_PCT,
    ) -> tuple[dict[str, Any] | None, str]:
        """Return (cached_advice_or_None, reason_tag)."""
        t = ticker.upper().strip()
        with _DB_LOCK, self._connect() as conn:
            row = conn.execute(
                "SELECT payload, price_at_analysis, updated_at FROM cio_cache WHERE ticker = ?", (t,)
            ).fetchone()
        if not row:
            return None, "miss"

        payload_raw, price_at_analysis, updated_at = row
        age_sec = time.time() - float(updated_at)
        if age_sec > max_age_sec:
            return None, "expired_ttl"

        if current_price and price_at_analysis and float(price_at_analysis) > 0:
            drift_pct = abs((current_price - float(price_at_analysis)) / float(price_at_analysis)) * 100.0
            if drift_pct >= max_price_drift_pct:
                return None, f"price_drift_{drift_pct:.1f}%"

        try:
            parsed = json.loads(payload_raw)
            if isinstance(parsed, dict) and (parsed.get("headline") or parsed.get("verdict_headline")):
                parsed.setdefault("_meta", {})
                parsed["_meta"].update(
                    {
                        "cached": True,
                        "updated_at": float(updated_at),
                        "price_at_analysis": price_at_analysis,
                        "age_hours": round(age_sec / 3600.0, 1),
                    }
                )
                return parsed, "hit"
        except Exception:
            pass
        return None, "corrupt"

    def set_cio_analysis(self, ticker: str, advice: dict[str, Any], current_price: float | None) -> None:
        t = ticker.upper().strip()
        now = time.time()
        clean = {k: v for k, v in advice.items() if k != "_meta"}
        with _DB_LOCK, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO cio_cache (ticker, payload, price_at_analysis, updated_at) VALUES (?, ?, ?, ?)",
                (t, json.dumps(clean, ensure_ascii=False), current_price, now),
            )
        if self.supabase_sync_enabled:
            self._push_cio_to_supabase(t, clean, current_price)

    # --- FX Rate Cache (1h TTL) ---
    def get_fx_rate(self, pair: str = "USDTHB", max_age_sec: int = FX_CACHE_TTL_SEC) -> float | None:
        """Return cached FX rate; pass `max_age_sec < 0` to accept any age (last known good rate)."""
        with _DB_LOCK, self._connect() as conn:
            row = conn.execute(
                "SELECT rate, updated_at FROM fx_cache WHERE pair = ?", (pair.upper(),)
            ).fetchone()
        if not row:
            return None
        if max_age_sec >= 0 and (time.time() - float(row[1])) > max_age_sec:
            return None
        return float(row[0])

    def set_fx_rate(self, pair: str, rate: float) -> None:
        with _DB_LOCK, self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fx_cache (pair, rate, updated_at) VALUES (?, ?, ?)",
                (pair.upper(), float(rate), time.time()),
            )

    # --- User Holdings & Target Weights (for Position-Aware Rebalancing DCA) ---
    def load_holdings(self) -> dict[str, dict[str, float]]:
        with _DB_LOCK, self._connect() as conn:
            rows = conn.execute(
                "SELECT ticker, shares, avg_cost, target_weight_pct FROM holdings ORDER BY ticker ASC"
            ).fetchall()
        return {
            r[0]: {
                "shares": float(r[1]),
                "avg_cost": float(r[2]),
                "target_weight_pct": float(r[3]),
            }
            for r in rows
        }

    def save_holdings(self, holdings: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
        now = time.time()
        cleaned: dict[str, dict[str, float]] = {}
        for raw_tkr, h in holdings.items():
            t = str(raw_tkr).upper().strip()
            if not t or not isinstance(h, dict):
                continue
            shares = max(0.0, float(h.get("shares") or 0.0))
            avg_cost = max(0.0, float(h.get("avg_cost") or 0.0))
            target = max(0.0, min(100.0, float(h.get("target_weight_pct") or 0.0)))
            if shares > 0.0 or target > 0.0 or avg_cost > 0.0:
                cleaned[t] = {"shares": shares, "avg_cost": avg_cost, "target_weight_pct": target}

        with _DB_LOCK, self._connect() as conn:
            conn.execute("DELETE FROM holdings")
            for t, h in cleaned.items():
                conn.execute(
                    "INSERT OR REPLACE INTO holdings (ticker, shares, avg_cost, target_weight_pct, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (t, h["shares"], h["avg_cost"], h["target_weight_pct"], now),
                )
        if self.supabase_sync_enabled:
            self._push_holdings_to_supabase(cleaned)
        return cleaned

    def upsert_holding(self, ticker: str, shares: float, avg_cost: float = 0.0, target_weight_pct: float = 0.0) -> dict[str, dict[str, float]]:
        current = self.load_holdings()
        t = ticker.upper().strip()
        if shares <= 0.0 and target_weight_pct <= 0.0 and avg_cost <= 0.0:
            current.pop(t, None)
        else:
            current[t] = {
                "shares": max(0.0, float(shares)),
                "avg_cost": max(0.0, float(avg_cost)),
                "target_weight_pct": max(0.0, min(100.0, float(target_weight_pct))),
            }
        return self.save_holdings(current)


_DEFAULT_STORE: SmartDCAStore | None = None


def get_store() -> SmartDCAStore:
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = SmartDCAStore()
    return _DEFAULT_STORE
