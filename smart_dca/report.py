"""HTML Dashboard generator (v4.1 — Clean Modern UX) with multi-currency, live FX, Macro Radar, 4Q trends, and Backtest tab."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html as html_lib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

from .config import DEFAULT_FX_USD_THB, ROOT_DIR

THAI_TZ = timezone(timedelta(hours=7))
ASSETS_DIR = Path(__file__).resolve().parent / "assets"

# Subresource Integrity for the pinned TradingView Lightweight Charts build served from unpkg
LIGHTWEIGHT_CHARTS_URL = "https://unpkg.com/lightweight-charts@4.2.0/dist/lightweight-charts.standalone.production.js"
LIGHTWEIGHT_CHARTS_SRI = "sha384-OK7vELvjHdhUFi31JYioPIcRHTROLdcDa6ZsNWgvgLaKj+9JqhU0Ad8g4wz3CXjA"


def _load_asset(name: str) -> str:
    """Read a dashboard asset (CSS/JS) that gets inlined so trade_plan.html stays a single self-contained file."""
    text = (ASSETS_DIR / name).read_text(encoding="utf-8")
    # Defensive: inline <script>/<style> content must never close its own tag early
    if name.endswith(".js"):
        text = text.replace("</script", "<\\/script")
    elif name.endswith(".css"):
        text = text.replace("</style", "<\\/style")
    return text


def _esc(val: Any) -> str:
    return html_lib.escape(str(val if val is not None else ""), quote=True)


def _fmt_compact_money(val: float | None, cur: str) -> str:
    if val is None:
        return "N/A"
    abs_v = abs(val)
    sign = "-" if val < 0 else ""
    if abs_v >= 1e9:
        return f"{sign}{cur}{abs_v / 1e9:.2f}B"
    if abs_v >= 1e6:
        return f"{sign}{cur}{abs_v / 1e6:.1f}M"
    return f"{sign}{cur}{abs_v:,.0f}"


def _format_cio_meta_badge(cio: dict[str, Any], current_price: float, cur: str) -> str:
    meta = cio.get("_meta") or {}
    parts: list[str] = []
    p_at = meta.get("price_at_analysis")
    as_of = meta.get("as_of")
    if p_at is not None and float(p_at) > 0:
        p_at_f = float(p_at)
        as_of_s = f" ({_esc(as_of)})" if as_of else ""
        parts.append(f'<span class="cio-price-pill">ราคา ณ ตอนวิเคราะห์: {cur}{p_at_f:.2f}{as_of_s}</span>')
        if current_price > 0:
            drift_pct = ((current_price - p_at_f) / p_at_f) * 100.0
            if abs(drift_pct) >= 3.0:
                parts.append(
                    f'<span class="badge-warn" title="ราคาปัจจุบันเปลี่ยนจากราคาตอน AI วิเคราะห์">⚠️ ราคาขยับ {drift_pct:+.1f}%</span>'
                )
    if meta:
        if meta.get("cached"):
            age_h = meta.get("age_hours", 0.0)
            age_txt = f"{age_h:.1f} ชม. ที่แล้ว" if age_h < 24 else f"{age_h / 24.0:.1f} วัน ที่แล้ว"
            parts.append(f'<span class="cio-meta-pill">อัปเดต {age_txt} · รีเฟรชเมื่อครบ 7 วันหรือราคาขยับ ±8%</span>')
        elif meta.get("fallback"):
            parts.append('<span class="cio-meta-pill">โหมดกฎเกณฑ์อัตโนมัติ (Offline Audit)</span>')
        else:
            parts.append('<span class="cio-meta-pill fresh">✨ วิเคราะห์ใหม่ล่าสุด</span>')
    return " ".join(parts)


def _format_verdict_pill(verdict: str | None) -> str:
    v = str(verdict or "").upper().strip()
    mapping = {
        "ACCUMULATE": ("verdict-accumulate", "ACCUMULATE · ทยอยสะสม"),
        "ACCUMULATE_SMALL": ("verdict-small", "ACCUMULATE_SMALL · สะสมขนาดเล็ก"),
        "WAIT": ("verdict-wait", "WAIT · รอดูจังหวะ"),
        "AVOID": ("verdict-avoid", "AVOID · ชะลอ/หลีกเลี่ยง"),
    }
    if v not in mapping:
        return ""
    cls, lbl = mapping[v]
    return f'<span class="verdict-pill {cls}">{lbl}</span>'


def _format_confidence_pill(confidence: str | None) -> str:
    c = str(confidence or "").lower().strip()
    labels = {"high": "ความมั่นใจ: สูง (high)", "medium": "ความมั่นใจ: ปานกลาง (medium)", "low": "ความมั่นใจ: ต่ำ (low)"}
    if c not in labels:
        return ""
    return f'<span class="conf-pill conf-{c}">{labels[c]}</span>'


def _render_ul_items(items: Any) -> str:
    if not isinstance(items, list) or not items:
        return "<p class='muted'>ไม่มีข้อมูล</p>"
    lis = "".join(f"<li>{_esc(x)}</li>" for x in items if str(x).strip())
    return f'<ul class="cio-list">{lis}</ul>' if lis else "<p class='muted'>ไม่มีข้อมูล</p>"


def _render_cio_body(cio: dict[str, Any], q_score: int) -> str:
    """Render v4 skeptical auditor CIO body, with graceful fallback for legacy v3 cached entries."""
    is_v4 = bool(cio.get("verdict") or cio.get("bull_case") or cio.get("bear_case"))
    if not is_v4:
        bear_case_txt = cio.get("bear_case_and_exit_trigger")
        bear_case_html = (
            f"""
                    <div class="cio-item cio-bear-item">
                        <strong>🐻 มุมมองแย้ง (Bear Case) &amp; เงื่อนไขหยุดออม / แบ่งขาย (Trim)</strong>
                        <p>{_esc(bear_case_txt)}</p>
                    </div>"""
            if bear_case_txt
            else ""
        )
        return f"""
                <div class="cio-headline">{_esc(cio.get('verdict_headline', ''))}</div>
                <div class="cio-grid">
                    <div class="cio-item">
                        <strong>🔍 คุณภาพ (Quality {q_score}) — Dip หรือ Value Trap?</strong>
                        <p>{_esc(cio.get('dip_vs_trap_analysis', ''))}</p>
                    </div>
                    <div class="cio-item">
                        <strong>💎 มูลค่าเทียบกลุ่ม &amp; เป้า Wall Street</strong>
                        <p>{_esc(cio.get('valuation_and_upside', ''))}</p>
                    </div>
                    <div class="cio-item">
                        <strong>🎯 แผน Core DCA + บันได ATR 3 ไม้</strong>
                        <p>{_esc(cio.get('actionable_dca_playbook', ''))}</p>
                    </div>
                    <div class="cio-item">
                        <strong>⚠️ ความเสี่ยงที่ต้องจับตา</strong>
                        <p>{_esc(cio.get('key_risk_to_watch', ''))}</p>
                    </div>
                    {bear_case_html}
                </div>"""

    headline = _esc(cio.get("headline") or cio.get("verdict_headline", ""))
    dip_cause = _esc(cio.get("dip_cause") or "ไม่มีข้อมูล")
    vt_html = _render_ul_items(cio.get("value_trap_check"))
    bull_html = _render_ul_items(cio.get("bull_case"))
    bear_html = _render_ul_items(cio.get("bear_case"))
    risks_html = _render_ul_items(cio.get("key_risks"))
    change_mind = _esc(cio.get("what_would_change_my_mind") or "ไม่มีข้อมูล")
    sizing_note = _esc(cio.get("dca_sizing_note") or "ไม่มีข้อมูล")
    dq_flags = [str(f).strip() for f in (cio.get("data_quality_flags") or []) if str(f).strip()]
    dq_html = ""
    if dq_flags:
        pills = "".join(f'<span class="dq-pill">⚠️ {_esc(f)}</span>' for f in dq_flags)
        dq_html = f'<div class="cio-dq-bar"><strong class="dq-label">ข้อสังเกตคุณภาพข้อมูล:</strong> {pills}</div>'

    return f"""
                <div class="cio-headline">{headline}</div>
                <div class="cio-grid">
                    <div class="cio-item">
                        <strong>📉 สาเหตุการปรับตัวของราคา (Dip Cause)</strong>
                        <p>{dip_cause}</p>
                    </div>
                    <div class="cio-item">
                        <strong>🔎 Checklist: Dip หรือ Value Trap? (Quality {q_score}/100)</strong>
                        {vt_html}
                    </div>
                </div>
                <div class="cio-versus-grid">
                    <div class="cio-item cio-bull-item">
                        <strong>🐂 มุมมองสนับสนุน (Bull Case)</strong>
                        {bull_html}
                    </div>
                    <div class="cio-item cio-bear-item">
                        <strong>🐻 ข้อโต้แย้งและความเสี่ยงสมมติฐาน (Bear Case)</strong>
                        {bear_html}
                    </div>
                </div>
                <div class="cio-grid" style="margin-top:12px;">
                    <div class="cio-item">
                        <strong>⚠️ ความเสี่ยงสำคัญ (Key Risks)</strong>
                        {risks_html}
                    </div>
                    <div class="cio-item">
                        <strong>🔄 เงื่อนไขที่จะทำให้เปลี่ยนใจ (What Would Change My Mind)</strong>
                        <p>{change_mind}</p>
                    </div>
                    <div class="cio-item cio-full-item">
                        <strong>🎯 หมายเหตุการจัดขนาดไม้ DCA &amp; มหภาค</strong>
                        <p>{sizing_note}</p>
                    </div>
                </div>
                {dq_html}"""


def generate_html_report(
    results: list[dict[str, Any]],
    ai_weights: dict[str, float],
    signals_by_ticker: dict[str, list[dict]],
    fund_name: str | None,
    fx_usd_thb: float = DEFAULT_FX_USD_THB,
    fx_rates: dict[str, float] | None = None,
    fx_timing: dict[str, Any] | None = None,
    macro: dict[str, Any] | None = None,
    portfolio_analytics: dict[str, Any] | None = None,
    holdings_summary: dict[str, Any] | None = None,
) -> Path:
    cards_html = []
    screener_rows_html = []
    chart_configs = []

    results_sorted = sorted(results, key=lambda x: x["dip_score"], reverse=True)

    for idx, info in enumerate(results_sorted):
        tkr = _esc(info["ticker"])
        tkr_raw = str(info["ticker"])
        comp_esc = _esc(info["company_name"])
        comp_short_esc = _esc(str(info["company_name"])[:22])
        cur = _esc(info.get("currency_symbol") or "$")
        cur_code = str(info.get("currency") or "USD")
        chart_id = f"tv_chart_{idx}"
        sigs = signals_by_ticker.get(tkr_raw, [])
        cio = info.get("cio_advice") or {}
        hit_label_esc = _esc(info["hit_label"])
        dca_mult_esc = _esc(info["dca_mult"])

        fpe_val = info["forward_pe"] or 999.0
        peg_val = info["peg_ratio"] or 999.0
        upside_val = info["wall_st_upside"] if info["wall_st_upside"] is not None else -999.0

        fpe_str = f"{info['forward_pe']:.1f}x" if info["forward_pe"] else "N/A"
        peg_str = f"{info['peg_ratio']:.2f}" if info["peg_ratio"] else "N/A"
        roe_str = f"{info['roe']*100:.1f}%" if info["roe"] else "N/A"
        rev_g = f"{info['rev_growth']*100:+.1f}%" if info["rev_growth"] is not None else "N/A"
        earn_g = f"{info['earn_growth']*100:+.1f}%" if info["earn_growth"] is not None else "N/A"
        ws_str = (
            f"{cur}{info['target_mean']:.2f} ({info['wall_st_upside']:+.1f}%)"
            if info["target_mean"] and info["wall_st_upside"] is not None
            else "N/A"
        )

        hit_class = (
            "badge-danger" if info["hit_status"] == "overheated"
            else ("badge-hit" if info["hit_status"] in ("hit_t1", "hit_t2") else "badge-wait")
        )
        is_peg_value = "1" if (info["peg_ratio"] and 0 < info["peg_ratio"] <= 1.25) else "0"
        is_hit = "1" if info["hit_status"] in ("hit_t1", "hit_t2") else "0"
        is_high_score = "1" if info["dip_score"] >= 80 else "0"
        q_score = int(info.get("quality_score", 50))
        q_gate = str(info.get("quality_gate") or "NO_DATA")
        q_label_esc = _esc(info.get("quality_label") or "")
        is_high_quality = "1" if q_score >= 70 and q_gate != "VALUE_TRAP" else "0"
        q_badge_html = ""
        if q_gate == "VALUE_TRAP":
            q_badge_html = '<span class="badge-danger">⚠️ Value Trap</span>'
        elif info.get("trim_signal"):
            q_badge_html = '<span class="badge-warn">🔥 พิจารณา Trim</span>'
        elif q_gate == "HIGH_QUALITY":
            q_badge_html = f'<span class="badge-quality">💎 Q {q_score}</span>'

        q_pill_cls = "score-high" if q_score >= 72 else ("score-low" if q_gate == "VALUE_TRAP" or q_score < 45 else "score-mid")
        score_pill_cls = (
            "score-danger" if q_gate == "VALUE_TRAP"
            else ("score-high" if info["dip_score"] >= 80 else ("score-mid" if info["dip_score"] >= 65 else "score-low"))
        )

        range_bar_html = f"""
        <div class="range-wrap" title="จุดต่ำสุด 1 ปี: {cur}{info['low_52w']:.2f} | ปัจจุบัน: {cur}{info['close']:.2f} | สูงสุด 1 ปี: {cur}{info['high_52w']:.2f}">
            <div class="range-labels"><span>{cur}{info['low_52w']:.0f}</span><span>{cur}{info['high_52w']:.0f}</span></div>
            <div class="range-track">
                <div class="range-fill" style="width:{info['pos_52w_pct']}%;"></div>
                <div class="range-dot" style="left:{info['pos_52w_pct']}%;"></div>
            </div>
        </div>
        """

        nxt_ed = info.get("next_earnings_date")
        days_ed = info.get("days_to_earnings")
        earnings_badge_html = ""
        if nxt_ed and days_ed is not None and 0 <= days_ed <= 14:
            earnings_badge_html = f'<span class="badge-warn">⚠️ งบใน {days_ed} วัน</span>'
        earnings_metric_str = (
            f"{_esc(nxt_ed)} (อีก {days_ed} วัน)"
            if (nxt_ed and days_ed is not None)
            else "N/A"
        )

        eps_list = info.get("eps_surprises") or []
        eps_beats = sum(1 for e in eps_list if e.get("beat") is True)
        eps_badge_str = f"Beat {eps_beats}/{len(eps_list)} ไตรมาส" if eps_list else "N/A"

        q_trend = info.get("quarterly_trend") or []
        fin_cur = _esc(info.get("financial_currency_symbol") or cur)
        fin_conv = info.get("financial_currency_converted")
        fin_cur_code = _esc(info.get("financial_currency") or cur_code)
        fin_title_suffix = (
            f" · แปลง {_esc(fin_conv)}"
            if fin_conv
            else (f" · หน่วย {fin_cur_code}" if fin_cur_code != _esc(cur_code) else "")
        )
        q_rows_html = ""
        for q in q_trend:
            op_m_str = f"{q['op_margin_pct']:.1f}%" if q.get("op_margin_pct") is not None else "N/A"
            net_m_str = f"{q['net_margin_pct']:.1f}%" if q.get("net_margin_pct") is not None else "N/A"
            anom = q.get("anomaly_flag")
            anom_html = f'<div class="cell-anom" title="{_esc(anom)}">⚠️ {_esc(anom)}</div>' if anom else ""
            op_inc = q.get("operating_income")
            op_cls = "green" if (op_inc or 0) > 0 else ("red" if op_inc is not None and op_inc < 0 else "")
            ni_val = q.get("net_income")
            ni_cls = "green" if (ni_val or 0) > 0 else ("red" if ni_val is not None and ni_val < 0 else "")
            q_rows_html += f"""
            <tr>
                <td>{_esc(q.get('date'))}</td>
                <td>{_fmt_compact_money(q.get('revenue'), fin_cur)}</td>
                <td class="{op_cls}">{_fmt_compact_money(op_inc, fin_cur)}</td>
                <td class="{ni_cls}">{_fmt_compact_money(ni_val, fin_cur)}{anom_html}</td>
                <td>{op_m_str} / {net_m_str}</td>
            </tr>
            """
        eps_rows_html = ""
        for e in eps_list:
            b_txt = '<span class="green">✅ Beat</span>' if e.get("beat") else '<span class="red">❌ Miss</span>'
            if e.get("surprise_pct") is not None:
                s_txt = f"{e['surprise_pct']:+.1f}%"
            elif e.get("surprise_diff") is not None:
                diff_v = float(e["surprise_diff"])
                sign_d = "+" if diff_v >= 0 else "-"
                s_txt = f"{sign_d}{cur}{abs(diff_v):.2f}/หุ้น"
            else:
                s_txt = "N/A"
            eps_rows_html += f"""
            <tr>
                <td>{_esc(e.get('date'))}</td>
                <td>{e.get('estimate') if e.get('estimate') is not None else 'N/A'}</td>
                <td><strong>{e.get('actual') if e.get('actual') is not None else 'N/A'}</strong></td>
                <td>{b_txt} ({s_txt})</td>
            </tr>
            """
        quarterly_section = ""
        if q_rows_html or eps_rows_html:
            q_part = f"""
                <div class="sub-panel">
                    <div class="sub-panel-title">📊 งบย้อนหลัง 4 ไตรมาส (Revenue · Operating Income · Net Income{fin_title_suffix})</div>
                    <table><thead><tr><th>งวด</th><th>รายได้</th><th>กำไรดำเนินงาน</th><th>กำไรสุทธิ</th><th>Op / Net Margin</th></tr></thead><tbody>{q_rows_html}</tbody></table>
                </div>
            """ if q_rows_html else ""
            e_part = f"""
                <div class="sub-panel">
                    <div class="sub-panel-title">🎯 ประวัติ EPS Beat/Miss — Adjusted/Consensus ({eps_badge_str})</div>
                    <table><thead><tr><th>งวด</th><th>คาดการณ์</th><th>ทำได้จริง</th><th>ผลลัพธ์</th></tr></thead><tbody>{eps_rows_html}</tbody></table>
                </div>
            """ if eps_rows_html else ""
            quarterly_section = f'<div class="two-col collapsible-section">{q_part}{e_part}</div>'

        cyc_badge_html = '<span class="badge-warn" title="หุ้นวัฏจักร: P/E ต่ำร่วมกับ Margin สูงอาจเป็นจุดพีคของรอบ">🔄 วัฏจักร</span>' if info.get("is_cyclical") else ""
        screener_rows_html.append(f"""
        <tr class="screener-row" data-ticker="{tkr}" data-name="{comp_esc.lower()}" data-score="{is_high_score}" data-hit="{is_hit}" data-peg="{is_peg_value}" data-quality="{is_high_quality}" onclick="openStockDeepDive('{tkr}')" title="คลิกเพื่อดูกราฟและแผนช้อนซื้อของ {tkr}">
            <td>
                <div class="cell-ticker">{tkr} {q_badge_html} {cyc_badge_html} {earnings_badge_html}</div>
                <div class="cell-sub">{comp_short_esc}</div>
            </td>
            <td data-val="{info['close']}">
                <div class="cell-price">{cur}{info['close']:.2f}</div>
                <div class="cell-dd">{info['drawdown_pct']:.1f}% จาก High · ATR {info.get('atr_pct', 2.5):.1f}%</div>
            </td>
            <td data-val="{info['pos_52w_pct']}">{range_bar_html}</td>
            <td data-val="{1 if is_hit == '1' else 0}"><span class="{hit_class}">{hit_label_esc}</span></td>
            <td data-val="{info['dip_score']}"><span class="score-pill {score_pill_cls}">{info['dip_score']}</span></td>
            <td data-val="{q_score}"><span class="score-pill {q_pill_cls}" title="{q_label_esc}">{q_score}</span></td>
            <td data-val="{info['rsi']}" class="{'green' if info['rsi'] < 40 else ('red' if info['rsi'] >= 72 else '')}"><strong>{info['rsi']:.1f}</strong></td>
            <td data-val="{fpe_val}">
                <div><strong>{fpe_str}</strong></div>
                <div class="cell-dd {'green' if is_peg_value == '1' else ''}">PEG {peg_str}</div>
            </td>
            <td data-val="{upside_val}" class="{'green' if upside_val > 20 else ('red' if upside_val < 0 else '')}">{ws_str}</td>
            <td class="tiers-cell">
                <span class="t1">{cur}{info['tier1_price']:.2f}</span> /
                <span class="t2">{cur}{info['tier2_price']:.2f}</span> /
                <span class="t3">{cur}{info['tier3_price']:.2f}</span>
            </td>
        </tr>
        """)

        sig_rows = ""
        for s in sigs:
            val = float(s.get("value") or 0.0)
            if val > 0.1:
                v_badge = f'<span class="green">▲ มองบวก ({abs(val)*100:.0f}%)</span>'
            elif val < -0.1:
                v_badge = f'<span class="amber">▼ ราคาตึงตัว ({abs(val)*100:.0f}%)</span>'
            else:
                v_badge = f'<span class="muted">- เป็นกลาง ({abs(val)*100:.0f}%)</span>'
            sig_rows += f"""
            <div class="analyst-item">
                <div class="analyst-head">{_esc(str(s.get('model_name', '')).upper())} &middot; {v_badge}</div>
                <div class="analyst-body">{_esc(s.get('reasoning', ''))}</div>
            </div>
            """
        analysts_section = f"""
        <details class="analysts-box">
            <summary>ดูความเห็นต้นฉบับจากทีมนักวิเคราะห์ AI รายบุคคล</summary>
            <div class="analysts-list">{sig_rows}</div>
        </details>
        """ if sig_rows else ""

        splits = info.get("alloc_splits") or {"now": 0.65, "t1": 0.20, "t2": 0.10, "t3": 0.05}
        stab_status = str(info.get("stabilization_status") or "CONSOLIDATING")
        stab_label_esc = _esc(info.get("stabilization_label") or "")
        stab_badge_html = ""
        if stab_status == "FALLING_KNIFE":
            stab_badge_html = '<span class="badge-danger">🔪 ระวังรับมีด</span>'
        elif stab_status == "STABILIZING_BASE":
            stab_badge_html = '<span class="badge-hit">🟢 เริ่มตั้งฐาน</span>'

        chart_configs.append({
            "id": chart_id,
            "ticker": tkr_raw,
            "company_name": info["company_name"],
            "currency": cur_code,
            "currency_symbol": info.get("currency_symbol") or "$",
            "close": round(info["close"], 2),
            "dip_score": info["dip_score"],
            "quality_score": q_score,
            "quality_gate": q_gate,
            "atr_pct": float(info.get("atr_pct") or 2.5),
            "stabilization_status": stab_status,
            "trim_signal": bool(info.get("trim_signal")),
            "earnings_guard_active": bool(info.get("earnings_guard_active")),
            "days_to_earnings": days_ed,
            "alloc_splits": splits,
            "holding_shares": float(info.get("holding_shares") or 0.0),
            "holding_avg_cost": float(info.get("holding_avg_cost") or 0.0),
            "holding_target_weight_pct": float(info.get("holding_target_weight_pct") or 0.0),
            "holding_actual_weight_pct": float(info.get("holding_actual_weight_pct") or 0.0),
            "holding_weight_drift_pct": float(info.get("holding_weight_drift_pct") or 0.0),
            "holding_unrealized_pnl_pct": info.get("holding_unrealized_pnl_pct"),
            "rebalance_action": str(info.get("rebalance_action") or "ON_TARGET"),
            "dca_mult_num": float(info.get("dca_mult_num") or (2.0 if info["dip_score"] >= 82 else (1.5 if info["dip_score"] >= 68 else (1.0 if info["dip_score"] >= 48 else 0.75)))),
            "ai_weight": float(ai_weights.get(tkr_raw) or 0.0),
            "upside": round(info["wall_st_upside"], 1) if info["wall_st_upside"] is not None else 15.0,
            "candles": info["candles"],
            "ema50": info["ema50_series"],
            "ema200": info["ema200_series"],
            "markers": info["markers"],
            "tier1": info["tier1_price"],
            "tier2": info["tier2_price"],
            "tier3": info["tier3_price"],
            "target_mean": round(info["target_mean"], 2) if info["target_mean"] else None,
        })

        cio_meta_badge = _format_cio_meta_badge(cio, float(info.get("close") or 0.0), cur)
        cio_verdict_pill = _format_verdict_pill(cio.get("verdict"))
        cio_conf_pill = _format_confidence_pill(cio.get("confidence"))
        cio_body_html = _render_cio_body(cio, q_score)
        tier1_ref_esc = _esc(info.get("tier1_ref") or f"ATR-scaled ({cur}{info['tier1_price']:.2f})")
        tier2_ref_esc = _esc(info.get("tier2_ref") or f"ATR-scaled ({cur}{info['tier2_price']:.2f})")
        tier3_ref_esc = _esc(info.get("tier3_ref") or f"ATR-scaled ({cur}{info['tier3_price']:.2f})")
        r40_str = f"{info['rule_of_40']:.1f}%" if info.get("rule_of_40") is not None else "N/A"
        pe_sec_str = (
            f"({info['pe_vs_sector']:.2f}x กลุ่ม)"
            if info.get("pe_vs_sector") is not None
            else ""
        )
        atr_metric_str = (
            f"{cur}{info['atr']:.2f} ({info['atr_pct']:.1f}%/วัน)"
            if info.get("atr") is not None and info.get("atr_pct") is not None
            else "N/A"
        )
        fcf_y_str = f"{info['fcf_yield_pct']:.1f}%" if info.get("fcf_yield_pct") is not None else "N/A"
        ev_ebitda_str = f"{info['ev_to_ebitda']:.1f}x" if info.get("ev_to_ebitda") is not None else "N/A"
        div_y_str = f"{info['dividend_yield'] * 100:.1f}%" if info.get("dividend_yield") is not None else "N/A"
        dil_val = info.get("share_dilution_pct")
        dil_str = (
            f"{dil_val:+.1f}%/ปี" + (" (ซื้อคืน)" if dil_val <= -1.0 else (" (Dilute)" if dil_val >= 3.0 else ""))
            if dil_val is not None
            else "N/A"
        )

        cards_html.append(f"""
        <article class="card stock-card" id="stock-{tkr}" data-ticker="{tkr}" data-score="{is_high_score}" data-hit="{is_hit}" data-peg="{is_peg_value}" data-quality="{is_high_quality}">
            <div class="card-header">
                <div class="card-header-top">
                    <div class="card-title-group">
                        <span class="ticker">{tkr}</span>
                        <span class="comp-name">{comp_esc}</span>
                        <span class="price">{cur}{info['close']:.2f}</span>
                        <span class="discount">{info['drawdown_pct']:.1f}% จาก High</span>
                    </div>
                    <div class="card-actions">
                        <span class="score-pill-lg {q_pill_cls}">Quality {q_score}/100</span>
                        <span class="score-pill-lg {score_pill_cls}">Dip {info['dip_score']}/100 &middot; {dca_mult_esc}</span>
                        <button class="btn-remove" onclick="removeStock('{tkr}')" title="ลบหุ้น {tkr} ออกจากพอร์ต">✕ ลบ</button>
                    </div>
                </div>
                <div class="card-status-row">
                    <span class="{hit_class}">{hit_label_esc}</span>
                    {stab_badge_html}
                    {q_badge_html}
                    {cyc_badge_html}
                    {earnings_badge_html}
                </div>
            </div>

            <div class="cio-box">
                <div class="cio-header-row">
                    <div class="cio-header-left">
                        <span class="cio-title">บทวิเคราะห์ AI Chief Investment Officer (ผู้ตรวจสอบสมมติฐาน)</span>
                        {cio_verdict_pill}
                        {cio_conf_pill}
                    </div>
                    <div class="cio-header-right">{cio_meta_badge}</div>
                </div>
                {cio_body_html}
            </div>

            <div class="metrics-grid">
                <div class="metric"><span class="label">เป้า Wall Street ({info['num_analysts']} สำนัก)</span><span class="val {'green' if upside_val > 0 else 'red'}">{ws_str}</span></div>
                <div class="metric"><span class="label">Fwd P/E {pe_sec_str} &middot; PEG</span><span class="val cyan">{fpe_str} &middot; {peg_str}</span></div>
                <div class="metric"><span class="label">FCF Yield &middot; EV/EBITDA</span><span class="val {'green' if (info.get('fcf_yield_pct') or 0) >= 4 else ''}">{fcf_y_str} &middot; {ev_ebitda_str}</span></div>
                <div class="metric"><span class="label">ปันผล &middot; จำนวนหุ้น (Buyback/Dilute)</span><span class="val {'red' if (dil_val or 0) >= 3.5 else ''}">{div_y_str} &middot; {dil_str}</span></div>
                <div class="metric"><span class="label">Quality &middot; Rule of 40</span><span class="val {'green' if q_score >= 72 else ''}">{q_score}/100 &middot; {r40_str}</span></div>
                <div class="metric"><span class="label">โต รายได้ / กำไร (YoY)</span><span class="val">{rev_g} / {earn_g}</span></div>
                <div class="metric"><span class="label">ATR(14) &middot; RSI Wilder &middot; แนวโน้ม</span><span class="val {'green' if info['rsi'] < 40 else ('red' if info['rsi'] >= 72 else 'cyan')}">{info.get('atr_pct', 2.5):.1f}% &middot; RSI {info['rsi']:.1f}</span></div>
                <div class="metric"><span class="label">EMA 200 ({info['dist_ema200_pct']:+.1f}%) &middot; งบ / EPS</span><span class="val" style="color:{'#fbbf24' if (days_ed is not None and days_ed <= 14) else '#e2e8f0'}">{cur}{info['ema200']:.2f} &middot; {eps_badge_str}</span></div>
            </div>

            {quarterly_section}

            <div class="chart-wrapper collapsible-section">
                <div class="chart-legend">
                    <span><i style="background:#f59e0b"></i> EMA 50 ({cur}{info['ema50']:.2f})</span>
                    <span><i style="background:#a855f7"></i> EMA 200 ({cur}{info['ema200']:.2f})</span>
                    <span><i style="background:#4ade80"></i> ไม้ 1: {cur}{info['tier1_price']:.2f}</span>
                    <span><i style="background:#22c55e"></i> ไม้ 2: {cur}{info['tier2_price']:.2f}</span>
                    <span><i style="background:#eab308"></i> ไม้ 3: {cur}{info['tier3_price']:.2f}</span>
                </div>
                <div id="{chart_id}" class="tv-chart"></div>
            </div>

            <div class="collapsible-section" style="overflow-x:auto;">
                <table>
                    <thead>
                        <tr>
                            <th>แผน Core DCA + บันได ATR 3 ไม้ (ATR {info.get('atr_pct', 2.5):.1f}%/วัน)</th>
                            <th>ราคาตั้งรับ</th>
                            <th>ส่วนลดจาก High</th>
                            <th>สัดส่วนรอบนี้</th>
                            <th>จุดอ้างอิงเชิงเทคนิค</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <td><strong class="green">🟢 Core DCA: ซื้อทันทีที่ตลาด</strong></td>
                            <td class="green"><strong>{cur}{info['close']:.2f}</strong></td>
                            <td>{info['drawdown_pct']:.1f}%</td>
                            <td><strong>{splits['now']*100:.0f}%</strong></td>
                            <td>{'🛡️ Earnings Guard ลดครึ่งหนึ่งรอหลังงบ' if info.get('earnings_guard_active') else 'กันตกรถในตลาดขาขึ้น (แก้ Cash Drag)'}</td>
                        </tr>
                        <tr>
                            <td><strong class="t1">ไม้ที่ 1: โซนสะสมแรก (ATR-Scaled)</strong></td>
                            <td class="green"><strong>{cur}{info['tier1_price']:.2f}</strong></td>
                            <td>{info['tier1_disc']:.1f}%</td>
                            <td><strong>{splits['t1']*100:.0f}%</strong></td>
                            <td>{tier1_ref_esc}</td>
                        </tr>
                        <tr>
                            <td><strong class="t2">ไม้ที่ 2: โซนคุณค่าหลัก (ATR-Scaled)</strong></td>
                            <td class="green"><strong>{cur}{info['tier2_price']:.2f}</strong></td>
                            <td>{info['tier2_disc']:.1f}%</td>
                            <td><strong>{splits['t2']*100:.0f}%</strong></td>
                            <td>{tier2_ref_esc}</td>
                        </tr>
                        <tr>
                            <td><strong class="t3">ไม้ที่ 3: โซนลดราคาพิเศษ (Reserve)</strong></td>
                            <td class="amber"><strong>{cur}{info['tier3_price']:.2f}</strong></td>
                            <td>{info['tier3_disc']:.1f}%</td>
                            <td><strong>{splits['t3']*100:.0f}%</strong></td>
                            <td>{tier3_ref_esc}</td>
                        </tr>
                    </tbody>
                </table>
            </div>
            {analysts_section}
        </article>
        """)

    nav_pills = "".join(
        f'<button class="stock-pick-btn" data-pick="{_esc(r["ticker"])}" onclick="openStockDeepDive(\'{_esc(r["ticker"])}\')">{_esc(r["ticker"])} <small>{r["dip_score"]}</small></button>'
        for r in results_sorted
    )
    top3_cards_html = ""
    for rank, r in enumerate(results_sorted[:3], 1):
        rtkr = _esc(r["ticker"])
        rcur = _esc(r.get("currency_symbol") or "$")
        r_cio = r.get("cio_advice") or {}
        cio_h = _esc(r_cio.get("headline") or r_cio.get("verdict_headline", ""))
        cio_vp = _format_verdict_pill(r_cio.get("verdict"))
        fpe_s = f"{r['forward_pe']:.1f}x" if r["forward_pe"] else "N/A"
        peg_s = f"{r['peg_ratio']:.2f}" if r["peg_ratio"] else "N/A"
        up_s = f"{r['wall_st_upside']:+.1f}%" if r["wall_st_upside"] is not None else "N/A"
        top3_cards_html += f"""
        <div class="top3-card" onclick="openStockDeepDive('{rtkr}')">
          <div class="top3-head">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
              <span class="rank-badge">#{rank}</span>
              <strong style="font-size:20px;color:#fff;">{rtkr}</strong>
              <span class="top3-price">{rcur}{r['close']:.2f}</span>
              {cio_vp}
            </div>
            <span class="score-pill score-high">{r['dip_score']}/100</span>
          </div>
          <div class="top3-meta">
            <span>{r['drawdown_pct']:.1f}% จาก High</span> &middot;
            <span>Fwd P/E {fpe_s}</span> &middot;
            <span>PEG {peg_s}</span> &middot;
            <span class="muted">เป้า WS {up_s}</span>
          </div>
          <div class="top3-verdict">{cio_h}</div>
          <div class="top3-foot">
            <span>ไม้ 1: <strong class="t1">{rcur}{r['tier1_price']:.2f}</strong> &middot; ไม้ 2: <strong class="t2">{rcur}{r['tier2_price']:.2f}</strong></span>
            <span class="link-arrow">ดูแผน →</span>
          </div>
        </div>
        """

    charts_json = json.dumps(chart_configs).replace("</", "<\\/")
    merged_fx_rates: dict[str, float] = {"USD": 1.0, "THB": round(float(fx_usd_thb), 2)}
    if fx_rates:
        for k, v in fx_rates.items():
            if v and float(v) > 0:
                merged_fx_rates[str(k).upper()] = float(v)
    fx_rates_json = json.dumps(merged_fx_rates).replace("</", "<\\/")
    updated_at_str = datetime.now(THAI_TZ).strftime("%d/%m/%Y %H:%M น.")
    fx_display = f"{fx_usd_thb:.2f}"

    macro_bar_html = ""
    if macro:
        r_color = _esc(macro.get("regime_color") or "#38bdf8")
        r_label = _esc(macro.get("regime_label") or "ตลาดปกติ")
        r_advice = _esc(macro.get("regime_advice") or "")
        vix_val = f"{macro['vix']:.2f}" if macro.get("vix") is not None else "N/A"
        vix_chg = f" ({macro['vix_chg_pct']:+.1f}%)" if macro.get("vix_chg_pct") is not None else ""
        vix_color = "#22c55e" if (macro.get("vix") or 0) >= 25 else ("#f59e0b" if (macro.get("vix") or 0) < 14 else "#38bdf8")
        y10_val = f"{macro['us10y']:.2f}%" if macro.get("us10y") is not None else "N/A"
        sp_val = f"{macro['sp500']:,.0f}" if macro.get("sp500") is not None else "N/A"
        sp_dist = (
            f" ({macro['sp500_dist_ema200_pct']:+.1f}%)"
            if macro.get("sp500_dist_ema200_pct") is not None
            else ""
        )
        fed_path_esc = _esc(macro.get("fed_path") or "")
        fed_pill = (
            f'<span class="m-pill" title="{fed_path_esc}"><small>US3M</small> <strong>{macro["us3m"]:.2f}%</strong></span>'
            if macro.get("us3m") is not None
            else ""
        )
        fed_line = f' · {fed_path_esc}' if fed_path_esc else ""
        macro_bar_html = f"""
    <div class="pulse-card macro-strip" style="border-left-color:{r_color};">
      <div class="macro-main">
        <span class="pulse-kicker">Macro Radar</span>
        <span class="macro-regime" style="color:{r_color};">{r_label}</span>
        <span class="macro-advice">{r_advice}{fed_line}</span>
      </div>
      <div class="macro-pills">
        <span class="m-pill"><small>VIX</small> <strong style="color:{vix_color};">{vix_val}{vix_chg}</strong></span>
        <span class="m-pill"><small>US10Y</small> <strong class="amber">{y10_val}</strong></span>
        {fed_pill}
        <span class="m-pill"><small>S&amp;P500</small> <strong class="cyan">{sp_val}{sp_dist}</strong></span>
      </div>
    </div>
        """

    fx_timing_html = ""
    if fx_timing and fx_timing.get("label"):
        fx_c = _esc(fx_timing.get("color") or "#38bdf8")
        fx_lbl = _esc(fx_timing.get("label"))
        fx_adv = _esc(fx_timing.get("advice") or "")
        fx_rng = (
            f'<span class="m-pill"><small>กรอบ 1 ปี</small> <strong>฿{fx_timing["low_52w"]:.2f}–฿{fx_timing["high_52w"]:.2f}</strong></span>'
            if fx_timing.get("low_52w") and fx_timing.get("high_52w")
            else ""
        )
        fx_dist = (
            f'<span class="m-pill"><small>vs EMA200</small> <strong style="color:{fx_c};">{fx_timing["dist_ema200_pct"]:+.1f}%</strong></span>'
            if fx_timing.get("dist_ema200_pct") is not None
            else ""
        )
        fx_timing_html = f"""
    <div class="pulse-card" style="border-left-color:{fx_c};">
      <div class="macro-main">
        <span class="pulse-kicker">USD/THB Currency Timing</span>
        <span class="macro-regime" style="color:{fx_c};">{fx_lbl}</span>
        <span class="macro-advice">{fx_adv}</span>
      </div>
      <div class="macro-pills">{fx_dist}{fx_rng}</div>
    </div>
        """

    holdings_rows_html = ""
    for r in results_sorted:
        htkr = _esc(r["ticker"])
        hcur = _esc(r.get("currency_symbol") or "$")
        sh = float(r.get("holding_shares") or 0.0)
        ac = float(r.get("holding_avg_cost") or 0.0)
        tw = float(r.get("holding_target_weight_pct") or 0.0)
        aw = float(r.get("holding_actual_weight_pct") or 0.0)
        pnl = r.get("holding_unrealized_pnl_pct")
        pnl_txt = f'<span class="{"green" if pnl >= 0 else "red"}">{pnl:+.1f}%</span>' if pnl is not None else '<span class="muted">-</span>'
        rb_lbl = _esc(r.get("rebalance_label") or "")
        holdings_rows_html += f"""
        <tr data-holding-ticker="{htkr}">
          <td><strong class="cyan">{htkr}</strong> <small class="muted">({hcur}{r['close']:.2f})</small></td>
          <td><input type="number" class="holding-inp" data-field="shares" value="{sh:g}" min="0" step="0.01"></td>
          <td><input type="number" class="holding-inp" data-field="avg_cost" value="{ac:g}" min="0" step="0.01"></td>
          <td><input type="number" class="holding-inp" data-field="target_weight_pct" value="{tw:g}" min="0" max="100" step="0.5" oninput="updateTargetWeightSum()"></td>
          <td><strong>{aw:.1f}%</strong></td>
          <td>{pnl_txt} {f'<br><small class="amber">{rb_lbl}</small>' if rb_lbl else ''}</td>
        </tr>
        """

    holdings_summary_txt = "กรอกจำนวนหุ้นที่ถือ ต้นทุนเฉลี่ย และสัดส่วนเป้าหมาย (%) เพื่อให้โหมด Rebalance + AI CIO วิเคราะห์ตรงกับพอร์ตจริงของคุณ"
    if holdings_summary and holdings_summary.get("total_market_value_usd", 0) > 0:
        tot_mv = holdings_summary["total_market_value_usd"]
        tot_pnl = holdings_summary.get("total_unrealized_pnl_pct")
        pnl_part = f" · P&L รวม {tot_pnl:+.1f}%" if tot_pnl is not None else ""
        holdings_summary_txt = f"มูลค่าพอร์ตจริงรวม ≈ ${tot_mv:,.2f} (฿{tot_mv * fx_usd_thb:,.0f}){pnl_part}"

    portfolio_risk_html = ""
    if portfolio_analytics:
        pa_level = portfolio_analytics.get("risk_level", "MODERATE")
        pa_color = "#f87171" if pa_level == "HIGH" else ("#facc15" if pa_level == "MODERATE" else "#4ade80")
        pa_title = (
            "กระจุกตัวสูง (High Concentration)" if pa_level == "HIGH"
            else ("กระจายตัวปานกลาง (Moderate)" if pa_level == "MODERATE" else "กระจายความเสี่ยงได้ดี (Diversified)")
        )
        sec_pills = "".join(
            f'<span class="m-pill"><small>{_esc(s["sector"])}</small> <strong>{s["pct"]:.0f}%</strong></span>'
            for s in (portfolio_analytics.get("sector_breakdown") or [])[:3]
        )
        avg_c = portfolio_analytics.get("avg_correlation")
        if avg_c is not None:
            sec_pills += f'<span class="m-pill"><small>Corr</small> <strong style="color:{pa_color};">{avg_c:.2f}</strong></span>'
        pairs = portfolio_analytics.get("high_corr_pairs") or []
        pair_txt = (
            "วิ่งตามกันสูง: " + ", ".join(f"{_esc(p['pair'])} ({p['corr']:.2f})" for p in pairs[:3])
            if pairs
            else "ความสัมพันธ์ราคาอยู่ในระดับสมดุล"
        )
        warns = portfolio_analytics.get("warnings") or []
        warn_items = "".join(f"<li>{_esc(w)}</li>" for w in warns)
        warn_html = (
            f'<details class="risk-details"><summary>ดูคำเตือนพอร์ต ({len(warns)} ข้อ)</summary>'
            f'<ul class="risk-warnings">{warn_items}</ul></details>'
            if warn_items
            else ""
        )
        portfolio_risk_html = f"""
    <div class="pulse-card risk-strip" style="border-left-color:{pa_color};">
      <div class="macro-main">
        <span class="pulse-kicker">Portfolio Risk &amp; Correlation</span>
        <span class="macro-regime" style="color:{pa_color};">{pa_title}</span>
        <span class="macro-advice">{pair_txt}</span>
      </div>
      <div class="macro-pills">{sec_pills}</div>
      {warn_html}
    </div>
        """

    pulse_items = "".join(p for p in (macro_bar_html, fx_timing_html, portfolio_risk_html) if p)
    pulse_grid_html = f'<div class="pulse-grid">{pulse_items}</div>' if pulse_items else ""

    hit_count = sum(1 for r in results_sorted if r["hit_status"] in ("hit_t1", "hit_t2"))
    high_score_count = sum(1 for r in results_sorted if r["dip_score"] >= 80)
    high_quality_count = sum(
        1 for r in results_sorted if int(r.get("quality_score", 50)) >= 70 and r.get("quality_gate") != "VALUE_TRAP"
    )
    dashboard_css = _load_asset("dashboard.css")
    dashboard_js = _load_asset("dashboard.js")

    html = f"""<!DOCTYPE html>
