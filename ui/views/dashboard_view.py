"""
KIS Auto Trading - Consolidated Dashboard & Portfolio Views
자산 개요, 포트폴리오 리스크 매트릭스, 주문/체결 내역, 실현 손익 분석을 탭(Tab)으로 통합
"""
import time
import datetime
import pandas as pd
import streamlit as st
from core.stock_code import normalize_stock_code
from ui.flash import flash
import streamlit.components.v1 as components
import plotly.graph_objects as go
from time_utils import now_str, today
from telegram_notifier import notifier
from ui.styles import render_interactive_stock_chart
import app_config as config

def _extract_change_rate(h: dict) -> float:
    """보유 종목 데이터에서 당일 등락률을 다중 필드 및 전일대비 직접 계산으로 안전 추출"""
    cr = h.get("change_rate")
    if cr is not None and cr != 0.0:
        return float(cr)
    raw_fltt = h.get("fltt_rt")
    if raw_fltt and str(raw_fltt).strip() not in ("0", "0.0", "0.00", "0.00000000", ""):
        try:
            return float(raw_fltt)
        except Exception:
            pass
    raw_prdy = h.get("prdy_ctrt")
    if raw_prdy and str(raw_prdy).strip() not in ("0", "0.0", "0.00", ""):
        try:
            return float(raw_prdy)
        except Exception:
            pass
    diff = float(h.get("diff_amt", 0.0) or 0.0)
    curr = float(h.get("current_price", 0.0) or 0.0)
    if diff != 0 and curr > 0 and (curr - diff) > 0:
        return (diff / (curr - diff)) * 100.0
    return 0.0

def _calculate_holding_sell_conditions(h: dict, pos_info: dict) -> dict:
    """보유 종목별 1차 익절, 2차 익절(추세추종), 손절 조건 계산"""
    try:
        import app_config as config
    except ImportError:
        import config

    code = str(h.get("code", "")).strip().lstrip("'")
    is_overseas = not (code.isdigit() and len(code) == 6)
    curr_p = float(h.get("current_price", 0.0) or 0.0)
    avg_p = float(h.get("avg_buy_price", h.get("avg_price", 0.0)) or 0.0)

    pos_info = pos_info or {}
    strat_key = pos_info.get("strategy", "momentum")
    strat_disp = pos_info.get("strategy_display_name", "")
    eff_settings = config.get_effective_strategy_settings(strat_key)

    is_monthly = any(k in f"{strat_key} {strat_disp}".lower() for k in ("monthly", "월봉", "gtaa"))
    if is_monthly:
        # 월봉 전략: 사용자가 strategy_settings['monthly_trend']에 명시 설정한 값 우선, 없으면 월봉 기본값(+20%, -7%, 8%) 적용
        strat_custom = config.get_strategy_settings("monthly_trend")
        tp_rate = float(strat_custom.get("target_profit_rate") or eff_settings.get("target_profit_rate", 0.20))
        sl_rate = float(strat_custom.get("stop_loss_rate") or eff_settings.get("stop_loss_rate", -0.07))
        trailing_pct = float(strat_custom.get("trailing_stop_pct") or eff_settings.get("trailing_stop_pct", 0.08))

        # 전역 단기 모멘텀 설정(5% 익절, 3.5% 손절 등)이 유입되는 것을 방지하기 위한 안전장치
        if tp_rate < 0.10:
            tp_rate = 0.20
        if sl_rate > -0.05:
            sl_rate = -0.07
        if trailing_pct < 0.05:
            trailing_pct = 0.08
    else:
        tp_rate = float(eff_settings.get("target_profit_rate", 0.05))
        sl_rate = float(eff_settings.get("stop_loss_rate", -0.035))
        trailing_pct = float(eff_settings.get("trailing_stop_pct", 0.06))

    if sl_rate > 0:
        sl_rate = -sl_rate

    is_partial_sold = bool(pos_info.get("is_partial_sold", False))
    highest_p = float(pos_info.get("highest_price", max(avg_p, curr_p)) or max(avg_p, curr_p))

    tp_price = avg_p * (1.0 + tp_rate) if avg_p > 0 else 0.0
    sl_price = avg_p * (1.0 + sl_rate) if avg_p > 0 else 0.0
    ts_price = highest_p * (1.0 - trailing_pct) if highest_p > 0 else 0.0

    unit = "$" if is_overseas else "원"
    fmt = "{:,.2f}" if is_overseas else "{:,.0f}"

    return {
        "is_overseas": is_overseas,
        "is_monthly": is_monthly,
        "unit": unit,
        "avg_price": avg_p,
        "current_price": curr_p,
        "tp_rate": tp_rate,
        "tp_price": tp_price,
        "tp_text": f"{fmt.format(tp_price)}{unit} (+{tp_rate*100:.1f}%)" if tp_price > 0 else "-",
        "sl_rate": sl_rate,
        "sl_price": sl_price,
        "sl_text": f"{fmt.format(sl_price)}{unit} ({sl_rate*100:.1f}%)" if sl_price > 0 else "-",
        "trailing_pct": trailing_pct,
        "ts_price": ts_price,
        "ts_text": f"{fmt.format(ts_price)}{unit}" if ts_price > 0 else "-",
        "highest_price": highest_p,
        "is_partial_sold": is_partial_sold,
        "strat_key": strat_key,
        "strat_disp": pos_info.get("strategy_display_name", strat_key)
    }

