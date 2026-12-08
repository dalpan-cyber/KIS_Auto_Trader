"""
KIS Auto Trading - Screening & Order View
15:10 종가 매수 스크리닝 및 원클릭/LOC 주문 발주 뷰
"""
import time
import streamlit as st
from ui.flash import flash
from telegram_notifier import notifier
from ui.styles import render_interactive_stock_chart
from screener import get_closing_screening_job_state, start_background_closing_screening
import app_config as config

def _render_buy_card(api, screener, item, idx, holding_codes, key_prefix="buy", is_last_recommended=False):
    """매수 추천 종목 카드 및 주문 발주, 인터랙티브 주가 차트 렌더러"""
    code = item.get("code")
    rec_price = float(item.get("recommended_price") or item.get("current_price", 0))

    # 페이지 로딩 시점 실시간 현재가 조회 (30초 세션 캐시 적용)
    live_price = rec_price
    live_change_rate = float(item.get("change_rate", 0.0))
    price_cache = st.session_state.setdefault("_live_price_cache", {})
    now_ts = time.time()

    if code in price_cache and (now_ts - price_cache[code]["ts"] < 30.0):
        live_price = price_cache[code]["price"]
        live_change_rate = price_cache[code]["change_rate"]
    elif api:
        try:
            rt = api.get_stock_price(code)
            if rt.get("rt_cd") == "0" and rt.get("price", 0) > 0:
                live_price = float(rt["price"])
                live_change_rate = float(rt.get("prdy_ctrt", 0.0))
                price_cache[code] = {"ts": now_ts, "price": live_price, "change_rate": live_change_rate}
        except Exception:
            pass

    with st.container():
        c1, c2, c3, c4 = st.columns([2.8, 2.3, 2.3, 2.0])
        with c1:
            is_held = item.get("code") in holding_codes
            buy_tag = "🔄 추가매수" if is_held else "🆕 신규매수"
            if is_last_recommended:
                buy_tag = f"📌 최근추천 ({buy_tag})"
            st.markdown(f"### {buy_tag} {item['name']} <small style='color:#64748b'>({item['code']})</small>", unsafe_allow_html=True)
            
            # 추천가 대비 현재가 변동률 계산
            diff_pct = ((live_price - rec_price) / rec_price) * 100 if rec_price > 0 else 0.0
            diff_color = "#ef4444" if diff_pct > 0 else ("#3b82f6" if diff_pct < 0 else "#94a3b8")
            diff_sign = "+" if diff_pct > 0 else ""

            if is_last_recommended:
                st.markdown(
                    f"**현재가:** `{live_price:,.0f}원` ({live_change_rate:+.2f}%) &nbsp;|&nbsp; "
                    f"**추천가:** `{rec_price:,.0f}원` "
                    f"<span style='color:{diff_color}; font-size:0.85rem; font-weight:600;'>(추천대비 {diff_sign}{diff_pct:.2f}%)</span>",
                    unsafe_allow_html=True
                )
            else:
                if abs(live_price - rec_price) >= 1.0:
                    st.markdown(
                        f"**현재가:** `{live_price:,.0f}원` ({live_change_rate:+.2f}%) &nbsp;|&nbsp; "
                        f"**추천가:** `{rec_price:,.0f}원` "
                        f"<span style='color:{diff_color}; font-size:0.85rem; font-weight:600;'>(추천대비 {diff_sign}{diff_pct:.2f}%)</span>",
                        unsafe_allow_html=True
                    )
                else:
                    st.write(f"**현재가:** `{live_price:,.0f}원` ({live_change_rate:+.2f}%)")
            
            strat_disp = item.get("strategy_display_name", item.get("strategy", ""))
            badges = [f"<span class='score-badge'>총점 {item['score']}점</span>"]
            if strat_disp:
                badges.append(f"<span class='score-badge' style='background:#1e293b; border:1px solid #3b82f6; color:#60a5fa;'>🎯 {strat_disp}</span>")
            if "trend_score" in item:
                badges.append(f"<span class='score-badge'>추세 {item['trend_score']}/30</span>")
            if "supply_score" in item:
                badges.append(f"<span class='score-badge'>수급 {item['supply_score']}/25</span>")
            if "momentum_score" in item:
                badges.append(f"<span class='score-badge'>모멘텀 {item['momentum_score']}/25</span>")
            if item.get("futures_score") is not None:
                basis_tag = "콘탱고" if item.get("is_contango") else "백워데이션"
                basis_val = item.get("market_basis", 0)
                badges.append(f"<span class='score-badge' style='background:#064e3b; border:1px solid #059669; color:#34d399;'>📊 선물 {item['futures_score']}/20 ({basis_tag} {basis_val:+,.0f}원)</span>")
            elif item.get("has_futures") is False:
                badges.append("<span class='score-badge' style='background:#1e293b; border:1px solid #475569; color:#94a3b8;'>선물미상장(환산)</span>")
            if item.get("futures_warning"):
                badges.append("<span class='score-badge' style='background:#450a0a; border:1px solid #ef4444; color:#f87171;'>🚨 선물역행주의</span>")
            if item.get("w52_drop_rate") is not None:
                badges.append(f"<span class='score-badge' style='color:#f87171;'>52주고가대비 {item['w52_drop_rate']:+.1f}%</span>")
            st.markdown(" ".join(badges), unsafe_allow_html=True)
            
            adj_vol = item.get('adjusted_volume', 0)
            vol_ratio = item.get('vol_ratio', 0)
            if adj_vol or vol_ratio:
                st.caption(f"⚡ 보정 거래량: {adj_vol:,.0f}주 (전일20일평균 대비 {vol_ratio}%)")
            reasons = item.get("reasons", [])
            if reasons:
                st.caption(" • ".join(reasons))
        
        with c2:
            ord_type = st.radio(
                "주문 유형",
                ["시장가", "지정가", "LOC (종가조건부)"],
                horizontal=False,
                key=f"{key_prefix}_type_{item['code']}_{idx}",
                label_visibility="collapsed"
            )
            
            safe_live_price = max(100, int(live_price) if live_price else 100)
            if ord_type == "지정가":
                target_price = st.number_input(
                    "지정가(원)",
                    min_value=100,
                    max_value=10000000,
                    value=safe_live_price,
                    step=100,
                    key=f"{key_prefix}_price_{item['code']}_{idx}"
                )
                st.caption("🎯 지정한 가격에 즉시 호가 제출")
            elif ord_type == "LOC (종가조건부)":
                target_price = st.number_input(
                    "LOC 상한가(원)",
                    min_value=100,
                    max_value=10000000,
                    value=safe_live_price,
                    step=100,
                    key=f"{key_prefix}_price_{item['code']}_{idx}"
                )
                st.caption("🛡️ 종가가 상한가 이하일 때만 종가로 자동 체결")
            else:
                target_price = safe_live_price
                st.caption("⚡ 종가 시장가 즉시 체결")

        with c3:
            raw_rec_qty = item.get("recommended_qty", 1)
            rec_qty = max(1, int(raw_rec_qty or 1))
            order_qty = st.number_input(
                "수량(주)",
                min_value=1,
                max_value=10000,
                value=rec_qty,
                key=f"{key_prefix}_qty_{item['code']}_{idx}"
            )
            est_amt = order_qty * target_price
            st.write(f"예상 주문액: **{est_amt:,.0f}원**")
            if int(raw_rec_qty or 0) <= 0:
                st.caption("⚠️ 가용 예수금 부족으로 추천 수량이 0주였으나, 주문 입력을 위해 기본값 1주로 설정되었습니다.")
        
        with c4:
            st.write("")
            st.write("")
            btn_label = f"⚡ 매수 ({ord_type})"
            if st.button(btn_label, key=f"btn_{key_prefix}_{item['code']}_{idx}", type="primary", width="stretch"):
                if ord_type == "지정가":
                    ord_dv = "00"
                    order_prc = int(target_price)
                elif ord_type == "LOC (종가조건부)":
                    ord_dv = "02"
                    order_prc = int(target_price)
                else:
                    ord_dv = "01"
                    order_prc = 0
                
                with st.spinner(f"{item['name']} {order_qty}주 {ord_type} 주문 전송 중..."):
                    res = api.order_cash(
                        stock_code=item["code"],
                        qty=order_qty,
                        price=order_prc,
                        buy_sell="BUY",
                        ord_dv=ord_dv
                    )
                    if res.get("rt_cd") == "0":
                        try:
                            screener.position_tracker.record_buy(
                                code=item["code"],
                                name=item["name"],
                                price=float(target_price),
                                qty=order_qty,
                                strategy=item.get("strategy_name", item.get("strategy", "momentum")),
                                strategy_display_name=item.get("strategy_display_name")
                            )
                        except Exception as e:
                            screener.logger.warning(f"포지션 상태 기록 예외: {e}")

                        flash(f"주문 완료 (No. {res.get('order_no')})")
                        notifier.send_buy_success(
                            name=item["name"],
                            code=item["code"],
                            qty=order_qty,
                            price=target_price,
                            order_no=res.get("order_no", ""),
                            order_type=ord_type
                        )
                        st.rerun()
                    else:
                        st.error(f"❌ 주문 실패: {res.get('msg1')}")

        if st.toggle(
            f"📈 {item['name']} ({item['code']}) 실시간 주가 차트 & 보조지표 보기",
            value=False,
            key=f"show_chart_{key_prefix}_{idx}_{item['code']}"
        ):
            render_interactive_stock_chart(
                api_client=api,
                screener_engine=screener,
                code=item["code"],
                name=item["name"],
                chart_key=f"{key_prefix}_{idx}_{item['code']}"
            )
        st.divider()


