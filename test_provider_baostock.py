from contextlib import nullcontext
import fcntl
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import provider_baostock as data


class Result:
    def __init__(self, rows, end_error="0"):
        self.fields = list(rows[0]) if rows else []
        self.rows = iter(rows)
        self.error_code = "0"
        self.error_msg = "test"
        self.end_error = end_error

    def next(self):
        self.row = next(self.rows, None)
        if self.row is None:
            self.error_code = self.end_error
            return False
        return True

    def get_row_data(self):
        return [self.row[field] for field in self.fields]


CODE = "sh.600000"
DAYS = ["2024-12-12", "2024-12-13", "2024-12-16"]


def raw(day, close="10", flag="1"):
    return dict(code=CODE, date=day, open=close, high=close, low=close, close=close,
                preclose=close, volume="0" if flag == "0" else "1300", isST="0",
                tradestatus=flag, adjustflag="3")


class ProviderTests(unittest.TestCase):
    def test_session_holds_user_lock_through_logout_and_releases_after_failure(self):
        sdk = Mock()
        sdk.login.return_value = Result([])
        with tempfile.TemporaryDirectory() as tmp, patch.object(data.Path, "home", return_value=Path(tmp)), patch.dict("sys.modules", baostock=sdk):
            path = Path(tmp) / ".guanshi" / "baostock-session.lock"

            def verify_locked():
                with path.open("a") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

            sdk.logout.side_effect = verify_locked
            with self.assertRaisesRegex(RuntimeError, "采集失败"), data._session():
                verify_locked()
                raise RuntimeError("采集失败")
            sdk.logout.assert_called_once_with()
            with path.open("a") as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_session_logout_error_does_not_mask_original_exception(self):
        """Fix-4 P2：bs.logout() 抛出 OSError/RuntimeError/AttributeError 不得掩盖原始业务异常。"""
        import socket

        for logout_exc in (OSError("socket closed"), RuntimeError("sdk state broken"), AttributeError("missing sock")):
            with self.subTest(logout_exc=type(logout_exc).__name__):
                sdk = Mock()
                sdk.login.return_value = Result([])
                sdk.logout.side_effect = logout_exc
                orig_timeout = socket.getdefaulttimeout()
                with (
                    tempfile.TemporaryDirectory() as tmp,
                    patch.object(data.Path, "home", return_value=Path(tmp)),
                    patch.dict("sys.modules", baostock=sdk),
                ):
                    with (
                        self.assertLogs("guanshi.provider_baostock", level="WARNING"),
                        self.assertRaisesRegex(data.DataUnavailable, "原始业务异常"),
                        data._session(),
                    ):
                        raise data.DataUnavailable("原始业务异常")
                    sdk.logout.assert_called_once_with()
                    self.assertEqual(socket.getdefaulttimeout(), orig_timeout)
                    lock_path = Path(tmp) / ".guanshi" / "baostock-session.lock"
                    with lock_path.open("a") as other:
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_point_in_time_factor_and_halt(self):
        bs = Mock()
        bs.query_history_k_data_plus.return_value = Result([raw(DAYS[0]), raw(DAYS[1], "5"), raw(DAYS[2], "5", "0")])
        bs.query_adjust_factor.return_value = Result([dict(code=CODE, dividOperateDate=DAYS[1], backAdjustFactor="2")])
        bars = data._initial_history(bs, CODE, DAYS)
        self.assertEqual([b["close"] for b in bars], [10, 5, 5])
        self.assertEqual([b["adjusted_close"] for b in bars], [10, 10, 10])
        self.assertFalse(bars[-1]["tradable"])
        bs.query_adjust_factor.assert_called_once_with(CODE, start_date="1990-01-01", end_date=DAYS[-1])

    def test_interior_gap_and_empty_current_row_block_publication(self):
        for rows in [[raw(DAYS[0]), raw(DAYS[2])], [raw(DAYS[0]), raw(DAYS[1])], []]:
            bs = Mock()
            bs.query_history_k_data_plus.return_value = Result(rows)
            with self.assertRaises(data.DataUnavailable):
                data._initial_history(bs, CODE, DAYS)

    def test_new_listing_before_first_quote(self):
        bs = Mock()
        bs.query_history_k_data_plus.return_value = Result([raw(DAYS[2])])
        bs.query_adjust_factor.return_value = Result([])
        bs.query_stock_basic.return_value = Result([dict(code=CODE, ipoDate=DAYS[2])])
        self.assertEqual(len(data._initial_history(bs, CODE, DAYS)), 1)

    def test_missing_volume_only_maps_to_zero_for_explicit_halt(self):
        row = dict(raw(DAYS[-1], flag="0"), volume="")
        self.assertEqual(data._bar(row, 1)["volume"], 0)
        row["tradestatus"] = "1"
        with self.assertRaises(data.DataUnavailable):
            data._bar(row, 1)

    def test_future_or_duplicate_event_fails(self):
        bs = Mock()
        bs.query_history_k_data_plus.return_value = Result([raw(d) for d in DAYS])
        bs.query_adjust_factor.return_value = Result([dict(code=CODE, dividOperateDate="2024-12-17", backAdjustFactor="2")])
        with self.assertRaises(data.DataUnavailable):
            data._initial_history(bs, CODE, DAYS)

    def test_snapshot_partial_or_future_fails(self):
        members = [dict(code=f"sh.{n:06d}", code_name="股票", updateDate="2024-12-16") for n in range(300)]
        for pool, day in [(members[:299], DAYS[-1]), (members, DAYS[1]), (members[:-1] + [members[0]], DAYS[-1])]:
            bs = Mock()
            bs.query_hs300_stocks.return_value = Result(pool)
            with self.assertRaises(data.DataUnavailable):
                data._members(bs, day, [d for d in DAYS if d <= day])

    def test_holiday_week_retains_previous_snapshot(self):
        bs = Mock()
        pool = [dict(code=f"sh.{n:06d}", code_name="股票", updateDate="2024-09-30") for n in range(300)]
        bs.query_hs300_stocks.return_value = Result(pool)
        members, stamp = data._members(bs, "2024-10-08", ["2024-09-30", "2024-10-08"])
        self.assertEqual((len(members), stamp), (300, "2024-09-30"))

    def test_missing_calendar_day_is_not_a_confirmed_closure(self):
        bs = Mock()
        bs.query_trade_dates.return_value = Result([dict(calendar_date="2024-12-14", is_trading_day="0")])
        with self.assertRaises(data.DataUnavailable):
            data._calendar(bs, "2024-12-14", "2024-12-15")
        bs.query_trade_dates.return_value = Result([
            dict(calendar_date="2024-09-30", is_trading_day="1"),
            dict(calendar_date="2024-10-01", is_trading_day="0"),
            dict(calendar_date="2024-10-02", is_trading_day="0"),
        ])
        with patch.object(data, "_session", return_value=nullcontext(bs)):
            cal = data.calendar_map("2024-09-30", "2024-10-02")
        self.assertEqual(cal, {"2024-09-30": True, "2024-10-01": False, "2024-10-02": False})
        with patch.object(data, "_session", return_value=nullcontext(bs)), patch.object(data, "_calendar", return_value=[]):
            with self.assertRaises(data.NotTradingDay):
                data.collect_day("2024-12-14")

    def test_incremental_uses_dated_factor_and_preserves_history(self):
        bs = Mock()
        prev = data._bar(raw(DAYS[1]), 2)
        previous = dict(date=DAYS[1], source="BaoStock", universe="沪深300", stocks=[dict(code=CODE, history=[prev])])
        bs.query_daily_history_k_AStock.return_value = Result([raw(DAYS[2], "5")])
        bs.query_daily_adjust_factor.return_value = Result([dict(code=CODE, dividOperateDate=DAYS[2], backAdjustFactor="4")])
        with patch.object(data, "_session", return_value=nullcontext(bs)), patch.object(data, "_calendar", return_value=DAYS), patch.object(data, "_members", return_value=({CODE: "浦发银行"}, DAYS[-1])):
            result = data.collect_day(DAYS[-1], previous=previous)
        self.assertEqual(result["previous_trading_date"], DAYS[1])
        self.assertEqual(result["stocks"][0]["closes"], [20, 20])
        self.assertEqual(result["stocks"][0]["previous_close"], 5)
        self.assertEqual(previous["stocks"][0]["history"], [prev])
        bs.query_history_k_data_plus.assert_not_called()

    def test_etf_uses_own_raw_quote_and_missing_does_not_block_stock_report(self):
        prev = data._bar(raw(DAYS[1]), 2)
        previous = dict(date=DAYS[1], source="BaoStock", universe="沪深300", stocks=[dict(code=CODE, history=[prev])])
        for present in (True, False):
            bs = Mock()
            bs.query_daily_history_k_AStock.return_value = Result([raw(DAYS[-1])])
            bs.query_daily_adjust_factor.return_value = Result([])
            bs.query_adjust_factor.return_value = Result([])
            quote = dict(raw(DAYS[-1], "4.017"), code=data.TRACKING_ETF)
            bs.query_history_k_data_plus.return_value = Result([quote] if present else [])
            with patch.object(data, "_session", return_value=nullcontext(bs)), \
                 patch.object(data, "_calendar", return_value=DAYS), \
                 patch.object(data, "_members", return_value=({CODE: "浦发银行"}, DAYS[-1])):
                result = data.collect_day(DAYS[-1], previous=previous, track_codes=[data.TRACKING_ETF])
            self.assertEqual([v["code"] for v in result["stocks"]], [CODE])
            self.assertEqual(result["tracking_missing"], [] if present else [data.TRACKING_ETF])
            self.assertEqual([v["open"] for v in result["tracking_quotes"]], [4.017] if present else [])

    def test_removed_constituent_is_priced_separately_and_missing_quotes_remain_missing(self):
        bs = Mock()
        prev_bar = data._bar(raw(DAYS[1]), 2)
        removed = "sz.000001"
        unavailable = "sz.000002"
        previous = dict(date=DAYS[1], source="BaoStock", universe="沪深300", stocks=[
            dict(prev_bar, code=code, name=code, history=[prev_bar]) for code in [CODE, removed]
        ])
        bs.query_daily_history_k_AStock.return_value = Result([raw(DAYS[2]), dict(raw(DAYS[2]), code=removed)])
        bs.query_daily_adjust_factor.return_value = Result([])
        with patch.object(data, "_session", return_value=nullcontext(bs)), patch.object(data, "_calendar", return_value=DAYS), patch.object(data, "_members", return_value=({CODE: "浦发银行"}, DAYS[-1])):
            result = data.collect_day(DAYS[-1], previous=previous, track_codes=[unavailable])
        self.assertEqual([r["code"] for r in result["stocks"]], [CODE])
        self.assertEqual([r["code"] for r in result["tracking_quotes"]], [removed])
        self.assertEqual(result["tracking_quotes"][0]["adjusted_close"], 20)
        self.assertEqual(result["tracking_missing"], [unavailable])

    def test_gap_rebuilds_history_and_reprices_held_stock(self):
        bs = Mock()
        held, delisted = "sz.000001", "sz.000002"
        old = dict(date=DAYS[0], source="BaoStock", universe="沪深300", stocks=[],
                   tracking_quotes=[{"code": held, "back_adjust_factor": 999}])
        bs.query_daily_history_k_AStock.return_value = Result([raw(DAYS[-1]), dict(raw(DAYS[-1]), code=held)])
        bs.query_daily_adjust_factor.return_value = Result([])
        cold_history = [data._bar(raw(d), 1) for d in DAYS]
        with patch.object(data, "_session", return_value=nullcontext(bs)), patch.object(data, "_calendar", return_value=DAYS), patch.object(data, "_members", return_value=({CODE: "浦发银行"}, DAYS[-1])), patch.object(data, "_initial_history", return_value=cold_history) as fetch, patch.object(data, "_events", return_value=[{"code":held,"backAdjustFactor":"2"}]):
            result = data.collect_day(DAYS[-1], previous=old, track_codes=[held, delisted])
        fetch.assert_called_once_with(bs, CODE, DAYS)
        self.assertEqual(result["stocks"][0]["history"], cold_history)
        self.assertEqual(result["tracking_quotes"][0]["adjusted_close"], 20)
        self.assertEqual(result["tracking_missing"], [delisted])

    def test_other_pool_or_future_cache_is_rejected(self):
        bs = Mock()
        with patch.object(data, "_session", return_value=nullcontext(bs)), patch.object(data, "_calendar", return_value=DAYS), patch.object(data, "_members", return_value=({CODE:"浦发银行"}, DAYS[-1])):
            for day, source, pool in [(DAYS[-1], "BaoStock", "沪深300"), (DAYS[0], "其他源", "沪深300"),
                                      (DAYS[0], "BaoStock", "其他名单")]:
                with self.subTest(day=day, source=source, pool=pool), self.assertRaises(ValueError):
                    data.collect_day(DAYS[-1], previous=dict(date=day, source=source, universe=pool))

    def test_interrupted_result_cannot_look_like_successful_eof(self):
        with self.assertRaises(data.DataUnavailable):
            list(data._rows(Result([raw(DAYS[0])], end_error="1001"), "测试"))

    def test_extra_universe_returns_price_history_but_never_partial_on_missing_data(self):
        bs = Mock()
        bars = [data._bar(raw(d), 1) for d in DAYS]
        with patch.object(data, "_session", return_value=nullcontext(bs)), patch.object(data, "_calendar", return_value=DAYS), patch.object(data, "_initial_history", side_effect=[bars, bars, data.DataUnavailable("未上市")]):
            stock, = data.collect_extra_quotes(DAYS[-1], {CODE: "浦发银行"})
            self.assertEqual((stock["date"], stock["history"], stock["closes"]), (DAYS[-1], bars, [10]*3))
            with self.assertRaisesRegex(data.DataUnavailable, "未上市"):
                data.collect_extra_quotes(DAYS[-1], {CODE: "浦发银行", "sz.000001":"平安银行"})

    def test_finance_uses_disclosure_date_and_preserves_missing_metrics(self):
        bs = Mock()
        future = dict(code=CODE, statDate="2024-09-30", pubDate="2024-10-31",
                      netProfit="2400", roeAvg="0.05", gpMargin="")
        earlier = dict(future, statDate="2024-06-30", pubDate="2024-08-17", netProfit="0")
        bs.query_profit_data.side_effect = [Result([future]), Result([earlier])]
        with patch.object(data, "_session", return_value=nullcontext(bs)):
            result = data.collect_finance(CODE, "2024-10-30")
        self.assertEqual(result["report"], dict(period_end="2024-06-30", publication_date="2024-08-17",
                                                net_profit_yuan=0, roe_avg_ratio=0.05, gross_margin_ratio=None))

    def test_finance_skips_unfinished_quarter_and_has_a_bounded_search(self):
        bs = Mock()
        bs.query_profit_data.side_effect = [Result([]) for _ in range(8)]
        with patch.object(data, "_session", return_value=nullcontext(bs)):
            result = data.collect_finance(CODE, "2025-01-03")
        self.assertIsNone(result["report"])
        self.assertEqual(len(bs.query_profit_data.call_args_list), 8)
        self.assertEqual(bs.query_profit_data.call_args_list[0].kwargs, {"code":CODE, "year":2024, "quarter":4})

    def test_finance_invalid_period_blocks_wrong_report(self):
        bs = Mock()
        bs.query_profit_data.return_value = Result([dict(code=CODE, statDate="2024-06-30", pubDate="2024-10-31")])
        with patch.object(data, "_session", return_value=nullcontext(bs)), self.assertRaises(data.DataUnavailable):
            data.collect_finance(CODE, "2024-12-02")

    def test_paced_baostock_auto_relogins_once_on_10001001_and_respects_state_dir(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"GUANSHI_STATE_DIR": tmp}):
                self.assertEqual(data._default_cooldown_path(), Path(tmp) / "baostock-cooldown.json")

            raw_bs = Mock()
            expired = Result([])
            expired.error_code = "10001001"
            ok_res = Result([raw(DAYS[0])])
            raw_bs.query_history_k_data_plus.side_effect = [expired, ok_res]
            raw_bs.login.return_value = Result([])
            paced = data._PacedBaoStock(raw_bs, min_interval_sec=0.0, cooldown_path=Path(tmp) / "cd.json")
            got = list(data._rows(paced.query_history_k_data_plus(CODE, data.PRICE_FIELDS), "测试重登"))
            self.assertEqual(len(got), 1)
            raw_bs.login.assert_called_once()
            self.assertEqual(raw_bs.query_history_k_data_plus.call_count, 2)

    def test_gentle_pacing_elevates_real_interval_and_cooldown_while_keeping_mock_fast(self):
        import json
        import types

        real_like = types.ModuleType("baostock")
        real_like.__file__ = "/opt/venv/lib/python3.12/site-packages/baostock/__init__.py"
        mock_like = Mock()

        self.assertAlmostEqual(data._resolve_min_interval(real_like), data.DEFAULT_QUERY_MIN_INTERVAL_SEC)
        self.assertEqual(data._resolve_min_interval(mock_like), 0.0)

        with tempfile.TemporaryDirectory() as tmp:
            cd_path = Path(tmp) / "bg-cooldown.json"
            with data.gentle_pacing(1.5, cooldown_seconds=21600.0, cooldown_path=cd_path):
                self.assertAlmostEqual(data._resolve_min_interval(real_like), 1.5)
                # Mock 环境下仍保持 0.0 秒，不拖慢测试套件
                self.assertEqual(data._resolve_min_interval(mock_like), 0.0)
                with data.gentle_pacing(0.8, cooldown_seconds=3600.0):
                    # 嵌套取更严格的慢速上限
                    self.assertAlmostEqual(data._resolve_min_interval(real_like), 1.5)

                blocked = Result([])
                blocked.error_code = "10001011"
                blocked.error_msg = "rate limited"
                sdk = Mock()
                sdk.login.return_value = Result([])
                sdk.query_trade_dates.return_value = blocked
                with patch.dict("sys.modules", baostock=sdk):
                    with self.assertRaises(data.BaoStockCooldownError):
                        with data._session() as api:
                            api.query_trade_dates(start_date=DAYS[0], end_date=DAYS[1])
                saved = json.loads(cd_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["cooldown_seconds"], 21600.0)

            # 退出上下文后恢复默认节流与默认冷却参数
            self.assertAlmostEqual(data._resolve_min_interval(real_like), data.DEFAULT_QUERY_MIN_INTERVAL_SEC)
            self.assertEqual(data._ACTIVE_COOLDOWN_SECONDS.get(), data.DEFAULT_COOLDOWN_SECONDS)
            self.assertIsNone(data._ACTIVE_COOLDOWN_PATH.get())

    def test_safe_baostock_transport_handles_eof_and_multipage_pacing(self):
        """回归验证：TCP EOF (b'') 立即抛出 DataUnavailable 不死循环；满 2000 行翻页严格触发 _pace() 节流。"""
        import types

        fake_cons = types.SimpleNamespace(
            MESSAGE_HEADER_LENGTH=10,
            MESSAGE_SPLIT="\x01",
            COMPRESSED_MESSAGE_TYPE_TUPLE=(),
        )

        class EofSocket:
            def __init__(self):
                self.recv_calls = 0

            def sendall(self, _payload):
                pass

            def recv(self, _bufsize):
                self.recv_calls += 1
                if self.recv_calls > 3:
                    raise AssertionError("EOF 未及时退出，触发死循环")
                return b""

        eof_sock = EofSocket()
        fake_ctx = types.SimpleNamespace(default_socket=eof_sock)
        safe_send = data._make_safe_baostock_send_msg(fake_ctx, fake_cons)
        with self.assertRaisesRegex(data.DataUnavailable, "EOF"):
            safe_send("login")
        self.assertEqual(eof_sock.recv_calls, 1)

        # 验证 2000 行分页边界在请求第 2 页前强制调用 pacer._pace()
        sleeps: list[float] = []
        now_box = [50.0]

        def fake_clock():
            return now_box[0]

        def fake_sleep(sec):
            sleeps.append(round(sec, 6))
            now_box[0] += sec

        class MultiPageResult:
            def __init__(self):
                self.fields = ["code", "date"]
                self.error_code = "0"
                self.error_msg = ""
                self.per_page_count = "2"
                self.data = [["sh.600000", DAYS[0]], ["sh.600000", DAYS[1]]]
                self.cur_row_num = 0
                self._page = 1

            def next(self):
                if self.cur_row_num < len(self.data):
                    self._cur = self.data[self.cur_row_num]
                    self.cur_row_num += 1
                    return True
                if self._page == 1 and len(self.data) == 2:
                    self._page = 2
                    self.data = [["sh.600000", DAYS[2]]]
                    self.cur_row_num = 1
                    self._cur = self.data[0]
                    return True
                return False

            def get_row_data(self):
                return self._cur

        raw_sdk = Mock()
        raw_sdk.query_trade_dates.return_value = MultiPageResult()
        paced = data._PacedBaoStock(raw_sdk, min_interval_sec=1.25, clock=fake_clock, sleeper=fake_sleep)
        res = paced.query_trade_dates()
        now_box[0] += 0.25  # 距第 1 页仅过 0.25s，跨页进入第 2 页前必须补睡 1.0s
        rows = list(data._rows(res, "多页节流测试"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(sleeps, [1.0])


if __name__ == "__main__":
    unittest.main()