def render_overview_tab(api, screener, summary, holdings, proposals, holding_codes):
    """자산 개요 탭 (Overview)"""
    premarket_time = config.get_setting("premarket_time", "15:10")
    try:
        from scheduler import get_screening_and_order_times
        (s_h, s_m), (o_h, o_m) = get_screening_and_order_times()
        order_time_str = f"{o_h:02d}:{o_m:02d}"
    except Exception:
        order_time_str = "15:15"

    st.markdown(f"""
        <div class="timeline-container">
            <div style="font-size: 0.78rem; font-weight: 700; color: #38bdf8; margin-bottom: 8px;">⏱️ 일일 5단계 운영 타임라인</div>
            <div style="display: flex; gap: 10px; font-size: 0.75rem; color: #cbd5e1; flex-wrap: wrap;">
                <span><b>09:00</b> 시초가 손절 감시</span> ➔
                <span><b>09:05~15:05</b> 실시간 익절/손절 감시</span> ➔
                <span style="color: #38bdf8; font-weight: 700;"><b>{premarket_time}</b> 거래량 1.054배 종가 평가</span> ➔
                <span><b>{order_time_str}</b> 상위종목 주문 발주</span> ➔
                <span><b>15:30</b> 장마감 정산</span>
            </div>
        </div>
    """, unsafe_allow_html=True)

    col1, col2, col3, col4 = st.columns(4)
    with col1:
        st.metric(label="총 평가 자산", value=f"{summary.get('tot_asset', 0):,.0f} 원")
    with col2:
        st.metric(label="주문 가능 예수금", value=f"{summary.get('cash_balance', 0):,.0f} 원")
    with col3:
        st.metric(label="보유 주식 평가금", value=f"{summary.get('stock_eval_amt', 0):,.0f} 원")
    with col4:
        pfls = summary.get('total_profit_loss', 0)
        st.metric(label="총 평가 손익", value=f"{pfls:+,.0f} 원", delta=f"{pfls:+,.0f} 원")

    st.divider()

    c_left, c_right = st.columns([1, 1])
    with c_left:
        st.subheader(f"🌅 {premarket_time} 종가 매수 추천 Top")
        buy_list = proposals.get("buy_proposals", [])
        if not buy_list:
            st.info("현재 매수 조건을 통과한 추천 종목이 없습니다. (100점 만점 기준 60점 이상 & 수급 필수 게이트 충족 필요)")
            top_cands = proposals.get("top_candidates", [])
            if top_cands:
                st.markdown("**👀 [관망 후보 Top 3 (매수 추천 아님)]**")
                for idx, c in enumerate(top_cands[:3], 1):
                    disq = c.get('disqualify_reason', '기준 미달')
                    st.markdown(f"- **{idx}위. {c['name']} ({c['code']})** | 현재가: `{c.get('current_price', 0):,.0f}원` | **{c.get('score', 0)}점** <small style='color:#94a3b8;'>(사유: {disq})</small>", unsafe_allow_html=True)

                with st.expander("📈 관망 후보 차트 보기 (선택형)", expanded=False):
                    cand_names = [f"{idx}위. {c['name']} ({c['code']})" for idx, c in enumerate(top_cands[:3], 1)]
                    sel_cand_idx = st.selectbox(
                        "확인할 후보 종목 선택",
                        range(len(cand_names)),
                        format_func=lambda i: cand_names[i],
                        key="cand_chart_sel"
                    )
                    sel_c = top_cands[sel_cand_idx]
                    render_interactive_stock_chart(
                        api_client=api,
                        screener_engine=screener,
                        code=sel_c['code'],
                        name=sel_c['name'],
                        chart_key=f"dash_cand_{sel_c['code']}"
                    )
        else:
            for b in buy_list[:3]:
                buy_tag = "🔄 추가매수" if b.get("code") in holding_codes else "🆕 신규매수"
                strat_tag = f" `[{b.get('strategy_display_name', '')}]`" if b.get('strategy_display_name') else ""
                t_sc = b.get("trend_score")
                s_sc = b.get("supply_score")
                m_sc = b.get("momentum_score")
                f_sc = b.get("futures_score")
                score_details = []
                if t_sc is not None: score_details.append(f"추세 {t_sc}")
                if s_sc is not None: score_details.append(f"수급 {s_sc}")
                if m_sc is not None: score_details.append(f"모멘텀 {m_sc}")
                if f_sc is not None: score_details.append(f"선물 {f_sc}")
                if b.get("w52_drop_rate") is not None: score_details.append(f"낙폭 {b['w52_drop_rate']:+.1f}%")
                detail_str = f" ({'/'.join(score_details)})" if score_details else ""
                st.markdown(f"**{buy_tag} [{b['name']} ({b['code']})]{strat_tag}** 현재가: `{b['current_price']:,.0f}원` | **총점: `{b['score']}점`**{detail_str}")
                st.caption(f"⚡ 보정 거래량: {b.get('adjusted_volume', 0):,.0f}주 (20일평균 대비 {b.get('vol_ratio', 0)}%)")
                st.caption(" • ".join(b.get("reasons", [])))

    with c_right:
        st.subheader("🚨 매도 & 리스크 알림")
        sell_list = proposals.get("sell_proposals", [])
        if not sell_list:
            st.success("현재 매도가 시급한 보유 종목이 없습니다.")
        else:
            for s in sell_list:
                urgent_badge = "🚨 [긴급 손절]" if s.get("is_urgent") else "⚠️ [매도 신호]"
                sell_type = s.get("sell_type", "매도")
                st.warning(f"**{urgent_badge} [{s['name']} ({s['code']})]** {sell_type} | 수익률: **{s['profit_rate']:+.2f}%** | 매도수량: {s['sell_qty']}주\n- {', '.join(s.get('reasons', []))}")

    st.divider()
    st.subheader("📦 현재 보유 주식 요약 & 인터랙티브 차트")
    if not holdings:
        st.info("현재 계좌에 보유 중인 주식이 없습니다.")
    else:
        # 수익률 아이콘 포함 HTML 테이블 렌더링 (플러스=빨강 ▲, 마이너스=파랑 ▼)
        # st.components.v1.html() 내 다크모드 글자색(#f8fafc, #38bdf8) 명시 적용
        positions_state = screener.position_tracker.load_positions_state() if hasattr(screener, "position_tracker") else {}
        html_rows = []
        for h in holdings:
            pr = float(h.get("profit_rate", 0))
            if pr > 0:
                icon_html = '<span style="display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;font-size:0.75rem;font-weight:800;color:#ff4d4f;border:1px solid #ff4d4f;">▲</span>'
                pr_color = "#ff4d4f"
            elif pr < 0:
                icon_html = '<span style="display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;font-size:0.75rem;font-weight:800;color:#38bdf8;border:1px solid #38bdf8;">▼</span>'
                pr_color = "#38bdf8"
            else:
                icon_html = '<span style="display:inline-flex;align-items:center;justify-content:center;width:20px;height:20px;border-radius:50%;font-size:0.75rem;font-weight:800;color:#94a3b8;border:1px solid #64748b;">•</span>'
                pr_color = "#94a3b8"

            pnl = float(h.get('profit_loss', 0))
            pnl_color = "#ff4d4f" if pnl > 0 else "#38bdf8" if pnl < 0 else "#94a3b8"

            cr = _extract_change_rate(h)
            cr_color = "#ff4d4f" if cr > 0 else "#38bdf8" if cr < 0 else "#94a3b8"

            h_code = str(h.get("code", "")).strip().lstrip("'")
            code_6 = normalize_stock_code(h_code)
            pos_info = positions_state.get(code_6) or positions_state.get(h_code) or positions_state.get(h_code.lstrip("0")) or {}

            # positions_state에 없으면 proposals(추천 이력)에서 진입 전략 역추적
            if not pos_info and hasattr(screener, "_get_holding_strategy"):
                try:
                    strat_inst = screener._get_holding_strategy(code_6, proposals=proposals)
                    if strat_inst:
                        pos_info = {
                            "strategy": strat_inst.name,
                            "strategy_display_name": getattr(strat_inst, "display_name", strat_inst.name)
                        }
                except Exception:
                    pass

            strat_key = pos_info.get("strategy", "")
            strat_disp = pos_info.get("strategy_display_name", "")
            s_combined = f"{strat_key} {strat_disp}".lower()

            if any(k in s_combined for k in ("cup", "handle", "컵앤핸들", "컵")):
                strat_badge = '<span style="background:#831843;color:#fbcfe8;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">🏆 컵앤핸들</span>'
            elif any(k in s_combined for k in ("monthly", "월봉", "월간", "gtaa")):
                strat_badge = '<span style="background:#7c2d12;color:#fdba74;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">📅 월봉 10이평</span>'
            elif any(k in s_combined for k in ("rebound", "반등", "52주", "신저가")):
                strat_badge = '<span style="background:#1e3a8a;color:#93c5fd;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">📉 52주 반등</span>'
            elif any(k in s_combined for k in ("multi", "&", "슈퍼", "super", "복수")):
                strat_badge = '<span style="background:#581c87;color:#d8b4fe;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">🌟 슈퍼시그널</span>'
            elif any(k in s_combined for k in ("momentum", "모멘텀", "추세")):
                strat_badge = '<span style="background:#064e3b;color:#6ee7b7;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">🚀 모멘텀</span>'
            elif pos_info:
                strat_badge = f'<span style="background:#064e3b;color:#6ee7b7;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">🚀 {strat_disp or strat_key}</span>'
            else:
                strat_badge = '<span style="background:#334155;color:#94a3b8;padding:2px 6px;border-radius:4px;font-size:0.75rem;font-weight:600;">ℹ️ 일반/수동</span>'

            cond = _calculate_holding_sell_conditions(h, pos_info)
            if cond.get("is_monthly"):
                cond_cell = f"""
                    <div style="font-size:0.75rem;line-height:1.35;white-space:nowrap;">
                        <span style="color:#fdba74;font-weight:700;">📉 월봉 10이평 하향이탈 시 전량 매도</span><br>
                        <span style="color:#10b981;font-weight:600;">🎯 익절: {cond['tp_text']} <span style="font-size:0.7rem;color:#6ee7b7;">(트레일링 -{cond['trailing_pct']*100:.1f}%)</span></span><br>
                        <span style="color:#ef4444;font-weight:600;">🚨 비상손절: {cond['sl_text']}</span>
                    </div>
                """
            elif cond["is_partial_sold"]:
                cond_cell = f"""
                    <div style="font-size:0.75rem;line-height:1.35;white-space:nowrap;">
                        <span style="color:#c084fc;font-weight:700;">🏆 2차 러너 (잔여)</span><br>
                        <span style="color:#cbd5e1;">고점(-{cond['trailing_pct']*100:.1f}%) or 20일선</span><br>
                        <span style="color:#ef4444;font-weight:600;">🚨 손절: {cond['sl_text']}</span>
                    </div>
                """
            else:
                cond_cell = f"""
                    <div style="font-size:0.75rem;line-height:1.35;white-space:nowrap;">
                        <span style="color:#10b981;font-weight:700;">🎯 1차: {cond['tp_text']} <span style="font-size:0.7rem;color:#6ee7b7;">(50%)</span></span><br>
                        <span style="color:#ef4444;font-weight:600;">🚨 손절: {cond['sl_text']} <span style="font-size:0.7rem;color:#fca5a5;">(전량)</span></span>
                    </div>
                """

            html_rows.append(f"""
                <tr style="border-bottom:1px solid #1e293b;">
                    <td style="text-align:center;padding:10px 8px;">{icon_html}</td>
                    <td style="padding:10px 8px;font-weight:700;color:#38bdf8;">{h.get('name', '')}</td>
                    <td style="padding:10px 8px;color:#94a3b8;font-size:0.8rem;">{h.get('code', '')}</td>
                    <td style="text-align:center;padding:10px 8px;">{strat_badge}</td>
                    <td style="text-align:right;padding:10px 8px;color:#f8fafc;font-weight:600;">{int(h.get('quantity', h.get('qty', 0))):,}주</td>
                    <td style="text-align:right;padding:10px 8px;color:#cbd5e1;">{float(h.get('avg_buy_price', h.get('avg_price', 0))):,.0f}원</td>
                    <td style="text-align:right;padding:10px 8px;color:#f8fafc;font-weight:600;">{float(h.get('current_price', 0)):,.0f}원</td>
                    <td style="text-align:right;padding:10px 8px;color:{cr_color};font-weight:600;">{cr:+.2f}%</td>
                    <td style="text-align:right;padding:10px 8px;color:{pr_color};font-weight:700;">{pr:+.2f}%</td>
                    <td style="text-align:right;padding:10px 8px;color:{pnl_color};font-weight:700;">{pnl:+,.0f}원</td>
                    <td style="text-align:left;padding:8px 8px;">{cond_cell}</td>
                    <td style="text-align:right;padding:10px 8px;color:#f8fafc;font-weight:600;">{float(h.get('eval_amount', 0)):,.0f}원</td>
                </tr>
            """)
        html_table = f"""
        <div class="holdings-container">
        <style>
            .holdings-container {{
                background: #0b0f19;
                border: 1px solid #1e293b;
                border-radius: 12px;
                padding: 12px;
                box-sizing: border-box;
                overflow-x: auto;
            }}
            .holdings-table {{
                width: 100%;
                border-collapse: collapse;
                font-size: 0.88rem;
            }}
            .holdings-table th {{
                background: #1e293b;
                color: #f1f5f9;
                font-weight: 700;
                padding: 10px 8px;
                border-bottom: 2px solid #334155;
                white-space: nowrap;
            }}
            .holdings-table tr:hover {{
                background-color: rgba(30, 41, 59, 0.4);
            }}
        </style>
        <table class="holdings-table">
            <thead>
                <tr>
                    <th style="text-align:center;">수익</th>
                    <th style="text-align:left;">종목명</th>
                    <th style="text-align:left;">코드</th>
                    <th style="text-align:center;">진입전략</th>
                    <th style="text-align:right;">보유수량</th>
                    <th style="text-align:right;">매입평균가</th>
                    <th style="text-align:right;">현재가</th>
                    <th style="text-align:right;">당일등락률</th>
                    <th style="text-align:right;">수익률(%)</th>
                    <th style="text-align:right;">평가손익(원)</th>
                    <th style="text-align:left;">매도 조건 (익절/손절)</th>
                    <th style="text-align:right;">평가금액(원)</th>
                </tr>
            </thead>
            <tbody>
                {''.join(html_rows)}
            </tbody>
        </table>
        </div>
        """
        if hasattr(st, "html"):
            st.html(html_table)
        else:
            components.html(html_table, height=90 + len(holdings) * 56, scrolling=True)

        # 진입 전략 수동 변경/재분류 UI
        with st.expander("🛠️ 보유 종목 진입 전략 수동 변경 / 재분류", expanded=False):
            col_sel, col_strat, col_btn = st.columns([3, 3, 2])
            with col_sel:
                strat_edit_code = st.selectbox(
                    "대상 보유 종목 선택",
                    [h["code"] for h in holdings],
                    format_func=lambda c: next((f"{h.get('name', c)} ({c})" for h in holdings if h["code"] == c), c),
                    key="strat_edit_stock_sel"
                )
            with col_strat:
                target_h = next((h for h in holdings if h["code"] == strat_edit_code), {})
                target_code_6 = normalize_stock_code(strat_edit_code)
                curr_pos = positions_state.get(target_code_6) or positions_state.get(strat_edit_code) or {}
                curr_st = curr_pos.get("strategy", "momentum")
                strat_options = {
                    "momentum": "🚀 모멘텀 추세추종",
                    "rebound": "📉 52주 신저가 반등",
                    "monthly_trend": "📅 월봉 10이평 (GTAA)",
                    "cup_and_handle": "🏆 컵앤핸들 돌파 (Cup & Handle)",
                    "multi": "🌟 슈퍼시그널 (복수 알고리즘)",
                    "manual": "ℹ️ 일반 / 수동 매수"
                }
                cur_idx = list(strat_options.keys()).index(curr_st) if curr_st in strat_options else 0
                new_strat = st.selectbox(
                    "변경할 진입 전략",
                    list(strat_options.keys()),
                    index=cur_idx,
                    format_func=lambda k: strat_options[k],
                    key="strat_edit_choice_sel"
                )
            with col_btn:
                st.write("")
                st.write("")
                if st.button("💾 전략 저장", key="strat_edit_apply_btn", width="stretch"):
                    if hasattr(screener, "position_tracker"):
                        screener.position_tracker.set_position_strategy(
                            code=strat_edit_code,
                            strategy=new_strat,
                            strategy_display_name=strat_options[new_strat],
                            name=target_h.get("name", strat_edit_code),
                            avg_buy_price=float(target_h.get("avg_buy_price", target_h.get("avg_price", 0))),
                            current_price=float(target_h.get("current_price", 0))
                        )
                        flash(f"✅ [{target_h.get('name', strat_edit_code)}] 전략이 '{strat_options[new_strat]}'(으)로 변경 및 저장되었습니다!")
                        st.rerun()

        holding_options = [
            f"{h.get('name', '')} ({h.get('code', '')}) | 평단가: {float(h.get('avg_buy_price', h.get('avg_price', 0))):,.0f}원 | 수익률: {float(h.get('profit_rate', h.get('pnl_rate', 0))):+.2f}%"
            for h in holdings
        ]
        selected_idx = st.selectbox(
            "차트를 확인할 보유 종목을 선택하세요",
            range(len(holdings)),
            format_func=lambda i: holding_options[i],
            key="overview_holding_chart_select"
        )
        selected_h = holdings[selected_idx]
        sel_code_6 = normalize_stock_code(selected_h["code"])
        sel_pos = positions_state.get(sel_code_6) or positions_state.get(selected_h["code"]) or {}
        sel_cond = _calculate_holding_sell_conditions(selected_h, sel_pos)

        with st.expander(f"📊 {selected_h['name']} ({selected_h['code']}) 실시간 차트 & 지표 상세", expanded=False):
            # 종목별 매도 조건 & 시나리오 안내 카드
            if sel_cond.get("is_monthly"):
                st.markdown(f"""
                <div style="background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:12px 16px;margin-bottom:14px;">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
                        <div style="font-size:0.9rem;font-weight:700;color:#38bdf8;">
                            🎯 [{selected_h['name']}] 매도 시나리오 & 목표 기준 <small style="color:#fdba74;font-weight:600;">(진입전략: 📅 월봉 10이평 GTAA)</small>
                        </div>
                        <div><span style="background:#7c2d12;color:#fdba74;padding:3px 8px;border-radius:6px;font-weight:700;">📅 월봉 10이평 추세 홀딩 중</span></div>
                    </div>
                    <div style="display:grid;grid-template-columns:repeat(auto-fit, minmax(180px, 1fr));gap:10px;font-size:0.82rem;">
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #f97316;">
                            <span style="color:#94a3b8;">📉 핵심 매도 신호</span><br>
                            <b style="color:#fdba74;font-size:0.95rem;">월봉 10이평 하향이탈</b> <span style="color:#fdba74;font-size:0.75rem;">(전량 현금화)</span>
                        </div>
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #10b981;">
                            <span style="color:#94a3b8;">🎯 목표 익절 (트레일링)</span><br>
                            <b style="color:#10b981;font-size:0.95rem;">{sel_cond['tp_text']}</b> <span style="color:#6ee7b7;font-size:0.75rem;">(고점 -{sel_cond['trailing_pct']*100:.1f}%)</span>
                        </div>
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #ef4444;">
                            <span style="color:#94a3b8;">🚨 일봉 비상 손절</span><br>
                            <b style="color:#ef4444;font-size:0.95rem;">{sel_cond['sl_text']}</b> <span style="color:#fca5a5;font-size:0.75rem;">(급락 원금보호)</span>
                        </div>
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #38bdf8;">
                            <span style="color:#94a3b8;">⏳ 보유 원칙</span><br>
                            <b style="color:#f1f5f9;font-size:0.85rem;">월봉 유지 시 무기한</b> <span style="color:#94a3b8;font-size:0.75rem;">(타임컷 미적용)</span>
                        </div>
                    </div>
                </div>
                """, unsafe_allow_html=True)
            else:
                status_badge = (
                    '<span style="background:#581c87;color:#e9d5ff;padding:3px 8px;border-radius:6px;font-weight:700;">🏆 1차 익절 완료 (잔여 50% 추세 러너 홀딩)</span>'
                    if sel_cond['is_partial_sold']
                    else '<span style="background:#064e3b;color:#6ee7b7;padding:3px 8px;border-radius:6px;font-weight:700;">🎯 1차 익절 대기 중 (50% 분할 매도 대기)</span>'
                )
                st.markdown(f"""
                <div style="background:#0f172a;border:1px solid #1e293b;border-radius:10px;padding:12px 16px;margin-bottom:14px;">
                    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;flex-wrap:wrap;gap:8px;">
                        <div style="font-size:0.9rem;font-weight:700;color:#38bdf8;">
                            🎯 [{selected_h['name']}] 매도 시나리오 & 목표 기준 <small style="color:#94a3b8;font-weight:400;">(진입전략: {sel_cond['strat_disp'] or sel_cond['strat_key']})</small>
                        </div>
                        <div>{status_badge}</div>
                    </div>
                    <div style="display:grid;grid-template-columns:repeat(auto-fit, minmax(180px, 1fr));gap:10px;font-size:0.82rem;">
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #10b981;">
                            <span style="color:#94a3b8;">🎯 1차 목표 익절가</span><br>
                            <b style="color:#10b981;font-size:0.95rem;">{sel_cond['tp_text']}</b> <span style="color:#6ee7b7;font-size:0.75rem;">(50% 분할)</span>
                        </div>
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #c084fc;">
                            <span style="color:#94a3b8;">🏆 2차 추세 익절</span><br>
                            <b style="color:#c084fc;font-size:0.95rem;">고점대비 -{sel_cond['trailing_pct']*100:.1f}%</b> <span style="color:#cbd5e1;font-size:0.75rem;">or 20일선 이탈</span>
                        </div>
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #ef4444;">
                            <span style="color:#94a3b8;">🚨 손절 기준가</span><br>
                            <b style="color:#ef4444;font-size:0.95rem;">{sel_cond['sl_text']}</b> <span style="color:#fca5a5;font-size:0.75rem;">(전량 손절)</span>
                        </div>
                        <div style="background:#111827;padding:8px 12px;border-radius:6px;border-left:3px solid #38bdf8;">
                            <span style="color:#94a3b8;">⏳ 타임컷 & 기타</span><br>
                            <b style="color:#f1f5f9;font-size:0.85rem;">12영업일 미달시 청산</b> <span style="color:#94a3b8;font-size:0.75rem;">(데드크로스시 매도)</span>
                        </div>
                    </div>
                </div>
                """, unsafe_allow_html=True)

            render_interactive_stock_chart(
                api_client=api,
                screener_engine=screener,
                code=selected_h["code"],
                name=selected_h["name"],
                avg_buy_price=float(selected_h.get("avg_buy_price", 0)),
                profit_rate=float(selected_h.get("profit_rate", 0)),
                chart_key=f"dash_hold_{selected_h['code']}",
                exit_conditions=sel_cond
            )