<html lang="th">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Smart DCA &amp; AI CIO — ระบบวางแผนออมหุ้นอัจฉริยะ</title>
<script src="{LIGHTWEIGHT_CHARTS_URL}" integrity="{LIGHTWEIGHT_CHARTS_SRI}" crossorigin="anonymous" referrerpolicy="no-referrer"></script>
<style>
{dashboard_css}
</style>
</head>
<body>

<header class="top-navbar">
  <div class="navbar-inner">
    <div class="brand-box">
      <div>
        <div class="brand-title">Smart DCA &amp; AI CIO</div>
        <div class="brand-sub">อัปเดต {updated_at_str} &middot; ฿{fx_display}/USD</div>
      </div>
    </div>

    <nav class="nav-tabs">
      <button class="nav-tab-btn active" id="tabBtn-overview" onclick="switchMainTab('overview')">ภาพรวม ({len(results_sorted)})</button>
      <button class="nav-tab-btn" id="tabBtn-calculator" onclick="switchMainTab('calculator')">คำนวณ DCA</button>
      <button class="nav-tab-btn" id="tabBtn-deepdive" onclick="switchMainTab('deepdive')">เจาะลึก &amp; กราฟ</button>
      <button class="nav-tab-btn" id="tabBtn-backtest" onclick="switchMainTab('backtest')">Backtest</button>
    </nav>

    <div class="nav-right">
      <button class="btn-ghost" onclick="toggleAddDrawer()">+ เพิ่มหุ้น</button>
      <button class="btn-primary" id="refreshBtn" onclick="refreshAllPrices()">อัปเดตราคาล่าสุด</button>
    </div>
  </div>