def _apply_screening_result_to_session(updated: dict) -> None:
    """완료된 스크리닝 결과를 세션 제안서/현재가 캐시에 즉시 반영"""
    now_ts = time.time()
    st.session_state["cached_proposals_data"] = updated
    st.session_state["last_proposals_fetch_ts"] = now_ts
    price_cache = st.session_state.setdefault("_live_price_cache", {})
    for p_item in (updated.get("buy_proposals", []) + updated.get("top_candidates", [])):
        p_code = p_item.get("code")
        p_price = float(p_item.get("current_price", 0) or 0)
        if p_code and p_price > 0:
            price_cache[p_code] = {
                "ts": now_ts,
                "price": p_price,
                "change_rate": float(p_item.get("change_rate", 0.0) or 0.0),
            }


@st.fragment(run_every=3)
def _render_screening_progress_fragment():
    """백그라운드 종가 스크리닝 진행률 폴링 (3초 주기 — WebSocket 타임아웃 방지 및 완료 즉시 화면 갱신)"""
    job = get_closing_screening_job_state()
    if job.get("running"):
        done = int(job.get("done", 0) or 0)
        total = int(job.get("total", 0) or 0)
        stage = job.get("stage", "종가 스크리닝 진행 중...")
        elapsed = max(0, int(time.time() - float(job.get("started_at", 0.0) or time.time())))
        mins, secs = divmod(elapsed, 60)
        elapsed_str = f"{mins}분 {secs:02d}초" if mins > 0 else f"{secs}초"
        ratio = min(1.0, done / total) if total > 0 else 0.05
        pct_text = f"{done}/{total} ({ratio * 100:.0f}%)" if total > 0 else "준비 중"
        st.info(f"⚡ **종가 스크리닝 백그라운드 실행 중** • {pct_text} • 경과 `{elapsed_str}`\n\n{stage}")
        st.progress(ratio)
        return

    job_id = job.get("job_id", "")
    if job_id and job_id != st.session_state.get("_applied_screening_job_id"):
        st.session_state["_applied_screening_job_id"] = job_id
        if job.get("error"):
            flash(f"종가 스크리닝 오류: {job['error']}", icon="❌")
        else:
            res = job.get("result")
            if isinstance(res, dict):
                _apply_screening_result_to_session(res)
            else:
                st.session_state.pop("cached_proposals_data", None)
                st.session_state.pop("last_proposals_fetch_ts", None)
                st.session_state["force_refresh_proposals"] = True
            flash("✅ 종가 스크리닝 완료!")
        st.rerun(scope="app")


