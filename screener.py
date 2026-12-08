"""
Stock Screener & Signal Engine
종가(15:10) 매수 후보 종목 발굴 및 실시간 리스크 관리(손절 최우선 / 분할 익절) 분석 엔진
core.indicators, core.strategy, core.position_tracker 모듈을 기반으로 동작합니다.
"""
import os
import time
import logging
import datetime
import threading
from typing import Dict, Any, List, Optional, Set
import pandas as pd

import app_config as config
from kis_api import KISApiClient
from telegram_notifier import notifier
from time_utils import today, now_str
from core.storage import safe_load_json, atomic_save_json
from core.indicators import calculate_technical_indicators
from core.position_tracker import PositionTracker, POSITIONS_STATE_FILE, COOLDOWN_FILE
from core.strategy import get_strategy, get_default_strategy_name, get_active_strategies

PROPOSALS_FILE = os.path.join(os.path.dirname(__file__), "proposals.json")
PROPOSALS_FALLBACK_FILE = os.path.join(os.path.dirname(__file__), "proposals_fallback.json")

EXECUTED_BUY_ORDERS_FILE = os.path.join(os.path.dirname(__file__), "executed_buy_orders.json")

# 스케줄러 잡과 UI fragment가 같은 프로세스에서 동시에 매도 감시를 돌리지 않도록 보호
_SELL_CHECK_LOCK = threading.Lock()
# 종가 매수 주문 집행 중복 실행 방지
_BUY_EXECUTE_LOCK = threading.Lock()

# 시장 국면 캐시 {market: (조회시각, 결과)} - 스크리닝 종목마다 지수 일봉을 재조회하지 않도록 공유
_MARKET_REGIME_CACHE: Dict[str, Any] = {}
_MARKET_REGIME_TTL = 600.0
# 계좌 주문내역 캐시 {(시작일, 종료일): (조회시각, 결과)} - 보유 종목마다 계좌 전체 내역 재조회 방지
_ORDER_HISTORY_CACHE: Dict[Any, Any] = {}
_ORDER_HISTORY_TTL = 60.0

# 백그라운드 즉시 종가 스크리닝 작업 상태 (Streamlit WebSocket 타임아웃 방지 및 실시간 진행률 표시)
_SCREENING_JOB_LOCK = threading.Lock()
_SCREENING_JOB_STATE: Dict[str, Any] = {
    "running": False,
    "job_id": "",
    "started_at": 0.0,
    "finished_at": 0.0,
    "done": 0,
    "total": 0,
    "stage": "",
    "result": None,
    "error": None,
}


def get_closing_screening_job_state() -> Dict[str, Any]:
    """현재 백그라운드 종가 스크리닝 작업 상태의 스냅샷 반환"""
    with _SCREENING_JOB_LOCK:
        return dict(_SCREENING_JOB_STATE)


def start_background_closing_screening(screener_inst: "StockScreener") -> Dict[str, Any]:
    """
    즉시 종가 스크리닝을 백그라운드 데몬 스레드로 실행
    - 이미 실행 중이면 중복 실행하지 않고 현재 상태 반환
    """
    with _SCREENING_JOB_LOCK:
        if _SCREENING_JOB_STATE["running"]:
            return dict(_SCREENING_JOB_STATE)
        job_id = f"scr_{int(time.time() * 1000)}"
        _SCREENING_JOB_STATE.update({
            "running": True,
            "job_id": job_id,
            "started_at": time.time(),
            "finished_at": 0.0,
            "done": 0,
            "total": 0,
            "stage": "계좌 잔고 및 유니버스 준비 중...",
            "result": None,
            "error": None,
        })

    def _progress_cb(done: int, total: int, stage: str = "") -> None:
        with _SCREENING_JOB_LOCK:
            _SCREENING_JOB_STATE["done"] = int(done)
            _SCREENING_JOB_STATE["total"] = int(total)
            if stage:
                _SCREENING_JOB_STATE["stage"] = stage

    def _runner() -> None:
        try:
            res = screener_inst.run_closing_price_screening(progress_callback=_progress_cb)
            with _SCREENING_JOB_LOCK:
                _SCREENING_JOB_STATE["result"] = res
                _SCREENING_JOB_STATE["stage"] = "완료"
                _SCREENING_JOB_STATE["finished_at"] = time.time()
                _SCREENING_JOB_STATE["running"] = False
        except Exception as exc:
            logging.getLogger("Screener").error(f"백그라운드 종가 스크리닝 실행 오류: {exc}")
            with _SCREENING_JOB_LOCK:
                _SCREENING_JOB_STATE["error"] = str(exc)
                _SCREENING_JOB_STATE["stage"] = "오류 발생"
                _SCREENING_JOB_STATE["finished_at"] = time.time()
                _SCREENING_JOB_STATE["running"] = False

    t = threading.Thread(target=_runner, name=f"ClosingScreening-{job_id}", daemon=True)
    t.start()
    return get_closing_screening_job_state()