</header>

<div class="container">

  <!-- Collapsible Add Stock Drawer (accessible from any tab) -->
  <div class="add-drawer" id="addDrawer">
    <div class="add-row">
      <div class="add-form">
        <strong style="color:var(--cyan);font-size:14px;">เพิ่มหุ้นเข้าพอร์ต:</strong>
        <input type="text" id="newTickerInput" class="add-input" placeholder="เช่น AAPL, AVGO, PTT.BK" onkeydown="if(event.key==='Enter') addStockFromInput()">
        <button id="addStockBtn" class="btn-primary" onclick="addStockFromInput()">เพิ่ม &amp; วิเคราะห์</button>
        <span id="addStatusMsg" style="font-size:13px;color:var(--amber);font-weight:600;"></span>
      </div>
      <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;">
        <small class="muted">เพิ่มด่วน:</small>
        <button class="quick-chip" onclick="quickAdd('AAPL')">+ AAPL</button>
        <button class="quick-chip" onclick="quickAdd('AMZN')">+ AMZN</button>
        <button class="quick-chip" onclick="quickAdd('AVGO')">+ AVGO</button>
        <button class="quick-chip" onclick="quickAdd('COST')">+ COST</button>
        <button class="quick-chip" onclick="quickAdd('BRK-B')">+ BRK-B</button>
        <button class="quick-chip" onclick="quickAdd('PTT.BK')">+ PTT.BK</button>
      </div>
    </div>
  </div>

  <!-- ==================== TAB 1: OVERVIEW & SCREENER ==================== -->
  <section id="tab-overview" class="tab-pane active">
    {pulse_grid_html}

    <div class="section-head">
      <div>
        <div class="section-title">Top 3 อันดับคะแนน Smart DCA สูงสุดวันนี้</div>
        <div class="section-sub">แตะโซนซื้อแล้ว {hit_count} ตัว &middot; คะแนน 80+ จำนวน {high_score_count} ตัว (คลิกการ์ดเพื่อดูกราฟและแผนซื้อ)</div>
      </div>
      <button class="btn-ghost" onclick="switchMainTab('calculator')">คำนวณแบ่งเงินออม →</button>
    </div>
    <div class="top3-grid">
      {top3_cards_html}
    </div>

    <div class="panel-card">
      <div class="screener-toolbar">
        <div>
          <div class="section-title">ตารางสแกนหุ้นทั้งพอร์ต</div>
          <div class="section-sub">คลิกหัวตารางเพื่อเรียงลำดับ · กด <code>/</code> เพื่อค้นหา · คลิกชื่อหุ้นเพื่อดูแผนช้อนซื้อ</div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
          <input type="text" id="screenerSearch" class="search-input" placeholder="ค้นหาชื่อหุ้น... (กด /)" oninput="filterScreenerTable()">
          <div class="filter-pills">
            <button class="f-pill active" data-sf="all" onclick="setScreenerFilter('all', this)">ทั้งหมด ({len(results_sorted)})</button>
            <button class="f-pill" data-sf="hit" onclick="setScreenerFilter('hit', this)">แตะโซนซื้อ ({hit_count})</button>
            <button class="f-pill" data-sf="quality" onclick="setScreenerFilter('quality', this)">คุณภาพสูง Q70+ ({high_quality_count})</button>
            <button class="f-pill" data-sf="score" onclick="setScreenerFilter('score', this)">Score 80+ ({high_score_count})</button>
            <button class="f-pill" data-sf="peg" onclick="setScreenerFilter('peg', this)">PEG &le; 1.25</button>
          </div>
        </div>
      </div>
      <div style="overflow-x:auto;">
        <table id="screenerTable">
          <thead>
            <tr>
              <th onclick="sortScreener(0, false)">หุ้น <span class="sort-ind">⇅</span></th>
              <th onclick="sortScreener(1, true)">ราคาล่าสุด <span class="sort-ind">⇅</span></th>
              <th onclick="sortScreener(2, true)">กรอบ 52W <span class="sort-ind">⇅</span></th>
              <th onclick="sortScreener(3, true)">สถานะ <span class="sort-ind">⇅</span></th>
              <th class="sorted" onclick="sortScreener(4, true)">Dip <span class="sort-ind">▼</span></th>
              <th onclick="sortScreener(5, true)">Quality <span class="sort-ind">⇅</span></th>
              <th onclick="sortScreener(6, true)">RSI <span class="sort-ind">⇅</span></th>
              <th onclick="sortScreener(7, true)">Fwd P/E · PEG <span class="sort-ind">⇅</span></th>
              <th onclick="sortScreener(8, true)">เป้า Wall St <span class="sort-ind">⇅</span></th>
              <th>ตั้งรับ ATR ไม้ 1 / 2 / 3</th>
            </tr>
          </thead>
          <tbody>
            {''.join(screener_rows_html)}
          </tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- ==================== TAB 2: SMART DCA BUDGET CALCULATOR ==================== -->
  <section id="tab-calculator" class="tab-pane">
    <div class="panel-card">
      <div class="section-head">
        <div>
          <div class="section-title">เครื่องคิดเลขแบ่งเงินออม Smart DCA รายเดือน</div>
          <div class="section-sub">กรอกงบออมของคุณ ระบบจะแบ่งสัดส่วนตาม Dip Score + Quality และแตกยอด Core + ไม้ 1–3 ให้ทันที (เรตสด ฿{fx_display}/USD)</div>
        </div>
        <button type="button" class="btn-ghost" id="copyOrderBtn" onclick="copyOrderPlan()">📋 คัดลอกแผนส่งคำสั่ง</button>
      </div>

      <div class="calc-controls">
        <div class="ctrl-group">
          <label for="budgetInput">งบออมเดือนนี้</label>
          <input type="number" id="budgetInput" value="1000" min="10" step="50" oninput="saveAndRecalc()">
        </div>
        <div class="ctrl-group">
          <label for="currencySelect">สกุลเงิน</label>
          <select id="currencySelect" onchange="onCurrencyChange()">
            <option value="USD" selected>USD ($)</option>
            <option value="THB">THB (฿)</option>
          </select>
        </div>
        <div class="ctrl-group" id="fxGroup" style="display:none;">
          <label for="fxInput">เรต บาท / 1 USD</label>
          <input type="number" id="fxInput" value="{fx_display}" min="20" max="50" step="0.05" style="width:110px;" oninput="saveAndRecalc()">
        </div>
        <div class="ctrl-group" style="flex:1;min-width:240px;">
          <label for="modeSelect">สูตรการกระจายเงิน</label>
          <select id="modeSelect" onchange="saveAndRecalc()">
            <option value="smart_dip" selected>Cross-Sectional Smart Dip (เน้นตัวคุณภาพดี + ย่อตัว — แนะนำ)</option>
            <option value="rebalance_dip">⚖️ Rebalance + Smart Dip (เติมตัวต่ำกว่าเป้าหมายพอร์ตจริง + ย่อตัว)</option>
            <option value="equal_mult">Equal + Multiplier (ตั้งต้นเท่ากัน คูณตามตัวคูณ DCA)</option>
            <option value="top3_only">Top 3 Conviction (โฟกัสเฉพาะ 3 อันดับแรก)</option>
          </select>
        </div>
      </div>

      <details class="holdings-panel" id="holdingsPanel">
        <summary>💼 พอร์ตจริงของฉัน &amp; เป้าหมายสัดส่วน (My Holdings &amp; Target Rebalancing) — <span class="muted">{holdings_summary_txt}</span></summary>
        <div class="holdings-body">
          <div style="overflow-x:auto;">
            <table id="holdingsTable">
              <thead>
                <tr>
                  <th>หุ้น</th>
                  <th>จำนวนหุ้นที่ถือ</th>
                  <th>ต้นทุนเฉลี่ย (สกุลหุ้น)</th>
                  <th>เป้าหมาย % (Target)</th>
                  <th>น้ำหนักจริง</th>
                  <th>P&amp;L / สถานะ Rebalance</th>
                </tr>
              </thead>
              <tbody>{holdings_rows_html}</tbody>
            </table>
          </div>
          <div class="holdings-footer">
            <span id="targetWeightSumBadge" class="target-sum-pill">รวมเป้าหมาย: 0% / 100%</span>
            <div style="display:flex;gap:10px;align-items:center;">
              <span id="holdingsStatusMsg" style="font-size:12.5px;color:var(--amber);"></span>
              <button type="button" class="btn-primary" id="saveHoldingsBtn" onclick="saveMyHoldings()">💾 บันทึกพอร์ตจริง &amp; คำนวณ Rebalance</button>
            </div>
          </div>
        </div>
      </details>

      <div class="preset-row">
        <small class="muted">งบด่วน:</small>
        <button class="quick-chip" onclick="setBudgetPreset(500, 'USD')">$500</button>
        <button class="quick-chip" onclick="setBudgetPreset(1000, 'USD')">$1,000</button>
        <button class="quick-chip" onclick="setBudgetPreset(2000, 'USD')">$2,000</button>
        <button class="quick-chip" onclick="setBudgetPreset(10000, 'THB')">฿10,000</button>
        <button class="quick-chip" onclick="setBudgetPreset(20000, 'THB')">฿20,000</button>
        <button class="quick-chip" onclick="setBudgetPreset(50000, 'THB')">฿50,000</button>
      </div>

      <div class="ticker-toggles" id="tickerToggles">
        <span style="font-size:12.5px;color:var(--muted);margin-right:4px;">เลือกหุ้นที่จะออม:</span>
        <button type="button" class="quick-chip" onclick="selectAllTickers(true)">เลือกทั้งหมด</button>
        <button type="button" class="quick-chip" onclick="selectAllTickers(false)" style="color:var(--muted);">ล้างทั้งหมด</button>
      </div>

      <div class="calc-summary-bar">
        <div class="sum-box"><span class="s-label">งบออมรวมทั้งหมด</span><span class="s-val cyan" id="sumTotal">$1,000.00</span></div>
        <div class="sum-box"><span class="s-label">Core ซื้อวันนี้ (Market)</span><span class="s-val green" id="sumBuyNow">$0.00</span></div>
        <div class="sum-box"><span class="s-label">ตั้งรอรับ ไม้ 1 + ไม้ 2</span><span class="s-val cyan" id="sumLimit12">$0.00</span></div>
        <div class="sum-box"><span class="s-label">สำรอง ไม้ 3 (เผื่อวิกฤต)</span><span class="s-val amber" id="sumReserve">$0.00</span></div>
      </div>

      <div class="alloc-bar-wrap">
        <div class="alloc-bar">
          <div class="alloc-seg-now" id="allocSegNow" style="width:70%;"></div>
          <div class="alloc-seg-lim" id="allocSegLim" style="width:25%;"></div>
          <div class="alloc-seg-res" id="allocSegRes" style="width:5%;"></div>
        </div>
        <div class="alloc-bar-legend">
          <span><i style="background:#22c55e"></i> ซื้อทันที <strong id="allocPctNow">70%</strong></span>
          <span><i style="background:#38bdf8"></i> Limit ไม้ 1–2 <strong id="allocPctLim">25%</strong></span>
          <span><i style="background:#facc15"></i> สำรอง ไม้ 3 <strong id="allocPctRes">5%</strong></span>
        </div>
      </div>

      <div style="overflow-x:auto;">
        <table id="calcTable">
          <thead>
            <tr>
              <th>หุ้น</th>
              <th>Dip · Quality</th>
              <th>สัดส่วน</th>
              <th>งบรวมที่ได้</th>
              <th>ซื้อวันนี้</th>
              <th>ไม้ 1 (Limit)</th>
              <th>ไม้ 2 (Limit)</th>
              <th>ไม้ 3 (สำรอง)</th>
            </tr>
          </thead>
          <tbody id="calcTableBody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <!-- ==================== TAB 3: AI DEEP DIVE & CHARTS ==================== -->
  <section id="tab-deepdive" class="tab-pane">
    <div class="picker-bar">
      <button class="btn-ghost" onclick="switchMainTab('overview')" style="padding:5px 10px;font-size:12.5px;">← กลับภาพรวม</button>
      {nav_pills}
      <button class="f-pill active" id="showAllStocksBtn" onclick="filterCards('all', this)" style="margin-left:auto;">ดูทั้งหมด ({len(results_sorted)})</button>
      <button class="btn-ghost" id="toggleCompactBtn" onclick="toggleCompactMode()" style="padding:5px 10px;font-size:12.5px;">🗂️ ย่อกราฟ</button>
    </div>

    {''.join(cards_html)}
  </section>

  <!-- ==================== TAB 4: SMART DCA vs FIXED DCA BACKTEST ==================== -->
  <section id="tab-backtest" class="tab-pane">
    <div class="panel-card">
      <div class="section-head">
        <div>
          <div class="section-title">🧪 ทดสอบย้อนหลัง: Core Smart DCA vs Fixed DCA</div>
          <div class="section-sub">จำลอง Core DCA + Capped Dip Reserve (เพดาน 2 เดือน) + บันได ATR 3 ไม้ + Macro Regime พร้อม XIRR, TWRR Max Drawdown, ค่าธรรมเนียม 0.10% และดอกเบี้ยเงินสด 3%/ปี เทียบ S&amp;P 500</div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <select id="btPeriodSelect" style="background:var(--surface-2);color:#fff;border:1px solid var(--border-strong);border-radius:8px;padding:7px 12px;font-weight:700;font-family:inherit;">
            <option value="2y">ย้อนหลัง 2 ปี</option>
            <option value="3y" selected>ย้อนหลัง 3 ปี</option>
            <option value="5y">ย้อนหลัง 5 ปี</option>
          </select>
          <button id="runBtBtn" class="btn-primary" onclick="runBacktestFromApi()">▶️ รัน Backtest</button>
        </div>
      </div>

      <div id="btStatus" style="font-size:13.5px;color:var(--amber);margin-bottom:12px;"></div>

      <div id="btCrossSectionalBox" class="cs-highlight-bar" style="display:none;">
        <div class="cs-title">🏆 100%-Invested Cross-Sectional Smart DCA (ลงทุนครบ 100% ทุกเดือน โยกงบข้ามตัว — Zero Cash Drag)</div>
        <div class="calc-summary-bar" style="margin:8px 0 0 0;">
          <div class="sum-box"><span class="s-label">Equal-Weight Fixed DCA</span><span class="s-val" id="csFixedRet">-</span></div>
          <div class="sum-box"><span class="s-label">Cross-Sectional Smart DCA</span><span class="s-val green" id="csSmartRet">-</span></div>
          <div class="sum-box"><span class="s-label">Portfolio Alpha (Zero Cash Drag)</span><span class="s-val cyan" id="csAlpha">-</span></div>
          <div class="sum-box"><span class="s-label">Portfolio TWRR MaxDD</span><span class="s-val" id="csMaxDD">-</span></div>
        </div>
        <div class="bt-bars" id="csCompareBars"></div>
      </div>

      <div class="calc-summary-bar" id="btSummaryBar" style="display:none;">
        <div class="sum-box"><span class="s-label">Fixed DCA (รวม / XIRR)</span><span class="s-val" id="btFixedRet">-</span></div>
        <div class="sum-box"><span class="s-label">Smart DCA 3 ไม้ (รวม / XIRR)</span><span class="s-val green" id="btSmartRet">-</span></div>
        <div class="sum-box"><span class="s-label">ส่วนต่าง (Alpha)</span><span class="s-val cyan" id="btAlpha">-</span></div>
        <div class="sum-box"><span class="s-label">TWRR Max Drawdown เฉลี่ย</span><span class="s-val" id="btMaxDD">-</span></div>
        <div class="sum-box" id="btBenchBox" style="display:none;"><span class="s-label">Benchmark: S&amp;P 500 DCA</span><span class="s-val cyan" id="btBenchVal">-</span></div>
      </div>

      <div style="overflow-x:auto;">
        <table id="btTable" style="display:none;">
          <thead>
            <tr>
              <th>หุ้น</th>
              <th>ช่วงเวลา</th>
              <th>Fixed DCA (XIRR)</th>
              <th>Smart DCA (XIRR)</th>
              <th>Alpha</th>
              <th>ต้นทุนเฉลี่ย (Fix → Smart)</th>
              <th>Max DD (TWRR)</th>
              <th>ช้อน Limit</th>
            </tr>
          </thead>
          <tbody id="btTableBody"></tbody>
        </table>
      </div>
    </div>
  </section>

  <footer class="disclaimer-footer">
    <strong>⚠️ ข้อจำกัดความรับผิดชอบ (Disclaimer):</strong>
    ข้อมูล คะแนน Dip Score บทวิเคราะห์จาก AI CIO และผลจำลอง Backtest บนหน้านี้จัดทำขึ้นเพื่อการศึกษาและช่วยประกอบการตัดสินใจเท่านั้น
    ไม่ใช่คำแนะนำการลงทุนหรือการชักชวนให้ซื้อขายหลักทรัพย์ ผลการดำเนินงานในอดีตไม่ได้เป็นสิ่งยืนยันถึงผลตอบแทนในอนาคต
    ผู้ลงทุนควรศึกษาข้อมูลและประเมินความเสี่ยงที่ยอมรับได้ก่อนตัดสินใจลงทุนทุกครั้ง
  </footer>