def render_screener(api, screener, proposals, holding_codes):
    """2. 종가 매수 스크리닝 & 발주 페이지"""
    job = get_closing_screening_job_state()
    # 다른 페이지에 다녀온 사이 백그라운드 스크리닝이 완료된 경우 즉시 결과 반영
    if (
        not job.get("running")
        and job.get("job_id")
        and job.get("job_id") != st.session_state.get("_applied_screening_job_id")
    ):
        st.session_state["_applied_screening_job_id"] = job["job_id"]
        if job.get("error"):
            st.error(f"❌ 종가 스크리닝 오류: {job['error']}")
        elif isinstance(job.get("result"), dict):
            _apply_screening_result_to_session(job["result"])
            proposals = job["result"]

    premarket_time = config.get_setting("premarket_time", "15:10")
    col_t1, col_t2 = st.columns([3.2, 1.3])
    with col_t1:
        st.title(f"🎯 {premarket_time} 종가 매수 • 스크리닝 & 발주")
        st.caption(f"스크리닝 기준 시각: **{proposals.get('generated_at', '-')}** | 개별주식선물 파생수급 & 100점 만점 척도 적용 (60점 이상)")
    with col_t2:
        st.write("")
        is_running = bool(job.get("running"))
        btn_label = "⏳ 종가 스크리닝 진행 중..." if is_running else "🔄 즉시 종가 스크리닝 실행"
        if st.button(btn_label, key="btn_run_screener_page", type="primary", width="stretch", disabled=is_running):
            start_background_closing_screening(screener)
            st.rerun()

    if job.get("running"):
        _render_screening_progress_fragment()

    buy_list = proposals.get("buy_proposals", [])
    last_recommended = proposals.get("last_recommended_proposals", [])
    last_rec_at = proposals.get("last_recommended_at", "-")
    generated_at = proposals.get("generated_at", "-")

    if buy_list:
        st.subheader(f"🚀 당일 {premarket_time} 종가 매수 추천 종목 ({len(buy_list)}건)")
        st.caption(f"⏰ 스크리닝 분석 완료: `{generated_at}`")
        for idx, item in enumerate(buy_list):
            _render_buy_card(api, screener, item, idx, holding_codes, key_prefix="today_buy", is_last_recommended=False)
    else:
        gen_text = f"`{generated_at}`" if generated_at != "-" else "미실행"
        st.info(f"💡 최근 스크리닝 분석({gen_text}): 신규 매수 추천 기준(총점 60점 이상 & 수급 필수 게이트 충족)에 도달한 종목이 없습니다.")
        if last_recommended:
            st.markdown("---")
            st.subheader(f"📌 이전 추천 종목 이력 (과거 추천 일시: {last_rec_at})")
            st.caption(f"이 목록은 과거(**{last_rec_at}**) 스크리닝에서 매수 추천되었던 종목 이력입니다. 당일 추천 종목이 없을 때 참고용으로 표시되며, 현재 주가 및 지표 흐름을 고려하여 판단할 수 있습니다.")
            for idx, item in enumerate(last_recommended):
                _render_buy_card(api, screener, item, idx, holding_codes, key_prefix="last_rec", is_last_recommended=True)
        else:
            st.caption("ℹ️ 보관된 이전 매수 추천 이력이 없습니다.")

    # 관망 후보 Top 3
    top_candidates = proposals.get("top_candidates", [])
    if top_candidates:
        st.markdown("---")
        st.subheader("👀 [관망 후보 Top 3] 상대 점수 상위 종목 (※ 매수 추천 아님)")
        st.caption("매수 조건(수급 게이트 또는 체결강도/윗꼬리 등)을 완전히 충족하지는 못했으나, 분석 대상 종목 중 기술적/수급 점수가 가장 높았던 상위 항목입니다. 아래 탭을 클릭하여 각 종목별 점수 및 실시간 주가 차트를 바로 확인하세요.")
        
        cand_tabs = st.tabs([f"📊 {idx}위. {item['name']} ({item['score']}점)" for idx, item in enumerate(top_candidates, 1)])
        for idx, (tab, item) in enumerate(zip(cand_tabs, top_candidates), 1):
            with tab:
                col_info, col_score = st.columns([3.5, 1.0])
                with col_info:
                    st.markdown(f"### {idx}위. {item['name']} <small style='color:#64748b'>({item['code']})</small>", unsafe_allow_html=True)
                    st.write(f"**현재가:** `{item['current_price']:,.0f}원` ({item.get('change_rate', 0.0):+.2f}%)")
                    
                    badges = [f"<span class='score-badge' style='background:#334155; color:#f1f5f9; font-weight:bold;'>종합 {item['score']}점</span>"]
                    if "trend_score" in item:
                        badges.append(f"<span class='score-badge'>추세 {item['trend_score']}/30</span>")
                    if "supply_score" in item:
                        badges.append(f"<span class='score-badge'>수급 {item['supply_score']}/25</span>")
                    if "momentum_score" in item:
                        badges.append(f"<span class='score-badge'>모멘텀 {item['momentum_score']}/25</span>")
                    if item.get("futures_score") is not None:
                        basis_tag = "콘탱고" if item.get("is_contango") else "백워데이션"
                        basis_val = item.get("market_basis", 0)
                        badges.append(f"<span class='score-badge' style='background:#064e3b; border:1px solid #059669; color:#34d399;'>선물 {item['futures_score']}/20 ({basis_tag} {basis_val:+,.0f}원)</span>")
                    elif item.get("has_futures") is False:
                        badges.append("<span class='score-badge' style='background:#1e293b; border:1px solid #475569; color:#94a3b8;'>선물미상장</span>")
                    st.markdown(" ".join(badges), unsafe_allow_html=True)
                    
                    disq = item.get("disqualify_reason")
                    if disq:
                        st.caption(f"⚠️ **미추천 사유:** <span style='color:#f87171; font-weight:600;'>{disq}</span>", unsafe_allow_html=True)
                with col_score:
                    st.metric("종합 점수", f"{item['score']}점")

                # 주가 차트 온디맨드 로딩 (토글 활성화 시에만 API 조회 및 렌더링)
                if st.toggle(
                    "📈 실시간 차트 & 지표 보기",
                    value=False,
                    key=f"show_cand_chart_{idx}_{item['code']}"
                ):
                    render_interactive_stock_chart(
                        api_client=api,
                        screener_engine=screener,
                        code=item["code"],
                        name=item["name"],
                        chart_key=f"top_cand_{idx}_{item['code']}"
                    )