class StockScreener:
    def __init__(self, api_client: Optional[KISApiClient] = None, strategy_name: Optional[str] = None):
        self.logger = logging.getLogger("Screener")
        self.api = api_client or KISApiClient()
        self.strategy = get_strategy(strategy_name or config.CURRENT_SETTINGS.get("strategy_name", get_default_strategy_name()))
        self.strategies = get_active_strategies()
        self.position_tracker = PositionTracker(
            positions_file=POSITIONS_STATE_FILE,
            cooldown_file=COOLDOWN_FILE
        )

    # =========================================================================
    # 하위 호환성을 위한 포지션 상태 / 쿨다운 래퍼 메서드
    # =========================================================================
    def _load_positions_state(self) -> Dict[str, Dict[str, Any]]:
        return self.position_tracker.load_positions_state()

    def _save_positions_state(self, state: Dict[str, Dict[str, Any]]) -> bool:
        return self.position_tracker.save_positions_state(state)

    def _update_position_state(
        self,
        code: str,
        current_price: float,
        avg_buy_price: float,
        is_partial_take: bool = False,
        strategy: Optional[str] = None
    ) -> Dict[str, Any]:
        return self.position_tracker.update_position_state(code, current_price, avg_buy_price, is_partial_take, strategy=strategy)

    def _get_holding_strategy(self, code: str, proposals: Optional[Dict[str, Any]] = None):
        """보유 종목의 매수 진입 전략을 조회하여 해당 전략 인스턴스 반환"""
        strat_name = self.position_tracker.get_position_strategy(code)
        if not strat_name:
            try:
                props = proposals if proposals is not None else self.load_proposals(force_sheet_sync=False)
                for b in props.get("buy_proposals", []):
                    if b.get("code") == code:
                        strat_name = b.get("strategy_name", b.get("strategy"))
                        if strat_name:
                            self.position_tracker.update_position_state(
                                code=code,
                                current_price=float(b.get("current_price", 0)),
                                avg_buy_price=float(b.get("current_price", 0)),
                                strategy=strat_name
                            )
                            break
            except Exception:
                pass

        if strat_name and ("&" in strat_name or strat_name == "multi" or "슈퍼" in strat_name):
            strat_name = "rebound" if any(k in strat_name for k in ("rebound", "52주", "반등", "신저가")) else "momentum"

        if strat_name:
            s_inst = get_strategy(strat_name)
            if s_inst:
                return s_inst

        return self.strategy

    def _clear_position_state(self, code: str) -> None:
        self.position_tracker.clear_position_state(code)

    def _load_cooldown(self) -> Dict[str, str]:
        return self.position_tracker.load_cooldown()

    def _save_cooldown(self, cooldown_map: Dict[str, str]) -> bool:
        return self.position_tracker.save_cooldown(cooldown_map)

    def _get_stop_loss_date_from_api(self, code: str, current_date: Optional[str] = None) -> Optional[str]:
        return self.position_tracker.get_stop_loss_date_from_api(self.api, code, current_date=current_date)

    def _is_in_cooldown(self, code: str, current_date: Optional[str] = None, use_file_cooldown: bool = False) -> bool:
        return self.position_tracker.is_in_cooldown(
            code=code,
            cooldown_days=int(config.CURRENT_SETTINGS.get("cooldown_days", 4)),
            cooldown_enabled=bool(config.CURRENT_SETTINGS.get("cooldown_enabled", True)),
            api_client=self.api,
            current_date=current_date,
            use_file_cooldown=use_file_cooldown
        )

    def _register_stop_loss_cooldown(self, code: str, stop_date: Optional[str] = None, use_file_cooldown: bool = False) -> None:
        self.position_tracker.register_stop_loss_cooldown(
            code=code,
            stop_date=stop_date,
            cooldown_days=int(config.CURRENT_SETTINGS.get("cooldown_days", 4)),
            cooldown_enabled=bool(config.CURRENT_SETTINGS.get("cooldown_enabled", True)),
            use_file_cooldown=use_file_cooldown
        )

    # =========================================================================
    # 시장 국면 및 기술 지표 계산
    # =========================================================================
    def get_market_regime(self, market: str = "KOSPI") -> Dict[str, Any]:
        """시장 국면 판단 (10분 TTL 캐시: 스크리닝/매도 평가 시 종목마다 지수 일봉 재조회 방지)"""
        cached = _MARKET_REGIME_CACHE.get(market)
        if cached and time.time() - cached[0] < _MARKET_REGIME_TTL:
            return cached[1]
        index_code = "069500" if market == "KOSPI" else "229200"
        try:
            candles = self.api.get_daily_chart(index_code, count=40)
            if not candles or len(candles) < 20:
                return {"regime": "NORMAL", "below_ma20": False, "downtrend": False, "ma20": 0.0, "current": 0.0}
            ma_period = int(config.CURRENT_SETTINGS.get("market_regime_ma_period", 20))
            regime = self.strategy.get_market_regime(candles, ma_period=ma_period)
            _MARKET_REGIME_CACHE[market] = (time.time(), regime)
            return regime
        except Exception as e:
            self.logger.warning(f"[{market}] 시장 국면 판단 중 예외: {e}")
            return {"regime": "NORMAL", "below_ma20": False, "downtrend": False, "ma20": 0.0, "current": 0.0}

    def calculate_technical_indicators(
        self,
        candles: List[Dict[str, Any]],
        is_intraday: bool = True,
        eval_time: Optional[Any] = None
    ) -> Optional[pd.DataFrame]:
        """일봉 캔들 데이터를 바탕으로 기술적 보조지표 계산 (eval_time 기준 거래량 스케일링)"""
        atr_period = int(config.CURRENT_SETTINGS.get("atr_period", 14))
        return calculate_technical_indicators(candles, is_intraday=is_intraday, atr_period=atr_period, eval_time=eval_time)

    # =========================================================================
    # 매수 신호 평가
    # =========================================================================
    def evaluate_buy_signals_from_df(
        self,
        df: pd.DataFrame,
        code: str,
        name: str,
        held_codes: Optional[Set[str]] = None,
        budget: Optional[float] = None,
        market_regime: Optional[Dict[str, Any]] = None,
        current_date: Optional[str] = None,
        use_file_cooldown: bool = False,
        futures_data: Optional[Dict[str, Any]] = None,
        return_raw_eval: bool = False,
        investor_data: Optional[Dict[str, Any]] = None,
        volume_power: Optional[float] = None,
        extra_data: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """기술적 보조지표 DataFrame을 바탕으로 활성화된 모든 전략 매수 신호 평가"""
        in_cooldown = self._is_in_cooldown(code, current_date=current_date, use_file_cooldown=use_file_cooldown)
        active_strats = getattr(self, "strategies", None) or get_active_strategies()

        results = []
        for strat in active_strats:
            try:
                res = strat.evaluate_buy(
                    df=df,
                    code=code,
                    name=name,
                    held_codes=held_codes,
                    budget=budget,
                    market_regime=market_regime,
                    settings=config.CURRENT_SETTINGS,
                    is_in_cooldown=in_cooldown,
                    futures_data=futures_data,
                    return_raw_eval=return_raw_eval,
                    investor_data=investor_data,
                    volume_power=volume_power,
                    extra_data=extra_data
                )
                if res:
                    res["strategy"] = strat.name
                    if "strategy_name" not in res:
                        res["strategy_name"] = strat.name
                    if "strategy_display_name" not in res:
                        res["strategy_display_name"] = strat.display_name
                    results.append(res)
            except Exception as e:
                self.logger.warning(f"[{name}({code})] 전략 '{strat.name}' 평가 중 예외: {e}")

        if not results:
            return None

        # 추천 결과와 미추천(관망) 결과 구분
        recommended_results = [r for r in results if r.get("is_recommended", True)]
        if return_raw_eval and not recommended_results:
            results.sort(key=lambda x: x.get("score", 0), reverse=True)
            return results[0]

        target_results = recommended_results if recommended_results else results
        if len(target_results) == 1:
            return target_results[0]

        # 복수 전략에서 동시 추천된 경우 (슈퍼 시그널)
        # 가장 높은 점수를 기본으로 취하고 보너스 가산점 및 사유 병합
        target_results.sort(key=lambda x: x.get("score", 0), reverse=True)
        best = target_results[0]
        combined_names = " & ".join(r.get("strategy_display_name", r.get("strategy_name")) for r in target_results)
        
        # 보너스 점수 +10점 부여
        if best.get("is_recommended", True):
            best["score"] = best.get("score", 0) + 10
            best["strategy"] = "multi"
            best["strategy_name"] = "multi"
            best["strategy_display_name"] = combined_names
            best["is_multi_strategy"] = True
            best["reasons"] = [f"🌟 [슈퍼 시그널] {combined_names} 복수 알고리즘 동시 포착 (+10점)"] + best.get("reasons", [])
        return best

    def evaluate_buy_signals(
        self,
        code: str,
        name: str,
        held_codes: Optional[Set[str]] = None,
        is_intraday: bool = True,
        market: str = "KOSPI",
        return_raw_eval: bool = False,
        eval_time: Optional[Any] = None,
        use_file_cooldown: bool = False
    ) -> Optional[Dict[str, Any]]:
        """라이브 환경에서 API 데이터 수집 후 매수 신호 평가 (eval_time 기준 거래량 스케일링)"""
        # [Early Exit 1] 손절 쿨다운 대상 종목이면 추가 API 호출(선물/수급/월봉 등) 없이 조기 판단
        is_cooldown = self._is_in_cooldown(code, use_file_cooldown=use_file_cooldown)
        if is_cooldown and not return_raw_eval:
            self.logger.info(f"[{name}({code})] 손절 쿨다운 대상 종목 - 조기 제외 (API 절약)")
            return None

        candles = self.api.get_daily_chart(code, count=65)

        realtime = self.api.get_stock_price(code)
        d250_hgpr = float(realtime.get("d250_hgpr", 0.0))

        if realtime.get("rt_cd") == "0" and realtime.get("price", 0) > 0:
            today_str = today().strftime("%Y%m%d")
            is_weekend = (today().weekday() >= 5)
            candle_entry = {
                "date": today_str,
                "close": realtime["price"],
                "open": realtime.get("stck_oprc", realtime["price"]),
                "high": realtime.get("stck_hgpr", realtime["price"]),
                "low": realtime.get("stck_lwpr", realtime["price"]),
                "volume": realtime.get("acml_vol", 0),
                "change_rate": realtime.get("prdy_ctrt", 0.0),
                "d250_hgpr": d250_hgpr
            }
            if not is_weekend:
                if not candles or candles[-1].get("date") != today_str:
                    candles.append(candle_entry)
                else:
                    candles[-1].update(candle_entry)
            else:
                # 주말(토/일)에는 이미 마지막 캔들이 금요일(최근 영업일) 확정 데이터이므로
                # 중복 캔들을 append하지 않고 필요한 필드(250일 최고가 등)만 보정
                if candles:
                    candles[-1]["d250_hgpr"] = d250_hgpr

        df = self.calculate_technical_indicators(candles, is_intraday=is_intraday, eval_time=eval_time)
        if df is not None and not df.empty and d250_hgpr > 0:
            df["d250_hgpr"] = d250_hgpr

        market_regime = None
        if config.CURRENT_SETTINGS.get("market_regime_filter_enabled", True):
            market_regime = self.get_market_regime(market=market)

        # Step 1: 월봉 전략(monthly_trend) 활성화 시 월봉 데이터 수집 (FDR 당일 캐시 우선 -> KIS API 폴백)
        extra_data = {}
        active_strats = getattr(self, "strategies", None) or get_active_strategies()
        if any(s.name == "monthly_trend" for s in active_strats):
            try:
                m_candles = self.api.get_monthly_chart(code, count=15)
                if m_candles:
                    if realtime.get("rt_cd") == "0" and realtime.get("price", 0) > 0:
                        curr_m_str = today().strftime("%Y%m")
                        if m_candles[-1].get("date", "")[:6] == curr_m_str:
                            m_candles[-1]["close"] = realtime["price"]
                            m_candles[-1]["high"] = max(m_candles[-1].get("high", realtime["price"]), realtime["price"])
                            m_candles[-1]["low"] = min(m_candles[-1].get("low", realtime["price"]), realtime["price"])
                        else:
                            m_candles.append({
                                "date": today().strftime("%Y%m%d"),
                                "open": realtime.get("stck_oprc", realtime["price"]),
                                "close": realtime["price"],
                                "high": realtime.get("stck_hgpr", realtime["price"]),
                                "low": realtime.get("stck_lwpr", realtime["price"]),
                                "volume": realtime.get("acml_vol", 0)
                            })
                    extra_data["monthly_df"] = pd.DataFrame(m_candles)
            except Exception as e:
                self.logger.warning(f"[{name}({code})] 월봉 데이터 조회 예외: {e}")

        # [2단계 필터링 - Stage 1] 일봉/월봉 기술적 지표만으로 1차 사전 평가
        # 1차에서 이미 기술적 탈락(disqualify)했거나 기준점수 대비 현저히 낮은 종목은
        # 선물·수급·체결강도 KIS API 3회 호출을 생략하여 스크리닝 속도를 대폭 단축
        pre_res = self.evaluate_buy_signals_from_df(
            df, code, name,
            held_codes=held_codes,
            market_regime=market_regime,
            use_file_cooldown=use_file_cooldown,
            futures_data=None,
            return_raw_eval=True,
            investor_data=None,
            volume_power=None,
            extra_data=extra_data
        )

        base_threshold = float(config.CURRENT_SETTINGS.get("buy_score_threshold", 60))
        need_stage2 = bool(
            pre_res is not None
            and (
                pre_res.get("is_recommended", False)
                or (
                    not pre_res.get("disqualify_reason")
                    and float(pre_res.get("score", 0) or 0) >= max(0.0, base_threshold - 20.0)
                )
            )
        )
        if not need_stage2:
            if return_raw_eval:
                return pre_res
            return None

        # [2단계 필터링 - Stage 2] 1차 통과/근접 후보만 선물·수급·체결강도 KIS API 정밀 조회
        futures_data = None
        if config.CURRENT_SETTINGS.get("use_futures_filter", True):
            try:
                futures_data = self.api.get_stock_futures_price(code)
            except Exception as e:
                self.logger.warning(f"[{name}({code})] 주식선물 수급 조회 예외: {e}")

        investor_data = None
        if config.CURRENT_SETTINGS.get("use_investor_filter", True):
            try:
                investor_data = self.api.get_investor_trend(code)
            except Exception as e:
                self.logger.warning(f"[{name}({code})] 투자자 매매동향 조회 예외: {e}")

        volume_power = None
        if config.CURRENT_SETTINGS.get("use_volume_power_gate", True):
            try:
                volume_power = self.api.get_execution_strength(code)
            except Exception as e:
                self.logger.warning(f"[{name}({code})] 당일 체결강도 조회 예외: {e}")

        return self.evaluate_buy_signals_from_df(
            df, code, name,
            held_codes=held_codes,
            market_regime=market_regime,
            use_file_cooldown=use_file_cooldown,
            futures_data=futures_data,
            return_raw_eval=return_raw_eval,
            investor_data=investor_data,
            volume_power=volume_power,
            extra_data=extra_data
        )

    # =========================================================================
    # 매도 신호 평가
    # =========================================================================
    def evaluate_sell_signals_from_df(
        self,
        holding: Dict[str, Any],
        df: Optional[pd.DataFrame] = None,
        is_recently_bought: bool = False,
        stop_loss_rate: Optional[float] = None,
        target_profit_rate: Optional[float] = None,
        current_date: Optional[str] = None,
        use_file_cooldown: bool = False,
        is_partial_sold: bool = False,
        highest_price: Optional[float] = None,
        holding_days: int = 0,
        market_regime: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """보유 종목의 진입 전략 알고리즘에 따른 매도 신호 평가"""
        code = holding.get("code")
        strat = self._get_holding_strategy(code)
        res = strat.evaluate_sell(
            holding=holding,
            df=df,
            is_recently_bought=is_recently_bought,
            stop_loss_rate=stop_loss_rate,
            target_profit_rate=target_profit_rate,
            settings=config.CURRENT_SETTINGS,
            is_partial_sold=is_partial_sold,
            highest_price=highest_price,
            holding_days=holding_days,
            market_regime=market_regime
        )
        if res:
            res["strategy_name"] = strat.name
            res["strategy_display_name"] = strat.display_name
            if res.get("is_urgent") and "손절" in res.get("sell_type", ""):
                # 손절 발생 시 쿨다운 등록
                self._register_stop_loss_cooldown(
                    code=code,
                    stop_date=current_date,
                    use_file_cooldown=use_file_cooldown
                )
        return res

    def _get_order_history_cached(self, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """계좌 전체 주문내역 조회 (60초 TTL 캐시)"""
        key = (start_date, end_date)
        cached = _ORDER_HISTORY_CACHE.get(key)
        if cached and time.time() - cached[0] < _ORDER_HISTORY_TTL:
            return cached[1]
        orders = self.api.get_order_history(start_date=start_date, end_date=end_date) or []
        _ORDER_HISTORY_CACHE[key] = (time.time(), orders)
        return orders

    def _is_recently_bought(self, code: str, days: int = 2) -> bool:
        """매수일로부터 지정된 일수 이내에 매수된 종목인지 확인"""
        try:
            end_date = today().strftime("%Y%m%d")
            start_date = (today() - datetime.timedelta(days=days)).strftime("%Y%m%d")
            orders = self._get_order_history_cached(start_date, end_date)
            for order in orders:
                if order.get("code") == code and order.get("buy_sell") == "매수":
                    return True
        except Exception as e:
            self.logger.warning(f"[{code}] 최근 매수 여부 확인 중 예외: {e}")
        return False

    def evaluate_sell_signals(self, holding: Dict[str, Any], fast_mode: bool = False) -> Optional[Dict[str, Any]]:
        """라이브 환경에서 보유 종목 매도 분석 (fast_mode=True 시 손절/익절/트레일링스탑 고속 감시)"""
        code = holding.get("code")
        profit_rate = float(holding.get("profit_rate", 0.0))
        current_price = float(holding.get("current_price", 0.0))
        avg_buy_price = float(holding.get("avg_buy_price", 0.0))

        # 시장 국면 감지 (fast_mode 시에는 추가 네트워크 호출 없이 캐시된 국면 또는 기본값 활용)
        market_regime = None
        if config.CURRENT_SETTINGS.get("market_regime_filter_enabled", True):
            if fast_mode:
                cached = _MARKET_REGIME_CACHE.get(holding.get("market", "KOSPI")) or _MARKET_REGIME_CACHE.get("KOSPI")
                market_regime = cached[1] if cached else {"regime": "BULL"}
            else:
                market_regime = self.get_market_regime(market=holding.get("market", "KOSPI"))

        # 유효 설정 (해당 종목의 진입 전략 및 시장 국면 프리셋 적용)
        holding_strat = self._get_holding_strategy(code)
        strat_name = holding_strat.name if holding_strat else self.strategy.name
        regime = (market_regime or {}).get("regime", "BULL")
        eff_settings = config.get_effective_strategy_settings(strat_name)
        if strat_name != "monthly_trend":
            eff_settings = config.get_effective_settings_for_regime(regime, eff_settings)

        target_profit_rate = float(eff_settings.get("target_profit_rate", 0.05)) * 100
        stop_loss_rate = float(eff_settings.get("stop_loss_rate", -0.03)) * 100

        pos_state = self._update_position_state(code, current_price, avg_buy_price)
        is_partial_sold = pos_state.get("is_partial_sold", False)
        highest_price = pos_state.get("highest_price", current_price)

        # 1. 가격/수익률 기반 3대 핵심 리스크 신호(손절, 분할익절, 트레일링스탑) 즉시 판별 (df=None)
        fast_res = self.evaluate_sell_signals_from_df(
            holding=holding,
            df=None,
            is_recently_bought=False,
            stop_loss_rate=stop_loss_rate / 100,
            target_profit_rate=target_profit_rate / 100,
            current_date=today().strftime("%Y%m%d"),
            use_file_cooldown=False,
            is_partial_sold=is_partial_sold,
            highest_price=highest_price,
            market_regime=market_regime
        )
        if fast_res:
            return fast_res

        # 고속 감시 모드(fast_mode=True)일 경우, 무거운 차트/지표 조회를 전면 생략하고 즉시 반환
        if fast_mode:
            return None

        is_recent = self._is_recently_bought(code, days=2)
        if is_recent and not is_partial_sold:
            self.logger.info(f"[{holding.get('name')}({code})] 매수 후 2영업일 이내 종목으로 기술적 매도 제외")
            return None

        candles = self.api.get_daily_chart(code, count=60)
        realtime = self.api.get_stock_price(code)
        if realtime.get("rt_cd") == "0" and realtime.get("price", 0) > 0:
            today_str = today().strftime("%Y%m%d")
            if not candles or candles[-1].get("date") != today_str:
                candles.append({
                    "date": today_str,
                    "close": realtime["price"],
                    "open": realtime.get("stck_oprc", realtime["price"]),
                    "high": realtime.get("stck_hgpr", realtime["price"]),
                    "low": realtime.get("stck_lwpr", realtime["price"]),
                    "volume": realtime.get("acml_vol", 0),
                    "change_rate": realtime.get("prdy_ctrt", 0.0)
                })
            else:
                candles[-1].update({
                    "close": realtime["price"],
                    "open": realtime.get("stck_oprc", candles[-1].get("open", realtime["price"])),
                    "high": realtime.get("stck_hgpr", candles[-1].get("high", realtime["price"])),
                    "low": realtime.get("stck_lwpr", candles[-1].get("low", realtime["price"])),
                    "volume": realtime.get("acml_vol", candles[-1].get("volume", 0)),
                    "change_rate": realtime.get("prdy_ctrt", candles[-1].get("change_rate", 0.0))
                })

        holding_strat = self._get_holding_strategy(code)
        if holding_strat and holding_strat.name == "monthly_trend":
            try:
                m_candles = self.api.get_monthly_chart(code, count=15)
                if m_candles and realtime.get("rt_cd") == "0" and realtime.get("price", 0) > 0:
                    curr_m_str = today().strftime("%Y%m")
                    if m_candles[-1].get("date", "")[:6] == curr_m_str:
                        m_candles[-1]["close"] = realtime["price"]
                    else:
                        m_candles.append({"date": today().strftime("%Y%m%d"), "close": realtime["price"]})
                df = pd.DataFrame(m_candles)
            except Exception as e:
                self.logger.warning(f"[{holding.get('name')}({code})] 매도 분석용 월봉 조회 예외: {e}")
                df = self.calculate_technical_indicators(candles, is_intraday=True)
        else:
            df = self.calculate_technical_indicators(candles, is_intraday=True)
        sell_res = self.evaluate_sell_signals_from_df(
            holding=holding,
            df=df,
            is_recently_bought=is_recent,
            stop_loss_rate=stop_loss_rate / 100,
            target_profit_rate=target_profit_rate / 100,
            current_date=today().strftime("%Y%m%d"),
            use_file_cooldown=False,
            is_partial_sold=is_partial_sold,
            highest_price=highest_price,
            market_regime=market_regime
        )
        return sell_res

    # =========================================================================
    # 스크리닝 및 주문 집행
    # =========================================================================
    def run_closing_price_screening(self, progress_callback: Optional[Any] = None) -> Dict[str, Any]:
        """15:10 종가 매수 스크리닝 및 제안서 갱신"""
        def _report(done: int, total: int, stage: str = "") -> None:
            if progress_callback:
                try:
                    progress_callback(done, total, stage)
                except Exception:
                    pass

        self.logger.info("=== [15:10] 종가 매수 후보 발굴 및 스크리닝 시작 ===")
        _report(0, 0, "계좌 잔고 및 유니버스 구성 중...")
        balance = self.api.get_account_balance()
        holdings = balance.get("holdings", [])
        held_codes = {h.get("code") for h in holdings if h.get("code")}
        watchlist = list(config.CURRENT_SETTINGS.get("watchlist", []))

        # Step 2: 당일 거래대금 상위(Top 30) 유동성 주도주 동적 유니버스 확장
        if config.CURRENT_SETTINGS.get("dynamic_universe_enabled", True):
            top_n = int(config.CURRENT_SETTINGS.get("dynamic_universe_top_n", 30))
            try:
                top_traded = self.api.get_top_traded_stocks(count=top_n)
                existing_codes = {s.get("code") for s in watchlist if s.get("code")}
                added_count = 0
                for item in top_traded:
                    code = item.get("code")
                    name = item.get("name")
                    if code and code not in existing_codes:
                        existing_codes.add(code)
                        watchlist.append({
                            "code": code,
                            "name": name,
                            "market": "KOSPI"
                        })
                        if hasattr(config, "STOCK_NAMES"):
                            config.STOCK_NAMES[code] = name
                        added_count += 1
                if added_count > 0:
                    self.logger.info(f"⚡ 당일 거래대금 상위 주도주 {added_count}개 종목 스크리닝 유니버스 동적 편입 (총 {len(watchlist)}종목)")
            except Exception as e:
                self.logger.warning(f"동적 유니버스 확장 중 예외: {e}")

        # Step 3: 유니버스 전체 일봉/월봉 FDR 병렬 사전 적재 (KIS API Rate Limit 비소모)
        active_strats = getattr(self, "strategies", None) or get_active_strategies()
        need_monthly = any(s.name == "monthly_trend" for s in active_strats)
        total_stocks = len(watchlist)
        _report(0, total_stocks, f"FDR 일봉/월봉 병렬 사전 적재 중... (총 {total_stocks}종목)")
        if hasattr(self.api, "prefetch_fdr_charts"):
            try:
                codes_to_prefetch = [s.get("code") for s in watchlist if s.get("code")]
                codes_to_prefetch.extend(["069500", "229200"])
                prefetched = self.api.prefetch_fdr_charts(
                    codes_to_prefetch,
                    daily_count=65,
                    monthly_count=15 if need_monthly else 0,
                    max_workers=12
                )
                if prefetched > 0:
                    self.logger.info(f"⚡ FDR 일봉/월봉 병렬 프리페치 완료: {prefetched}종목")
            except Exception as e_pf:
                self.logger.debug(f"FDR 병렬 프리페치 생략: {e_pf}")

        buy_proposals = []
        unqualified_candidates = []
        for idx_s, stock in enumerate(watchlist, 1):
            code = stock.get("code")
            name = stock.get("name")
            market = stock.get("market", "KOSPI")
            _report(idx_s, total_stocks, f"종목 분석 중: {name} ({code})")
            try:
                res = self.evaluate_buy_signals(
                    code, name,
                    held_codes=held_codes,
                    is_intraday=True,
                    market=market,
                    return_raw_eval=True
                )
                if res:
                    if res.get("is_recommended", True):
                        buy_proposals.append(res)
                    else:
                        unqualified_candidates.append(res)
            except Exception as e:
                self.logger.warning(f"[{name}({code})] 종가 스크리닝 중 예외: {e}")

        _report(total_stocks, total_stocks, "보유 종목 매도 신호 점검 및 결과 저장 중...")

        buy_proposals.sort(key=lambda x: x["score"], reverse=True)
        for p in buy_proposals:
            p.setdefault("recommended_price", p.get("current_price", 0))
        top_buy_proposals = buy_proposals

        top_candidates = []
        if not top_buy_proposals:
            unqualified_candidates.sort(key=lambda x: x.get("score", 0), reverse=True)
            top_candidates = unqualified_candidates[:3]

        sell_proposals = []
        with self.position_tracker.batch_updates():
            for holding in holdings:
                try:
                    sell_res = self.evaluate_sell_signals(holding)
                    if sell_res:
                        sell_proposals.append(sell_res)
                except Exception as e:
                    self.logger.warning(f"[{holding.get('name')}] 매도 분석 예외: {e}")

        # 현재 잔고 기준 실시간 재평가된 매도 신호만 최신 반영 (조건 해제 종목 자동 제외 및 실시간 가격/손익 동기화)
        merged_sell_proposals = sell_proposals

        existing = self.load_proposals()
        if top_buy_proposals:
            last_recommended = top_buy_proposals
            last_rec_at = now_str()
        else:
            last_recommended = existing.get("last_recommended_proposals", [])
            last_rec_at = existing.get("last_recommended_at", "-")
            if not last_recommended and existing.get("buy_proposals"):
                last_recommended = existing.get("buy_proposals")
                last_rec_at = existing.get("generated_at", "-")

        proposals_data = {
            "generated_at": now_str(),
            "screening_type": "CLOSING_BUY_1510",
            "buy_proposals": top_buy_proposals,
            "last_recommended_proposals": last_recommended,
            "last_recommended_at": last_rec_at,
            "top_candidates": top_candidates,
            "sell_proposals": merged_sell_proposals,
            "holdings_count": len(holdings),
            "status": "READY"
        }

        self.save_proposals(proposals_data)
        self.logger.info(f"15:10 종가 스크리닝 완료: 매수 추천 {len(top_buy_proposals)}건 (상위 관망 후보 {len(top_candidates)}건), 매도 추천 {len(sell_proposals)}건")
        self._notify_screening_summary(top_buy_proposals, sell_proposals, len(holdings), top_candidates=top_candidates)

        return proposals_data

    def run_premarket_screening(self) -> Dict[str, Any]:
        """개장 전/정기 스크리닝 (기본 호환용)"""
        return self.run_closing_price_screening()

    def check_market_open_stop_loss(self) -> List[Dict[str, Any]]:
        """09:00 시초가 갭하락 및 보유 종목 긴급 손절 감시"""
        self.logger.info("=== [09:00] 시초가 갭하락 및 긴급 손절 감시 시작 ===")
        balance = self.api.get_account_balance()
        holdings = balance.get("holdings", [])
        urgent_sells = []

        # 시장 국면 감지 및 유효 설정 적용 (AUTO 모드에서 프리셋 자동 전환)
        market_regime = None
        if config.CURRENT_SETTINGS.get("market_regime_filter_enabled", True):
            market_regime = self.get_market_regime(market="KOSPI")
        regime = (market_regime or {}).get("regime", "BULL")
        eff_settings = config.get_effective_strategy_settings(self.strategy.name, config.CURRENT_SETTINGS)
        eff_settings = config.get_effective_settings_for_regime(regime, eff_settings)

        stop_loss_rate = float(eff_settings.get("stop_loss_rate", -0.03)) * 100

        for holding in holdings:
            profit_rate = float(holding.get("profit_rate", 0.0))
            if profit_rate <= stop_loss_rate:
                sell_res = self.evaluate_sell_signals(holding)
                if sell_res:
                    urgent_sells.append(sell_res)
                    if config.CURRENT_SETTINGS.get("auto_execute_orders", False):
                        code = holding.get("code")
                        # 매도 가능 수량 기준 (미체결 주문 등으로 묶인 수량 제외)
                        sell_qty = int(holding.get("available_qty", holding.get("quantity", 0)) or 0)
                        if sell_qty <= 0:
                            self.logger.warning(f"[{holding.get('name')}({code})] 매도 가능 수량이 없어 09:00 긴급 손절 발주를 건너뜁니다.")
                            sell_res["auto_order_status"] = "SKIPPED"
                            continue
                        self.logger.warning(f"[{holding.get('name')}({code})] 09:00 긴급 손절 시장가 매도 자동 발주 ({sell_qty}주)")
                        try:
                            res = self.api.order_stock(code=code, qty=sell_qty, buy_sell="매도", order_type="01")
                        except Exception as e:
                            res = {"rt_cd": "-1", "msg1": str(e)}
                        if res.get("rt_cd") == "0":
                            sell_res["auto_order_status"] = "ORDERED"
                            self.logger.info(f"[{holding.get('name')}({code})] 09:00 긴급 손절 매도 접수 완료 (주문번호: {res.get('order_no', '-')})")
                            if sell_qty >= int(holding.get("quantity", 0) or 0):
                                self._clear_position_state(code)
                        else:
                            sell_res["auto_order_status"] = "FAILED"
                            self.logger.error(f"[{holding.get('name')}({code})] 09:00 긴급 손절 매도 발주 실패: {res.get('msg1') or res.get('msg')}")

        if urgent_sells:
            self._notify_sell_recommendations(urgent_sells)

        return urgent_sells

    def check_sell_signals_now(self, fast_mode: bool = False, *args, **kwargs) -> Dict[str, Any]:
        """장중 실시간 매도 신호 분석 및 제안서 갱신 (fast_mode=True: 손절/익절/트레일링스탑 고속 감시)"""
        mode_label = "초고속 리스크 감시(손익·트레일링스탑)" if fast_mode else "정밀 매도 신호 재분석"
        if not _SELL_CHECK_LOCK.acquire(blocking=False):
            self.logger.info(f"다른 매도 감시 작업이 진행 중이어서 {mode_label} 중복 실행을 건너뜁니다.")
            return self.load_proposals(force_sheet_sync=False)
        try:
            return self._check_sell_signals_locked(fast_mode, mode_label)
        finally:
            _SELL_CHECK_LOCK.release()

    def _check_sell_signals_locked(self, fast_mode: bool, mode_label: str) -> Dict[str, Any]:
        self.logger.info(f"=== 보유 주식 실시간 {mode_label} 시작 ===")
        existing = self.load_proposals()
        buy_proposals = existing.get("buy_proposals", [])

        balance = self.api.get_account_balance()
        holdings = balance.get("holdings", [])
        holding_codes = {h.get("code") for h in holdings if h.get("code")}
        sell_proposals = []
        # 포지션 상태(최고가 등)는 메모리에서 갱신 후 종료 시 1회만 저장
        with self.position_tracker.batch_updates():
            for holding in holdings:
                try:
                    sell_res = self.evaluate_sell_signals(holding, fast_mode=fast_mode)
                    if sell_res:
                        sell_proposals.append(sell_res)
                except Exception as e:
                    self.logger.warning(f"[{holding.get('name')}] 매도 분석 예외: {e}")

        # 현재 실시간 잔고 기준 매도 신호만 최신 반영 (조건 해제 종목 자동 제외 및 최신 현재가/평가손익 동기화)
        merged_sell_proposals = sell_proposals

        screening_at = existing.get("generated_at", now_str())
        screening_type = existing.get("screening_type", "CLOSING_BUY_1515")
        last_recommended = existing.get("last_recommended_proposals", [])
        last_rec_at = existing.get("last_recommended_at", "-")
        top_candidates = existing.get("top_candidates", [])

        proposals_data = {
            "generated_at": screening_at,
            "sell_checked_at": now_str(),
            "screening_type": screening_type,
            "buy_proposals": buy_proposals,
            "last_recommended_proposals": last_recommended,
            "last_recommended_at": last_rec_at,
            "top_candidates": top_candidates,
            "sell_proposals": merged_sell_proposals,
            "holdings_count": len(holdings),
            "status": "READY"
        }

        # 매도 신호 구성(종목/유형)이 직전과 같으면 'Proposals' 이력 시트 누적 기록 생략
        def _signal_keys(items):
            return sorted((p.get("code", ""), p.get("sell_type", "")) for p in items)
        signals_changed = _signal_keys(merged_sell_proposals) != _signal_keys(existing.get("sell_proposals", []))
        self.save_proposals(proposals_data, append_history=signals_changed)
        self.logger.info(f"실시간 {mode_label} 완료: 매도 추천 {len(merged_sell_proposals)}건")
        self._notify_sell_recommendations(sell_proposals)
        return proposals_data

    def execute_top_buy_orders(self) -> List[Dict[str, Any]]:
        """15:18 매수 추천 종목 시장가 주문 집행"""
        if not _BUY_EXECUTE_LOCK.acquire(blocking=False):
            self.logger.warning("다른 종가 매수 주문 집행이 진행 중이어서 중복 실행을 건너뜁니다.")
            return []
        try:
            return self._execute_top_buy_orders_locked()
        finally:
            _BUY_EXECUTE_LOCK.release()

    @staticmethod
    def _load_executed_buy_codes(today_key: str) -> Set[str]:
        """오늘 이미 매수 발주한 종목 코드 (재실행 시 중복 매수 방지)"""
        data = safe_load_json(EXECUTED_BUY_ORDERS_FILE, default={})
        if data.get("date") != today_key:
            return set()
        return set(data.get("codes", []))

    @staticmethod
    def _save_executed_buy_codes(today_key: str, codes: Set[str]) -> None:
        atomic_save_json(EXECUTED_BUY_ORDERS_FILE, {"date": today_key, "codes": sorted(codes)})

    def _execute_top_buy_orders_locked(self) -> List[Dict[str, Any]]:
        self.logger.info("=== [15:18] 종가 매수 추천 종목 주문 집행 시작 ===")
        proposals = self.load_proposals()
        buy_list = proposals.get("buy_proposals", [])

        if not buy_list:
            return []

        if not config.CURRENT_SETTINGS.get("auto_execute_orders", False):
            return []

        # 오늘 생성된 스크리닝 제안만 집행 (15:10 스크리닝 실패 시 과거 제안으로 매수하는 사고 방지)
        today_dash = today().strftime("%Y-%m-%d")
        generated_at = str(proposals.get("generated_at", ""))
        if not generated_at.startswith(today_dash):
            self.logger.error(f"매수 제안 생성 시각({generated_at or '-'})이 오늘({today_dash})이 아니어서 주문 집행을 중단합니다.")
            return []

        today_key = today().strftime("%Y%m%d")
        executed_codes = self._load_executed_buy_codes(today_key)

        # 시장 국면 감지 및 유효 설정 적용 (AUTO 모드에서 프리셋 자동 전환)
        market_regime = None
        if config.CURRENT_SETTINGS.get("market_regime_filter_enabled", True):
            market_regime = self.get_market_regime(market="KOSPI")
        regime = (market_regime or {}).get("regime", "BULL")
        eff_settings = config.get_effective_strategy_settings(self.strategy.name, config.CURRENT_SETTINGS)
        eff_settings = config.get_effective_settings_for_regime(regime, eff_settings)

        executed = []
        max_holdings = int(eff_settings.get("max_holding_stocks", 5))
        max_daily_buy = int(eff_settings.get("max_daily_buy_count", 2))
        balance = self.api.get_account_balance()
        current_holding_count = len(balance.get("holdings", []))
        daily_new_buy_count = 0

        for item in buy_list:
            if current_holding_count >= max_holdings and not item.get("is_additional_buy"):
                continue
            if not item.get("is_additional_buy") and daily_new_buy_count >= max_daily_buy:
                self.logger.info(f"[{item.get('name')}] 1일 최대 신규 매수 제한({max_daily_buy}종목) 도달로 매수 보류")
                continue

            code = item.get("code")
            name = item.get("name")
            qty = int(item.get("recommended_qty", 0))

            if qty <= 0:
                continue

            if code in executed_codes:
                self.logger.info(f"[{name}({code})] 오늘 이미 매수 발주된 종목이어서 중복 주문을 건너뜁니다.")
                continue

            try:
                self.logger.info(f"[{name}({code})] 15:18 종가 시장가 매수 발주 (수량: {qty}주)")
                res = self.api.order_stock(
                    code=code,
                    qty=qty,
                    buy_sell="매수",
                    order_type="01"
                )
                executed.append({"stock": item, "response": res})
                if res.get("rt_cd") != "0":
                    self.logger.error(f"[{name}({code})] 매수 주문 실패: {res.get('msg1') or res.get('msg')}")
                    continue

                executed_codes.add(code)
                self._save_executed_buy_codes(today_key, executed_codes)
                self.position_tracker.record_buy(
                    code=code,
                    name=name,
                    price=float(item.get("current_price", 0.0)),
                    qty=qty,
                    strategy=item.get("strategy_name", item.get("strategy", "momentum")),
                    strategy_display_name=item.get("strategy_display_name")
                )
                if not item.get("is_additional_buy"):
                    current_holding_count += 1
                    daily_new_buy_count += 1
            except Exception as e:
                # 접수 여부가 불확실하므로 재실행 시 중복 매수되지 않도록 발주 기록에 포함
                executed_codes.add(code)
                self._save_executed_buy_codes(today_key, executed_codes)
                self.logger.error(f"[{name}({code})] 주문 집행 에러 (접수 여부 확인 필요, 재발주 차단): {e}")

        return executed

    def _notify_sell_recommendations(self, sell_proposals: List[Dict[str, Any]]) -> None:
        """매도 추천 종목 텔레그램 알림 전송"""
        if not sell_proposals:
            return

        for sell_item in sell_proposals:
            try:
                notifier.send_sell_recommendation(
                    name=sell_item.get("name", ""),
                    code=sell_item.get("code", ""),
                    holding_qty=int(sell_item.get("holding_qty", 0)),
                    avg_buy_price=float(sell_item.get("avg_buy_price", 0)),
                    current_price=float(sell_item.get("current_price", 0)),
                    profit_rate=float(sell_item.get("profit_rate", 0)),
                    profit_loss=float(sell_item.get("profit_loss", 0)),
                    reasons=sell_item.get("reasons", []),
                    is_urgent=bool(sell_item.get("is_urgent", False)),
                    sell_type=sell_item.get("sell_type", "매도")
                )
            except Exception as e:
                self.logger.warning(f"[{sell_item.get('name')}] 텔레그램 매도 알림 전송 실패: {e}")

    def _notify_screening_summary(
        self,
        buy_list: List[Dict[str, Any]],
        sell_list: List[Dict[str, Any]],
        holdings_count: int,
        top_candidates: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        """스크리닝 요약 알림 전송"""
        try:
            notifier.send_daily_summary(
                buy_count=len(buy_list),
                sell_count=len(sell_list),
                holdings_count=holdings_count,
                buy_list=buy_list,
                sell_list=sell_list,
                top_candidates=top_candidates
            )
        except Exception as e:
            self.logger.warning(f"스크리닝 요약 알림 전송 실패: {e}")

    def save_proposals(self, data: dict, append_history: bool = True) -> bool:
        ok = atomic_save_json(PROPOSALS_FILE, data)
        # fallback 백업 파일에도 저장
        try:
            atomic_save_json(PROPOSALS_FALLBACK_FILE, data)
        except Exception:
            pass

        try:
            from google_sheet_manager import get_sheet_manager
            sheet_mgr = get_sheet_manager()
            if sheet_mgr.is_connected:
                synced_state = sheet_mgr.sync_proposals_state_to_sheet(data)
                if not synced_state and getattr(sheet_mgr, "enabled", True):
                    self.logger.warning("Google Sheet ProposalsState 동기화 실패 (로컬 JSON만 저장됨)")
                if append_history:
                    sheet_mgr.sync_proposals_to_sheet(data)
            elif getattr(sheet_mgr, "enabled", True):
                self.logger.warning("Google Sheet 미연결 상태로 ProposalsState 동기화를 건너뜁니다.")
        except Exception as e:
            self.logger.warning(f"Google Sheet Proposals 동기화 예외: {e}")
        return ok

    @staticmethod
    def _parse_proposal_ts(ts_val: Any) -> Optional[datetime.datetime]:
        """제안서 타임스탬프 문자열을 datetime으로 파싱"""
        if not ts_val:
            return None
        s = str(ts_val).strip()
        if not s or s == "-":
            return None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.datetime.strptime(s, fmt)
            except ValueError:
                continue
        try:
            return datetime.datetime.fromisoformat(s)
        except ValueError:
            return None

    @classmethod
    def _should_apply_sheet_proposals(cls, local_data: Dict[str, Any], sheet_data: Dict[str, Any]) -> bool:
        """시트 데이터가 로컬 데이터보다 최신이거나 로컬 데이터가 비어 있을 때만 반영"""
        if not sheet_data:
            return False
        has_sheet_payload = (
            sheet_data.get("buy_proposals") is not None
            or sheet_data.get("last_recommended_proposals") is not None
            or bool(sheet_data.get("generated_at") and sheet_data.get("generated_at") != "-")
        )
        if not has_sheet_payload:
            return False

        local_gen = cls._parse_proposal_ts(local_data.get("generated_at"))
        sheet_gen = cls._parse_proposal_ts(sheet_data.get("generated_at"))

        if sheet_gen is not None and local_gen is not None:
            if sheet_gen > local_gen:
                return True
            if sheet_gen < local_gen:
                return False
            local_sell = cls._parse_proposal_ts(local_data.get("sell_checked_at"))
            sheet_sell = cls._parse_proposal_ts(sheet_data.get("sell_checked_at"))
            if sheet_sell is not None and local_sell is not None:
                return sheet_sell >= local_sell
            if sheet_sell is not None and local_sell is None:
                return True
            if sheet_sell is None and local_sell is not None:
                return False
            return True

        if sheet_gen is not None and local_gen is None:
            return True
        if sheet_gen is None and local_gen is not None:
            return False

        local_has_items = bool(
            local_data.get("buy_proposals")
            or local_data.get("last_recommended_proposals")
            or local_data.get("top_candidates")
        )
        return not local_has_items

    @classmethod
    def load_proposals(cls, force_sheet_sync: bool = True, bypass_sheet_cache: bool = False) -> Dict[str, Any]:
        """
        스크리닝 제안서 데이터 로드
        (Google Sheet 연결 가능 시 최신 ProposalsState 워크시트를 타임스탬프 비교 후 반영)
        """
        data = safe_load_json(PROPOSALS_FILE, default={})

        # 1. Google Sheet 동기화: 시트가 로컬보다 최신일 때만 반영 (과거 시트 데이터로 최신 로컬 덮어쓰기 방지)
        if force_sheet_sync:
            try:
                from google_sheet_manager import get_sheet_manager
                sheet_mgr = get_sheet_manager()
                if sheet_mgr.is_connected:
                    sheet_data = (
                        sheet_mgr.read_proposals_state_from_sheet(bypass_cache=True)
                        if bypass_sheet_cache
                        else sheet_mgr.read_proposals_state_from_sheet()
                    )
                    if cls._should_apply_sheet_proposals(data, sheet_data):
                        data.update(sheet_data)
                        atomic_save_json(PROPOSALS_FILE, data)
                        logging.getLogger("Screener").debug("📊 Google Sheet로부터 최신 스크리닝 상태(ProposalsState) 동기화 완료")
                    elif sheet_data:
                        logging.getLogger("Screener").info(
                            f"📊 로컬 제안서({data.get('generated_at', '-')})가 시트({sheet_data.get('generated_at', '-')})보다 최신이어서 로컬 데이터를 유지합니다."
                        )
            except Exception as e:
                logging.getLogger("Screener").debug(f"Google Sheet ProposalsState 동기화 생략: {e}")

        # 2. 여전히 데이터가 비어있다면 git에 포함된 proposals_fallback.json에서 복원 시도
        if not bool(data.get("buy_proposals") or data.get("last_recommended_proposals") or data.get("top_candidates")):
            fallback = safe_load_json(PROPOSALS_FALLBACK_FILE, default={})
            if fallback:
                for k, v in fallback.items():
                    if k not in data or not data[k]:
                        data[k] = v
                atomic_save_json(PROPOSALS_FILE, data)

        # 기본 필드 구조 보장
        data.setdefault("generated_at", "-")
        data.setdefault("screening_type", "CLOSING_BUY_1510")
        data.setdefault("buy_proposals", [])
        data.setdefault("last_recommended_proposals", [])
        data.setdefault("last_recommended_at", "-")
        data.setdefault("top_candidates", [])
        data.setdefault("sell_proposals", [])
        data.setdefault("holdings_count", 0)
        data.setdefault("status", "READY" if (data.get("buy_proposals") or data.get("last_recommended_proposals") or data.get("top_candidates")) else "EMPTY")
        return data

    get_latest_proposals = load_proposals