</div>

<div class="modal-backdrop" id="tokenModal" role="dialog" aria-modal="true" aria-labelledby="tokenModalTitle">
  <div class="modal-card">
    <h3 class="modal-title" id="tokenModalTitle">🔐 ยืนยันตัวตน (Admin Token)</h3>
    <p class="modal-desc">กรุณากรอก <code>SMART_DCA_ADMIN_TOKEN</code> เพื่อแก้ไขพอร์ตหรือรีเฟรชข้อมูล (เก็บไว้เฉพาะในแท็บนี้)</p>
    <input type="password" id="adminTokenInput" class="modal-input" placeholder="กรอก Admin Token..." autocomplete="off">
    <div class="modal-actions">
      <button type="button" class="btn-ghost" id="tokenCancelBtn">ยกเลิก</button>
      <button type="button" class="btn-primary" id="tokenSubmitBtn">ยืนยัน</button>
    </div>
  </div>
</div>

<div class="toast-banner" id="toastBanner"></div>

<script>
const CHART_CONFIGS = {charts_json};
const LIVE_FX_USD_THB = {fx_display};
const LIVE_FX_RATES = {fx_rates_json};
</script>
<script>
{dashboard_js}
</script>
</body>
</html>"""

    out_path = ROOT_DIR / "trade_plan.html"
    fd, tmp_name = tempfile.mkstemp(prefix=".trade_plan_", suffix=".tmp", dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            tmp_f.write(html)
        os.replace(tmp_name, out_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return out_path