def _get_sell_button_style(sell_type: str, is_urgent: bool) -> tuple:
    """매도 유형에 따른 버튼 key 접두사와 아이콘/텍스트 반환"""
    if is_urgent or "긴급" in sell_type or "손절" in sell_type:
        return "urgent", "🚨 긴급 매도"
    if "타임컷" in sell_type:
        return "timecut", "⏳ 타임컷 매도"
    if "RSI" in sell_type or "과열" in sell_type:
        return "rsi", "🔥 RSI 매도"
    if "익절" in sell_type or "트레일링" in sell_type:
        return "profit", "🎯 익절 매도"
    if "데드크로스" in sell_type or "청산" in sell_type:
        return "deadcross", "📉 청산 매도"
    return "default", "⚡ 매도"

def render_risk_tab(api, screener, holdings, proposals, realtime_detection_fragment):
    """포지션 & 리스크 관리 탭 (Risk Matrix)"""
    col_btn1, col_btn2 = st.columns([1.2, 1.8])
    with col_btn1:
        realtime_on = st.toggle(
            "⚡ 실시간 고속 감시 (5분 주기)",
            value=st.session_state.get("realtime_detect_on", False),
            key="realtime_detect_toggle",
            help="5분 주기로 차트 조회 없이 잔고 기반 긴급 손절, 목표 익절, 트레일링 스탑을 초고속(<1초) 감시합니다."
        )
    with col_btn2:
        sub_c1, sub_c2 = st.columns(2)
        with sub_c1:
            if st.button("⚡ 고속 체크", key="btn_fast_check", width="stretch", help="손절/익절/트레일링스탑 리스크 신호를 즉시 검사합니다 (소요시간 < 1초)."):
                with st.spinner("리스크 신호 고속 분석 중..."):
                    updated = screener.check_sell_signals_now(fast_mode=True)
                    st.session_state["last_check_time"] = now_str()
                    st.session_state.pop("cached_proposals_data", None)
                    st.session_state.pop("last_proposals_fetch_ts", None)
                    flash(f"✅ 고속 체크 완료: {len(updated.get('sell_proposals', []))}건 감지")
                    st.rerun()
        with sub_c2:
            if st.button("🔍 정밀 분석", key="btn_full_check", width="stretch", help="일봉 차트 60개와 보조지표(데드크로스, 볼린저밴드 등)를 포함하여 전체 매도 신호를 정밀 분석합니다."):
                with st.spinner("보유 주식 기술적 지표 정밀 분석 중..."):
                    updated = screener.check_sell_signals_now(fast_mode=False)
                    st.session_state["last_check_time"] = now_str()
                    st.session_state.pop("cached_proposals_data", None)
                    st.session_state.pop("last_proposals_fetch_ts", None)
                    flash(f"✅ 정밀 매도 신호 재분석 완료: {len(updated.get('sell_proposals', []))}건 감지")
                    st.rerun()

    if realtime_on:
        st.session_state["realtime_detect_on"] = True
        st.info("⚡ 실시간 고속 감시가 활성화되었습니다. 5분마다 손절·목표익절·트레일링스탑을 초고속으로 자동 감시합니다.")
        realtime_detection_fragment()
    else:
        st.session_state["realtime_detect_on"] = False

    last_check_time = st.session_state.get("last_check_time")
    if last_check_time:
        st.caption(f"⏰ 마지막 매도 신호 체크: {last_check_time}")

    st.divider()

    sell_list = proposals.get("sell_proposals", [])
    if sell_list:
        st.warning(f"⚠️ **{len(sell_list)}건**의 매도 시그널이 감지되었습니다.")
        for s_idx, s_item in enumerate(sell_list):
            is_urgent = s_item.get("is_urgent", False)
            sell_type = s_item.get("sell_type", "매도")
            header_icon = "🚨 [긴급 손절]" if is_urgent else "⚠️ [매도 신호]"
            
            with st.expander(f"{header_icon} {s_item['name']} ({s_item['code']}) • {sell_type} • 수익률 {s_item['profit_rate']:+.2f}%", expanded=True):
                sc1, sc2, sc3, sc4 = st.columns([2.5, 2.0, 2.0, 2.0])
                with sc1:
                    st.write(f"**보유량:** `{s_item['holding_qty']:,}주` | **권고 매도량:** `{s_item.get('sell_qty', s_item['holding_qty']):,}주`")
                    st.write(f"**현재가:** `{s_item['current_price']:,.0f}원` | **평가손익:** `{s_item['profit_loss']:+,.0f}원`")
                    for r in s_item.get("reasons", []):
                        st.caption(f"• {r}")
                
                with sc2:
                    sell_ord_type = st.radio(
                        "매도 유형",
                        ["시장가", "지정가"],
                        horizontal=True,
                        key=f"sell_type_{s_item['code']}_{s_idx}",
                        label_visibility="collapsed"
                    )
                    if sell_ord_type == "지정가":
                        sell_target_price = st.number_input(
                            "지정 매도가",
                            min_value=100,
                            max_value=10000000,
                            value=int(s_item['current_price']),
                            step=100,
                            key=f"sell_prc_{s_item['code']}_{s_idx}"
                        )
                    else:
                        sell_target_price = int(s_item['current_price'])
                        st.caption("⚡ 시장가 즉시 매도")

                with sc3:
                    default_qty = s_item.get("sell_qty", s_item["holding_qty"])
                    sell_qty = st.number_input(
                        "매도 수량(주)",
                        min_value=1,
                        max_value=s_item["holding_qty"],
                        value=default_qty,
                        key=f"sell_qty_{s_item['code']}_{s_idx}"
                    )
                    st.write(f"예상 매도액: **{sell_qty * sell_target_price:,.0f}원**")

                with sc4:
                    st.write("")
                    st.write("")
                    key_suffix, btn_text = _get_sell_button_style(sell_type, is_urgent)
                    if sell_ord_type == "지정가" and not is_urgent:
                        btn_text = f"{btn_text} (지정가)"
                    btn_key = f"btn_sell_{key_suffix}_{s_item['code']}_{s_idx}"
                    if st.button(btn_text, key=btn_key, type="primary", width="stretch"):
                        is_sell_limit = (sell_ord_type == "지정가")
                        sell_ord_dv = "00" if is_sell_limit else "01"
                        sell_prc_val = int(sell_target_price) if is_sell_limit else 0

                        with st.spinner(f"{s_item['name']} {sell_qty}주 {sell_ord_type} 매도 주문 전송 중..."):
                            res = api.order_cash(
                                stock_code=s_item["code"],
                                qty=sell_qty,
                                price=sell_prc_val,
                                buy_sell="SELL",
                                ord_dv=sell_ord_dv
                            )
                            if res.get("rt_cd") == "0":
                                flash(f"매도 완료 (No. {res.get('order_no')})")
                                
                                # 포지션 상태 갱신 (실제 주문 체결/전송 시점에만 반영)
                                try:
                                    if sell_qty < s_item["holding_qty"] or s_item.get("is_partial_take"):
                                        screener.position_tracker.update_position_state(
                                            code=s_item["code"],
                                            current_price=float(sell_target_price),
                                            avg_buy_price=float(s_item["avg_buy_price"]),
                                            is_partial_take=True
                                        )
                                    else:
                                        screener.position_tracker.clear_position_state(s_item["code"])
                                except Exception as e_pos:
                                    screener.logger.warning(f"[{s_item['code']}] 포지션 상태 갱신 예외: {e_pos}")

                                # 매도 완료된 종목 제안서에서 즉시 제거 및 저장
                                try:
                                    current_props = screener.load_proposals(force_sheet_sync=False)
                                    current_props["sell_proposals"] = [
                                        s for s in current_props.get("sell_proposals", [])
                                        if s.get("code") != s_item["code"]
                                    ]
                                    current_props["sell_checked_at"] = now_str()
                                    screener.save_proposals(current_props)
                                    st.session_state.pop("cached_proposals_data", None)
                                    st.session_state.pop("last_proposals_fetch_ts", None)
                                    if "sell_proposals" in proposals:
                                        proposals["sell_proposals"] = [
                                            s for s in proposals["sell_proposals"]
                                            if s.get("code") != s_item["code"]
                                        ]
                                except Exception as e_prop:
                                    screener.logger.warning(f"[{s_item['code']}] 제안서 매도 목록 갱신 예외: {e_prop}")

                                notifier.send_sell_success(
                                    name=s_item["name"],
                                    code=s_item["code"],
                                    qty=sell_qty,
                                    price=sell_target_price,
                                    order_no=res.get("order_no", ""),
                                    order_type=sell_ord_type
                                )
                                st.rerun()
                            else:
                                st.error(f"❌ 매도 실패: {res.get('msg1')}")
        st.divider()

    if not holdings:
        st.info("현재 계좌에 보유 중인 주식이 없습니다.")
    else:
        st.write("### 📦 전체 보유 주식 목록")
        holdings_df = pd.DataFrame([
            {
                "수익": "▲" if float(h.get("profit_rate", h.get("pnl_rate", 0))) > 0 else "▼" if float(h.get("profit_rate", h.get("pnl_rate", 0))) < 0 else "•",
                "종목명": h.get("name", ""),
                "코드": h.get("code", ""),
                "보유수량": int(h.get("quantity", h.get("qty", 0))),
                "매입평균가": float(h.get("avg_buy_price", h.get("avg_price", 0))),
                "현재가": float(h.get("current_price", 0)),
                "당일등락률": _extract_change_rate(h),
                "수익률(%)": float(h.get("profit_rate", h.get("pnl_rate", 0))),
                "평가손익(원)": float(h.get("profit_loss", h.get("pnl", 0))),
                "평가금액(원)": float(h.get("eval_amount", 0)),
            }
            for h in holdings
        ])
        holdings_df["보유수량"] = holdings_df["보유수량"].apply(lambda x: f"{x:,}")
        holdings_df["매입평균가"] = holdings_df["매입평균가"].apply(lambda x: f"{x:,.0f}")
        holdings_df["현재가"] = holdings_df["현재가"].apply(lambda x: f"{x:,.0f}")
        holdings_df["당일등락률"] = holdings_df["당일등락률"].apply(lambda x: f"{x:+.2f}%")
        holdings_df["수익률(%)"] = holdings_df["수익률(%)"].apply(lambda x: f"{x:+.2f}%")
        holdings_df["평가손익(원)"] = holdings_df["평가손익(원)"].apply(lambda x: f"{x:+,.0f}")
        holdings_df["평가금액(원)"] = holdings_df["평가금액(원)"].apply(lambda x: f"{x:,.0f}")

        # 손익/손실 여부에 따른 동적 글자색 스타일링 (수익: 선명한 빨강, 손실: 선명한 파랑, 배경색 없음)
        def _style_profit_loss(row):
            styles = [''] * len(row)
            p_val = str(row.get("수익률(%)", "")).strip()
            if p_val.startswith("+"):
                style_str = "color: #ff4d4f; font-weight: 700;"
            elif p_val.startswith("-"):
                style_str = "color: #38bdf8; font-weight: 700;"
            else:
                style_str = "color: #94a3b8;"

            for col_name in ["수익", "수익률(%)", "평가손익(원)"]:
                if col_name in row.index:
                    styles[row.index.get_loc(col_name)] = style_str

            # 당일 주가 등락률 스타일링
            c_val = str(row.get("당일등락률", "")).strip()
            if c_val.startswith("+"):
                c_style_str = "color: #ff4d4f; font-weight: 600;"
            elif c_val.startswith("-"):
                c_style_str = "color: #38bdf8; font-weight: 600;"
            else:
                c_style_str = "color: #94a3b8;"

            if "당일등락률" in row.index:
                styles[row.index.get_loc("당일등락률")] = c_style_str

            return styles

        styled_holdings = holdings_df.style.apply(_style_profit_loss, axis=1)
        st.dataframe(styled_holdings, width="stretch", hide_index=True)

