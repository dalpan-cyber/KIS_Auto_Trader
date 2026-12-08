"""
종가 스크리닝 제안서(ProposalsState) Google Sheets 동기화, 재연결 및 최신화 단위 테스트
"""
import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import screener as screener_mod
from core.sheets import domestic_sheet_manager as dsm_mod
from core.sheets.base_sheet import BaseSheetManager
from core.sheets.domestic_sheet_manager import DomesticSheetManager
from core.storage import atomic_save_json


class TestProposalsSync(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_proposals_file = screener_mod.PROPOSALS_FILE
        self._orig_fallback_file = screener_mod.PROPOSALS_FALLBACK_FILE
        screener_mod.PROPOSALS_FILE = os.path.join(self._tmpdir.name, "proposals.json")
        screener_mod.PROPOSALS_FALLBACK_FILE = os.path.join(self._tmpdir.name, "proposals_fallback.json")

    def tearDown(self):
        screener_mod.PROPOSALS_FILE = self._orig_proposals_file
        screener_mod.PROPOSALS_FALLBACK_FILE = self._orig_fallback_file
        self._tmpdir.cleanup()

    def test_ensure_connected_retries_after_cooldown(self):
        """초기 연결 실패 후 쿨다운이 지나면 ensure_connected()가 재연결에 성공해야 함"""
        BaseSheetManager._rate_limit_cooldown_until = 0.0
        mgr = DomesticSheetManager(enabled=False)
        mgr.enabled = True

        with patch("core.sheets.base_sheet.GSPREAD_AVAILABLE", True):
            with patch.object(mgr, "_connect") as mock_connect:
                def _fail_first():
                    mgr.is_connected = False
                    return False

                def _succeed_next():
                    mgr.is_connected = True
                    mgr.spreadsheet = MagicMock()
                    return True

                mock_connect.side_effect = [_fail_first, _succeed_next]
                # 직접 호출 시뮬레이션: 첫 시도 실패
                mgr._last_connect_attempt = 100.0
                mock_connect.side_effect = _succeed_next

                # 쿨다운(30초) 내에는 재연결 시도 안 함
                with patch("core.sheets.base_sheet.time.time", return_value=110.0):
                    self.assertFalse(mgr.ensure_connected(retry_cooldown=30.0))
                    mock_connect.assert_not_called()

                # 쿨다운 경과 후 재연결 시도 및 성공
                with patch("core.sheets.base_sheet.time.time", return_value=135.0):
                    self.assertTrue(mgr.ensure_connected(retry_cooldown=30.0))
                    mock_connect.assert_called_once()
                    self.assertTrue(mgr.is_connected)

    def test_get_domestic_sheet_manager_triggers_reconnect(self):
        """싱글톤이 미연결 상태이면 get_domestic_sheet_manager() 호출 시 ensure_connected() 호출"""
        orig_instance = dsm_mod._sheet_manager_instance
        try:
            mock_mgr = MagicMock(spec=DomesticSheetManager)
            mock_mgr.is_connected = False
            dsm_mod._sheet_manager_instance = mock_mgr

            res = dsm_mod.get_domestic_sheet_manager()
            self.assertIs(res, mock_mgr)
            mock_mgr.ensure_connected.assert_called_once()
        finally:
            dsm_mod._sheet_manager_instance = orig_instance

    def test_sync_proposals_state_uses_single_range_update_and_truncates_oversized_list(self):
        """ProposalsState 갱신이 A1:C6 범위 update로 동작하고 50,000자 초과 셀을 안전 절단하는지 검증"""
        BaseSheetManager._rate_limit_cooldown_until = 0.0
        mgr = DomesticSheetManager(enabled=False)
        mgr.enabled = True
        mgr.is_connected = True
        mgr.spreadsheet = MagicMock()
        mock_ws = MagicMock()
        mgr.proposals_state_worksheet = mock_ws

        oversized_items = [{"code": f"{i:06d}", "name": "테스트종목" * 50, "score": 80} for i in range(250)]
        payload = {
            "generated_at": "2026-12-08 15:10:00",
            "screening_type": "CLOSING_BUY_1510",
            "buy_proposals": oversized_items,
            "last_recommended_proposals": [],
            "top_candidates": [],
            "sell_proposals": [],
            "holdings_count": 2,
            "status": "READY",
        }

        with patch("core.sheets.base_sheet.GSPREAD_AVAILABLE", True):
            ok = mgr.sync_proposals_state_to_sheet(payload)

        self.assertTrue(ok)
        mock_ws.update.assert_called_once()
        kwargs = mock_ws.update.call_args.kwargs
        self.assertEqual(kwargs["range_name"], "A1:C6")
        values = kwargs["values"]
        self.assertEqual(len(values), 6)
        self.assertEqual(values[0], ["키", "값JSON", "갱신일시"])
        self.assertEqual(values[2][0], "buy_proposals")
        self.assertLessEqual(len(values[2][1]), DomesticSheetManager._CELL_MAX_CHARS)
        self.assertGreater(len(json.loads(values[2][1])), 0)
        mock_ws.batch_clear.assert_called_once_with(["A7:C30"])

    def test_read_proposals_state_bypass_cache(self):
        """bypass_cache=True 시 30초 TTL 인메모리 캐시를 우회해 최신 시트 데이터를 조회하는지 검증"""
        BaseSheetManager._rate_limit_cooldown_until = 0.0
        mgr = DomesticSheetManager(enabled=False)
        mgr.enabled = True
        mgr.is_connected = True
        mgr.spreadsheet = MagicMock()
        mock_ws = MagicMock()
        mgr.proposals_state_worksheet = mock_ws

        mgr._set_cached_data("proposals_state", {"generated_at": "2026-11-24 13:42:56", "buy_proposals": []}, ttl=30.0)
        mock_ws.get_all_records.return_value = [
            {"키": "metadata", "값JSON": json.dumps({"generated_at": "2026-12-08 15:10:00", "status": "READY"})},
            {"키": "buy_proposals", "값JSON": json.dumps([{"code": "005930", "name": "삼성전자"}])},
        ]

        with patch("core.sheets.base_sheet.GSPREAD_AVAILABLE", True):
            cached = mgr.read_proposals_state_from_sheet(bypass_cache=False)
            self.assertEqual(cached["generated_at"], "2026-11-24 13:42:56")

            fresh = mgr.read_proposals_state_from_sheet(bypass_cache=True)
            self.assertEqual(fresh["generated_at"], "2026-12-08 15:10:00")
            self.assertEqual(len(fresh["buy_proposals"]), 1)

    def test_load_proposals_ignores_older_sheet_and_applies_newer_sheet(self):
        """load_proposals()가 시트 시각과 로컬 시각을 비교해 더 최신 데이터만 반영하는지 검증"""
        atomic_save_json(screener_mod.PROPOSALS_FILE, {
            "generated_at": "2026-12-08 15:10:00",
            "sell_checked_at": "2026-12-08 15:10:00",
            "buy_proposals": [{"code": "005930", "name": "삼성전자"}],
        })

        mock_sheet_mgr = MagicMock()
        mock_sheet_mgr.is_connected = True
        # 1) 시트가 과거 데이터면 로컬 최신본 유지
        mock_sheet_mgr.read_proposals_state_from_sheet.return_value = {
            "generated_at": "2026-11-24 13:42:56",
            "buy_proposals": [{"code": "137310", "name": "에스디바이오센서"}],
        }

        with patch("google_sheet_manager.get_sheet_manager", return_value=mock_sheet_mgr):
            loaded = screener_mod.StockScreener.load_proposals(force_sheet_sync=True)
            self.assertEqual(loaded["generated_at"], "2026-12-08 15:10:00")
            self.assertEqual(loaded["buy_proposals"][0]["code"], "005930")

            # 2) 시트가 더 최신 데이터면 시트 데이터로 갱신 및 bypass_cache 전달 검증
            mock_sheet_mgr.read_proposals_state_from_sheet.return_value = {
                "generated_at": "2026-12-09 15:10:00",
                "buy_proposals": [{"code": "000660", "name": "SK하이닉스"}],
            }
            loaded2 = screener_mod.StockScreener.load_proposals(force_sheet_sync=True, bypass_sheet_cache=True)
            mock_sheet_mgr.read_proposals_state_from_sheet.assert_called_with(bypass_cache=True)
            self.assertEqual(loaded2["generated_at"], "2026-12-09 15:10:00")
            self.assertEqual(loaded2["buy_proposals"][0]["code"], "000660")


if __name__ == "__main__":
    unittest.main()