def render_execution_tab(api):
    """주문/체결 내역 탭 (Execution - 캐시 및 온디맨드 새로고침)"""
    col1, col2 = st.columns([8, 2])
    with col2:
        btn_refresh = st.button("🔄 체결 내역 새로고침", key="btn_refresh_orders_tab", width="stretch")

    cached_orders = st.session_state.get("cached_order_history")
    last_orders_ts = st.session_state.get("last_orders_fetch_ts", 0.0)
    now_ts = time.time()

    if btn_refresh or cached_orders is None or (now_ts - last_orders_ts > 60.0):
        with st.spinner("당일 주문/체결 내역 조회 중..."):
            orders = api.get_order_history()
            st.session_state["cached_order_history"] = orders
            st.session_state["last_orders_fetch_ts"] = now_ts
    else:
        orders = cached_orders

    if not orders:
        st.info("금일 전송된 주문 내역이 없습니다.")
    else:
        o_df = pd.DataFrame(orders)
        st.dataframe(o_df, width="stretch")

def render_performance_tab(api):
    """실현/미실현 손익 분석 탭 (Performance - 세션 캐시 및 자동 초기 로드 지원)"""
    col_date1, col_date2, col_date3 = st.columns([1.5, 1.5, 1])
    with col_date1:
        start_date = st.date_input(
            "조회 시작일",
            value=today() - datetime.timedelta(days=30),
            max_value=today(),
            key="perf_start_date"
        )
    with col_date2:
        end_date = st.date_input(
            "조회 종료일",
            value=today(),
            max_value=today(),
            key="perf_end_date"
        )
    with col_date3:
        st.write("")
        st.write("")
        btn_search = st.button("🔍 손익 분석 조회", key="btn_perf_search", type="primary", width="stretch")

    if start_date > end_date:
        st.error("⚠️ 시작일이 종료일보다 늦을 수 없습니다.")
        return

    start_str = start_date.strftime("%Y%m%d")
    end_str = end_date.strftime("%Y%m%d")
    cache_key = f"perf_res_{start_str}_{end_str}"

    # 캐시된 결과 확인 (st.tabs 초기 로딩 지연을 막기 위해 버튼 클릭 시에만 API 조회)
    perf_data = st.session_state.get(cache_key)
    if btn_search:
        with st.spinner("선택 기간 매매 이력 및 손익 정밀 분석 중 (KIS API 연동)..."):
            result = api.get_trade_history_with_profit(start_str, end_str)
            st.session_state[cache_key] = {
                "result": result
            }
            st.session_state["last_perf_cache_key"] = cache_key
            perf_data = st.session_state[cache_key]

    if not perf_data:
        last_key = st.session_state.get("last_perf_cache_key")
        if last_key and isinstance(last_key, str) and last_key.strip():
            perf_data = st.session_state.get(last_key)

    if not perf_data:
        st.info("💡 상단의 조회 기간을 설정하신 후 **[🔍 손익 분석 조회]** 버튼을 누르시면 기간별 매매 내역과 실현/미실현 손익을 정밀 계산하여 표시합니다.")
        return

    # 실시간/캐시된 계좌 잔고로부터 현재 미실현 손익(평가손익) 계산
    balance_data = st.session_state.get("cached_balance_data") or api.get_account_balance()
    holdings_data = balance_data.get("holdings", [])
    unrealized_profit = 0.0
    unrealized_by_stock = {}
    for h in holdings_data:
        code = h.get("code", "")
        if not code:
            continue
        profit = float(h.get("profit_loss", h.get("pnl", 0.0)) or 0.0)
        unrealized_profit += profit
        unrealized_by_stock[code] = {
            "name": h.get("name", ""),
            "code": code,
            "quantity": int(h.get("quantity", h.get("qty", 0)) or 0),
            "avg_buy_price": float(h.get("avg_buy_price", h.get("avg_price", 0.0)) or 0.0),
            "current_price": float(h.get("current_price", 0.0) or 0.0),
            "profit_loss": profit,
            "profit_rate": float(h.get("profit_rate", h.get("pnl_rate", 0.0)) or 0.0)
        }

    result = perf_data["result"]

    orders = result["orders"]
    realized_profit = result["realized_profit"]
    buy_total = result["buy_total"]
    sell_total = result["sell_total"]
    buy_count = result["buy_count"]
    sell_count = result["sell_count"]
    profit_by_stock = result["profit_by_stock"]
    total_profit = realized_profit + unrealized_profit

    col1, col2, col3, col4, col5, col6 = st.columns(6)
    with col1:
        st.metric("실현 손익", f"{realized_profit:+,.0f} 원", delta=f"{realized_profit:+,.0f} 원")
    with col2:
        st.metric("미실현 손익(평가)", f"{unrealized_profit:+,.0f} 원", delta=f"{unrealized_profit:+,.0f} 원")
    with col3:
        st.metric("총 손익", f"{total_profit:+,.0f} 원", delta=f"{total_profit:+,.0f} 원")
    with col4:
        st.metric("총 매수 금액", f"{buy_total:,.0f} 원")
    with col5:
        st.metric("총 매도 금액", f"{sell_total:,.0f} 원")
    with col6:
        st.metric("매수/매도 건수", f"{buy_count}건 / {sell_count}건")

    st.divider()

    sold_stocks = {k: v for k, v in profit_by_stock.items() if v["sell_qty"] > 0}
    if sold_stocks:
        st.subheader("📈 종목별 실현 손익")
        pbs_df = pd.DataFrame([
            {
                "종목명": v["name"],
                "코드": k,
                "매수금액(원)": v["buy_amount"],
                "매도금액(원)": v["sell_amount"],
                "매수수량": v["buy_qty"],
                "매도수량": v["sell_qty"],
                "실현손익(원)": v["profit"],
                "매칭구분": v.get("match_status", "정상 매칭")
            }
            for k, v in sold_stocks.items()
        ])
        pbs_df["매수금액(원)"] = pbs_df["매수금액(원)"].apply(lambda x: f"{x:,.0f}")
        pbs_df["매도금액(원)"] = pbs_df["매도금액(원)"].apply(lambda x: f"{x:,.0f}")
        pbs_df["실현손익(원)"] = pbs_df["실현손익(원)"].apply(lambda x: f"{x:+,.0f}")

        def _style_realized_profit(row):
            styles = [''] * len(row)
            p_val = str(row.get("실현손익(원)", "")).strip()
            if p_val.startswith("+"):
                style_str = "color: #ff4d4f; font-weight: 700;"
            elif p_val.startswith("-"):
                style_str = "color: #38bdf8; font-weight: 700;"
            else:
                style_str = "color: #94a3b8;"

            if "실현손익(원)" in row.index:
                styles[row.index.get_loc("실현손익(원)")] = style_str

            if "매칭구분" in row.index:
                m_val = str(row.get("매칭구분", ""))
                if "과거매수" in m_val:
                    styles[row.index.get_loc("매칭구분")] = "color: #10b981; font-weight: 600;"
                elif "평단가" in m_val or "평균가" in m_val:
                    styles[row.index.get_loc("매칭구분")] = "color: #f59e0b; font-weight: 600;"
                elif "미매칭" in m_val or "미확인" in m_val:
                    styles[row.index.get_loc("매칭구분")] = "color: #ef4444; font-weight: 700;"
                else:
                    styles[row.index.get_loc("매칭구분")] = "color: #94a3b8;"

            return styles

        styled_pbs = pbs_df.style.apply(_style_realized_profit, axis=1)
        st.dataframe(styled_pbs, width="stretch", hide_index=True)

        fig_profit = go.Figure(go.Bar(
            x=[v["name"] for v in sold_stocks.values()],
            y=[v["profit"] for v in sold_stocks.values()],
            marker_color=["#ef4444" if v["profit"] >= 0 else "#3b82f6" for v in sold_stocks.values()],
            text=[f"{v['profit']:+,.0f}" for v in sold_stocks.values()],
            textposition="outside"
        ))
        fig_profit.update_layout(
            title="종목별 실현 손익",
            template="plotly_dark",
            height=350,
            yaxis_title="실현 손익 (원)",
            margin=dict(l=20, r=20, t=40, b=20)
        )
        st.plotly_chart(fig_profit, width="stretch", key="dash_profit_summary_chart")
    else:
        st.info("선택 기간 내 매도 완료된 종목이 없습니다.")

    if unrealized_by_stock:
        with st.expander("💼 현재 보유 종목 미실현 손익 (평가 상세)", expanded=not bool(sold_stocks)):
            u_df = pd.DataFrame([
                {
                    "종목명": v["name"],
                    "코드": v["code"],
                    "보유수량": f"{v['quantity']:,}",
                    "매입평균가(원)": f"{v['avg_buy_price']:,.0f}",
                    "현재가(원)": f"{v['current_price']:,.0f}",
                    "평가손익(원)": f"{v['profit_loss']:+,.0f}",
                    "수익률(%)": f"{v['profit_rate']:+.2f}%"
                }
                for v in unrealized_by_stock.values()
            ])
            st.dataframe(u_df, width="stretch", hide_index=True)


def render_principles_tab(api, screener):
    """운용원칙 탭 (Operational Policy & Principles)"""
    st.subheader("⚖️ 국내 퀀트 트레이딩 운용원칙 및 리스크 관리 헌장")
    st.caption("원금 보호와 비대칭 손익비(Asymmetric Risk/Reward) 극대화를 위한 시스템 알고리즘 운용 규정입니다.")

    # 현재 실시간 설정값 로드
    try:
        settings = config.load_settings()
    except Exception:
        settings = {}

    regime_mode = settings.get("regime_preset_mode", "VOLATILE")
    regime_label_map = {
        "BULL": "🐂 상승장 (BULL)",
        "VOLATILE": "🌊 변동성장 (VOLATILE)",
        "BEAR": "🐻 약세장 (BEAR)",
        "AUTO": "🤖 국면 자동감지 (AUTO)"
    }
    regime_display = regime_label_map.get(regime_mode, f"⚡ {regime_mode}")

    tp_rate = float(settings.get("target_profit_rate", 0.05)) * 100
    sl_rate = abs(float(settings.get("stop_loss_rate", -0.035))) * 100
    trailing_pct = float(settings.get("trailing_stop_pct", 0.035)) * 100
    partial_ratio = float(settings.get("partial_sell_ratio", 0.5)) * 100
    max_stocks = int(settings.get("max_holding_stocks", 5))
    max_budget = int(settings.get("max_buy_budget_per_stock", 500000))
    time_days = int(settings.get("time_stop_days", 6))
    time_min_profit = float(settings.get("time_stop_min_profit", 0.02)) * 100
    score_threshold = int(settings.get("buy_score_threshold", 65))
    active_strats = settings.get("active_strategies", ["momentum", "rebound", "monthly_trend", "cup_and_handle"])
    premarket_time = settings.get("premarket_time", "15:10")
    try:
        from scheduler import get_screening_and_order_times
        (s_h, s_m), (o_h, o_m) = get_screening_and_order_times()
        order_time_str = f"{o_h:02d}:{o_m:02d}"
    except Exception:
        order_time_str = "15:15"

    # 1. 상단 현재 적용 파라미터 메트릭 바
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    with c1:
        st.metric("현재 시장 국면", regime_display.split()[1] if len(regime_display.split()) > 1 else regime_display)
    with c2:
        st.metric("1차 분할 익절", f"+{tp_rate:.1f}%", delta=f"{partial_ratio:.0f}% 분할매도")
    with c3:
        st.metric("2차 트레일링", f"-{trailing_pct:.1f}%", delta="고점대비 방어")
    with c4:
        st.metric("원칙 손절선", f"-{sl_rate:.1f}%", delta="-전량손절", delta_color="inverse")
    with c5:
        st.metric("최대 보유 종목", f"{max_stocks}종목", delta=f"종목당 {max_budget//10000:,}만원")
    with c6:
        st.metric("타임컷 기준", f"{time_days}영업일", delta=f"+{time_min_profit:.1f}% 미만시")

    st.markdown("<div style='margin-top: 15px;'></div>", unsafe_allow_html=True)

    # 2. 💡 시스템 3대 핵심 운용 철학
    st.markdown("""
    <div style="background: linear-gradient(135deg, rgba(15, 23, 42, 0.95), rgba(30, 41, 59, 0.8)); border: 1px solid #334155; border-radius: 12px; padding: 18px 20px; margin-bottom: 22px;">
        <div style="font-size: 0.95rem; font-weight: 800; color: #38bdf8; margin-bottom: 12px; display: flex; align-items: center; gap: 8px;">
            <span>💡</span> 시스템 3대 핵심 운용 철학 (Core Philosophy)
        </div>
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px;">
            <div style="background: rgba(15, 23, 42, 0.7); border: 1px solid #1e293b; border-left: 4px solid #10b981; border-radius: 8px; padding: 12px 14px;">
                <div style="font-weight: 700; color: #10b981; font-size: 0.88rem; margin-bottom: 4px;">1. 비대칭 손익비 (Asymmetric Payoff)</div>
                <div style="font-size: 0.8rem; color: #cbd5e1; line-height: 1.5;">
                    1차 목표가 도달 시 50% 분할 매도로 투자 원금을 조기 회수하고, 잔여 50%는 트레일링 스탑을 통해 고수익 추세를 끝까지 추종하여 손익비를 극대화합니다.
                </div>
            </div>
            <div style="background: rgba(15, 23, 42, 0.7); border: 1px solid #1e293b; border-left: 4px solid #ef4444; border-radius: 8px; padding: 12px 14px;">
                <div style="font-weight: 700; color: #ef4444; font-size: 0.88rem; margin-bottom: 4px;">2. 원금 보존 절대주의 (Capital Preservation)</div>
                <div style="font-size: 0.8rem; color: #cbd5e1; line-height: 1.5;">
                    원칙 손절선 도달 시 감정적 미련 없이 기계적으로 전량 손절합니다. 한 번의 큰 손실로 계좌가 무너지는 것을 원천 차단하는 것이 장기 복리의 제1법칙입니다.
                </div>
            </div>
            <div style="background: rgba(15, 23, 42, 0.7); border: 1px solid #1e293b; border-left: 4px solid #38bdf8; border-radius: 8px; padding: 12px 14px;">
                <div style="font-weight: 700; color: #38bdf8; font-size: 0.88rem; margin-bottom: 4px;">3. 감정 배제 100% 퀀트 검증 (Quant Discipline)</div>
                <div style="font-size: 0.8rem; color: #cbd5e1; line-height: 1.5;">
                    15:10 종가 기준 거래량 1.054배 보정, 추세·수급·모멘텀·선물 헤지 4대 팩터 검증 및 필수 수급 게이트를 통과한 종목에만 엄격히 진입합니다.
                </div>
            </div>
        </div>
    </div>
    """, unsafe_allow_html=True)

    # 3. ⏱️ 일일 5단계 운용 타임라인 상세
    with st.expander("⏱️ 일일 5단계 운용 사이클 타임라인 (Daily Operational Cycle)", expanded=True):
        st.markdown(f"""
        <div style="display: flex; flex-direction: column; gap: 10px; font-size: 0.83rem;">
            <div style="display: flex; align-items: flex-start; gap: 12px; background: #0f172a; padding: 10px 14px; border-radius: 8px; border: 1px solid #1e293b;">
                <div style="background: #ef4444; color: #ffffff; font-weight: 800; padding: 3px 8px; border-radius: 6px; font-size: 0.75rem; white-space: nowrap;">09:00</div>
                <div>
                    <b style="color: #f8fafc;">시초가 갭하락 및 긴급 손절 감시</b><br>
                    <span style="color: #94a3b8;">장 시작 즉시 시초가 형성 결과를 반영하여 보유 종목의 비상 손절선 도달 여부를 점검하고, 급락 위험 발생 시 즉각 대응합니다.</span>
                </div>
            </div>
            <div style="display: flex; align-items: flex-start; gap: 12px; background: #0f172a; padding: 10px 14px; border-radius: 8px; border: 1px solid #1e293b;">
                <div style="background: #3b82f6; color: #ffffff; font-weight: 800; padding: 3px 8px; border-radius: 6px; font-size: 0.75rem; white-space: nowrap;">09:05 ~ 15:05</div>
                <div>
                    <b style="color: #f8fafc;">장중 5분 주기 실시간 고속 리스크 감시</b><br>
                    <span style="color: #94a3b8;">차트 로딩 부하 없이 계좌 잔고를 기반으로 1차 목표 익절(50%), 최고점 대비 트레일링 스탑(-3.5%), 기계적 손절(-3.5%)을 초고속(&lt;1초) 감시합니다.</span>
                </div>
            </div>
            <div style="display: flex; align-items: flex-start; gap: 12px; background: #0f172a; padding: 10px 14px; border-radius: 8px; border: 1px solid #1e293b;">
                <div style="background: #0284c7; color: #ffffff; font-weight: 800; padding: 3px 8px; border-radius: 6px; font-size: 0.75rem; white-space: nowrap;">{premarket_time}</div>
                <div>
                    <b style="color: #38bdf8;">{premarket_time} 종가 스크리닝 (거래량 1.054배 보정 엔진 가동)</b><br>
                    <span style="color: #cbd5e1;">장마감 전 거래량 데이터를 1.054배로 환산 보정하여 20일 평균 대비 거래량 급증 여부를 확정하고, 4대 퀀트 점수(100점 만점)를 종합 산출합니다.</span>
                </div>
            </div>
            <div style="display: flex; align-items: flex-start; gap: 12px; background: #0f172a; padding: 10px 14px; border-radius: 8px; border: 1px solid #1e293b;">
                <div style="background: #10b981; color: #ffffff; font-weight: 800; padding: 3px 8px; border-radius: 6px; font-size: 0.75rem; white-space: nowrap;">{order_time_str}</div>
                <div>
                    <b style="color: #f8fafc;">상위 추천 종목 주문 발주 (스크리닝 5분 후 진입)</b><br>
                    <span style="color: #94a3b8;">스크리닝 기준(65점 이상 & 필수 수급 게이트 충족)을 통과한 상위 종목에 대해 포트폴리오 빈 슬롯 한도 내에서 분할 매수 주문을 전송합니다.</span>
                </div>
            </div>
            <div style="display: flex; align-items: flex-start; gap: 12px; background: #0f172a; padding: 10px 14px; border-radius: 8px; border: 1px solid #1e293b;">
                <div style="background: #6366f1; color: #ffffff; font-weight: 800; padding: 3px 8px; border-radius: 6px; font-size: 0.75rem; white-space: nowrap;">15:30</div>
                <div>
                    <b style="color: #f8fafc;">장마감 일일 결산 & 텔레그램 일일 리포트 발송</b><br>
                    <span style="color: #94a3b8;">당일 체결 결과, 계좌 총자산 변동, 실현 및 미실현 손익 매트릭스를 정산하고 사용자 텔레그램으로 종합 요약 리포트를 발송합니다.</span>
                </div>
            </div>
        </div>
        """, unsafe_allow_html=True)

    # 4. 🎯 4대 핵심 매매 전략 매트릭스
    st.markdown("<div style='margin-top: 15px;'></div>", unsafe_allow_html=True)
    st.markdown("#### 🎯 4대 퀀트 매매 전략 원칙 (Active Strategy Matrix)")

    col_s1, col_s2 = st.columns(2)
    with col_s1:
        st.markdown(f"""
        <div style="background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; height:100%;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <span style="font-weight:700; color:#38bdf8; font-size:0.95rem;">🚀 모멘텀 추세추종 (Momentum)</span>
                <span style="font-size:0.72rem; background:{'#064e3b' if 'momentum' in active_strats else '#334155'}; color:{'#6ee7b7' if 'momentum' in active_strats else '#94a3b8'}; padding:2px 8px; border-radius:4px; font-weight:600;">
                    {'활성화' if 'momentum' in active_strats else '비활성'}
                </span>
            </div>
            <div style="font-size:0.8rem; color:#cbd5e1; line-height:1.5;">
                • <b>핵심 원칙:</b> 5일선이 20일선을 돌파(골든크로스)하거나 20일선 위 정배열 상태에서 전일 대비 거래량이 1.3배 이상 폭증한 종목 공략<br>
                • <b>진입 게이트:</b> RSI 30~65 구간(78 이상 과열 차단), 윗꼬리 40% 미만<br>
                • <b>청산 원칙:</b> 1차 +{tp_rate:.1f}%(50% 분할 익절) ➔ 2차 고점대비 -{trailing_pct:.1f}% 트레일링 ➔ 손절 -{sl_rate:.1f}%
            </div>
        </div>
        """, unsafe_allow_html=True)

        st.markdown("<div style='margin-top: 10px;'></div>", unsafe_allow_html=True)

        st.markdown(f"""
        <div style="background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; height:100%;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <span style="font-weight:700; color:#38bdf8; font-size:0.95rem;">📅 월봉 10이평 추세 (Monthly GTAA)</span>
                <span style="font-size:0.72rem; background:{'#064e3b' if 'monthly_trend' in active_strats else '#334155'}; color:{'#6ee7b7' if 'monthly_trend' in active_strats else '#94a3b8'}; padding:2px 8px; border-radius:4px; font-weight:600;">
                    {'활성화' if 'monthly_trend' in active_strats else '비활성'}
                </span>
            </div>
            <div style="font-size:0.8rem; color:#cbd5e1; line-height:1.5;">
                • <b>핵심 원칙:</b> 10개월 월봉 이동평균선을 상회하는 강력한 우량 주도주 장기 추세 편승<br>
                • <b>특징:</b> 일봉 잔파동에 흔들리지 않으며, 단기 타임컷 미적용<br>
                • <b>청산 원칙:</b> <b>월봉 10이평 하향 이탈 시 전량 매도</b> (목표 익절 +20% / 트레일링 -8% / 비상손절 -7%)
            </div>
        </div>
        """, unsafe_allow_html=True)

    with col_s2:
        st.markdown(f"""
        <div style="background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; height:100%;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <span style="font-weight:700; color:#38bdf8; font-size:0.95rem;">📉 52주 신저가 반등 (Rebound)</span>
                <span style="font-size:0.72rem; background:{'#064e3b' if 'rebound' in active_strats else '#334155'}; color:{'#6ee7b7' if 'rebound' in active_strats else '#94a3b8'}; padding:2px 8px; border-radius:4px; font-weight:600;">
                    {'활성화' if 'rebound' in active_strats else '비활성'}
                </span>
            </div>
            <div style="font-size:0.8rem; color:#cbd5e1; line-height:1.5;">
                • <b>핵심 원칙:</b> 52주 최고가 대비 -35% 이상 하락한 과매도 구간에서 저가 매수세 유입 확인<br>
                • <b>진입 게이트:</b> RSI 25~48 구간 탈출, 거래량 1.3배 이상 반등 양봉 형성<br>
                • <b>청산 원칙:</b> 기술적 반등 시 1차 +{tp_rate:.1f}% 분할 익절, 전저점 이탈 시 -{sl_rate:.1f}% 즉각 손절
            </div>
        </div>
        """, unsafe_allow_html=True)

        st.markdown("<div style='margin-top: 10px;'></div>", unsafe_allow_html=True)

        st.markdown(f"""
        <div style="background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; height:100%;">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:8px;">
                <span style="font-weight:700; color:#38bdf8; font-size:0.95rem;">🏆 컵앤핸들 돌파 (Cup & Handle)</span>
                <span style="font-size:0.72rem; background:{'#064e3b' if 'cup_and_handle' in active_strats else '#334155'}; color:{'#6ee7b7' if 'cup_and_handle' in active_strats else '#94a3b8'}; padding:2px 8px; border-radius:4px; font-weight:600;">
                    {'활성화' if 'cup_and_handle' in active_strats else '비활성'}
                </span>
            </div>
            <div style="font-size:0.8rem; color:#cbd5e1; line-height:1.5;">
                • <b>핵심 원칙:</b> 20~80봉에 걸쳐 형성된 U자형 컵과 3~20봉의 얕은 핸들 조정을 거친 전고점 돌파<br>
                • <b>진입 게이트:</b> 돌파 시 거래량 1.3배 이상 폭증, 핸들 깊이가 컵 깊이의 50% 이하<br>
                • <b>청산 원칙:</b> 피봇 라인 재이탈 시 손절, 컵 깊이만큼의 목표치까지 트레일링 스탑 추종
            </div>
        </div>
        """, unsafe_allow_html=True)

    # 5. 🛡️ 100점 만점 퀀트 평가 모델 & 3중 안전 게이트 & 자금 관리 규정
    st.markdown("<div style='margin-top: 20px;'></div>", unsafe_allow_html=True)
    c_left, c_right = st.columns([1, 1])

    with c_left:
        st.markdown("#### 📊 100점 만점 퀀트 스코어링 모델")
        st.markdown(f"""
        <div style="background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; font-size:0.82rem; color:#cbd5e1;">
            <div style="margin-bottom:8px; display:flex; justify-content:space-between;">
                <span>📈 <b>추세 팩터 (Trend)</b></span>
                <span style="color:#38bdf8; font-weight:700;">최대 40점</span>
            </div>
            <div style="color:#94a3b8; font-size:0.75rem; margin-bottom:12px;">골든크로스(20점), 이평선 정배열(15점), 20일선 상회(10점), 눌림목 지지(10점)</div>

            <div style="margin-bottom:8px; display:flex; justify-content:space-between;">
                <span>👥 <b>수급 팩터 (Supply)</b></span>
                <span style="color:#38bdf8; font-weight:700;">최대 25점</span>
            </div>
            <div style="color:#94a3b8; font-size:0.75rem; margin-bottom:12px;">외국인+기관 쌍끌이 순매수(+8점), 단독 순매수(+4점), 거래대금 회전율 가산점</div>

            <div style="margin-bottom:8px; display:flex; justify-content:space-between;">
                <span>🚀 <b>모멘텀 팩터 (Momentum)</b></span>
                <span style="color:#38bdf8; font-weight:700;">최대 30점</span>
            </div>
            <div style="color:#94a3b8; font-size:0.75rem; margin-bottom:12px;">거래량 급증 비율(1.3~4.0배), 볼린저밴드 하단 반등, RSI 상승 탄력도</div>

            <div style="margin-bottom:8px; display:flex; justify-content:space-between;">
                <span>📊 <b>지수선물 헤지 팩터 (Futures)</b></span>
                <span style="color:#38bdf8; font-weight:700;">최대 20점</span>
            </div>
            <div style="color:#94a3b8; font-size:0.75rem;">코스피200 선물 시장 베이시스 평가 (콘탱고 우호 / 백워데이션 위험 감점)</div>

            <div style="margin-top:12px; padding-top:10px; border-top:1px solid #1e293b; display:flex; justify-content:space-between; align-items:center;">
                <span style="font-weight:700; color:#f8fafc;">🎯 최종 매수 통과 기준선:</span>
                <span style="background:#1e3a8a; color:#93c5fd; padding:3px 10px; border-radius:6px; font-weight:800; font-size:0.85rem;">총점 {score_threshold}점 이상</span>
            </div>
        </div>
        """, unsafe_allow_html=True)

    with c_right:
        st.markdown("#### 🛡️ 자금 관리 및 3중 리스크 게이트")
        st.markdown(f"""
        <div style="background:#0f172a; border:1px solid #1e293b; border-radius:10px; padding:14px; font-size:0.82rem; color:#cbd5e1;">
            <div style="font-weight:700; color:#f8fafc; margin-bottom:6px;">🛑 3중 진입 차단 필터 (Gatekeeper)</div>
            <ul style="margin:0 0 14px 0; padding-left:18px; color:#94a3b8; font-size:0.78rem; line-height:1.6;">
                <li><b>체결강도 게이트:</b> 당일 체결강도 110% 미달 시 매수 차단</li>
                <li><b>고점 추격 차단:</b> 5일/20일 이평선 이격도 과대 종목 제외</li>
                <li><b>역망치 윗꼬리 차단:</b> 당일 윗꼬리 비율 40% 초과 종목 탈락</li>
            </ul>

            <div style="font-weight:700; color:#f8fafc; margin-bottom:6px;">💼 포트폴리오 슬롯 & 배분 원칙</div>
            <ul style="margin:0 0 14px 0; padding-left:18px; color:#94a3b8; font-size:0.78rem; line-height:1.6;">
                <li><b>최대 분산:</b> 계좌당 최대 <b>{max_stocks}개 종목</b> 분산 유지</li>
                <li><b>한도 배분:</b> 종목당 최대 예산 <b>{max_budget:,.0f}원</b> 균등 배분</li>
                <li><b>일일 한도:</b> 1일 최대 신규 매수 <b>2종목</b> 제한으로 일자별 분산</li>
            </ul>

            <div style="font-weight:700; color:#f8fafc; margin-bottom:6px;">⏳ 타임컷 (Time-Cut) 원칙</div>
            <div style="color:#94a3b8; font-size:0.78rem; line-height:1.5;">
                진입 후 <b>{time_days}영업일</b> 경과 시에도 수익률이 <b>+{time_min_profit:.1f}%</b>에 미치지 못하면, 기회비용을 회수하고 현금 유동성을 확보하기 위해 전량 청산합니다.
            </div>
        </div>
        """, unsafe_allow_html=True)


def render_dashboard(api, screener, summary, holdings, proposals, holding_codes, realtime_detection_fragment):
    """통합 자산 & 포트폴리오 메인 뷰 (5개 서브 탭)"""
    st.title("📊 내자산 관리")
    st.caption(f"서버 시각: {now_str()} (KST) | 계좌: {api.cano}-{api.acnt_prdt_cd}")

    tab1, tab2, tab3, tab4, tab5 = st.tabs([
        "🏠 자산 요약 (Overview)",
        "🛡️ 포지션 & 리스크 관리",
        "⚡ 주문/체결 내역 (Execution)",
        "📜 실현 손익 분석 (Performance)",
        "⚖️ 운용원칙 (Policy & Rules)"
    ])

    with tab1:
        render_overview_tab(api, screener, summary, holdings, proposals, holding_codes)
    with tab2:
        render_risk_tab(api, screener, holdings, proposals, realtime_detection_fragment)
    with tab3:
        render_execution_tab(api)
    with tab4:
        render_performance_tab(api)
    with tab5:
        render_principles_tab(api, screener)
