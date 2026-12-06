"""整份扩展股票名单独立排序、覆盖完整性与防回套反例测试。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

import live_pools as pools


def connect_memory() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:", isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def tx(db: sqlite3.Connection):
    class _Tx:
        def __enter__(self):
            db.execute("BEGIN IMMEDIATE")
            return db

        def __exit__(self, exc_type, exc, tb):
            if exc_type is None:
                db.commit()
            else:
                db.rollback()

    return _Tx()


def make_market_dates(end_day: str, length: int = 121) -> list[str]:
    end_dt = date.fromisoformat(end_day)
    start_dt = end_dt - timedelta(days=length - 1)
    return [(start_dt + timedelta(days=i)).isoformat() for i in range(length)]


def make_stock_quote(
    code: str,
    name: str,
    market_dates: list[str],
    *,
    start_price: float = 10.0,
    end_price: float = 12.0,
    tradable: bool = True,
    is_st: bool = False,
) -> dict:
    n = len(market_dates)
    history = []
    closes = []
    for idx, d in enumerate(market_dates):
        ratio = idx / max(1, n - 1)
        px = round(start_price + (end_price - start_price) * ratio, 4)
        prev_px = start_price if idx == 0 else closes[-1]
        bar = {
            "date": d,
            "open": px,
            "high": round(px * 1.02, 4),
            "low": round(px * 0.98, 4),
            "close": px,
            "previous_close": prev_px,
            "volume": 0.0 if not tradable else 50_000.0,
            "tradable": tradable,
            "is_st": is_st,
            "back_adjust_factor": 1.0,
            "adjusted_close": px,
        }
        history.append(bar)
        closes.append(px)
    latest = dict(history[-1])
    latest.update(code=code, name=name, history=history, closes=closes)
    return latest


def make_main_snapshot(day: str = "2026-11-26") -> dict:
    dates = make_market_dates(day, 121)
    stocks = [
        make_stock_quote("sh.600000", "浦发银行", dates, start_price=10.0, end_price=11.0),
        make_stock_quote("sh.600036", "招商银行", dates, start_price=30.0, end_price=36.0),
        make_stock_quote("sz.000001", "平安银行", dates, start_price=12.0, end_price=11.4),
    ]
    return {
        "date": day,
        "previous_trading_date": dates[-2],
        "market_dates": dates,
        "universe": "沪深300",
        "source": "BaoStock",
        "snapshot_date": day,
        "universe_precision": "supplied_effective_members",
        "stocks": stocks,
        "tracking_quotes": [
            {
                "code": "sz.000002",
                "name": "万科A",
                "date": day,
                "open": 8.0,
                "high": 8.2,
                "low": 7.9,
                "close": 8.0,
                "previous_close": 8.0,
                "volume": 10_000.0,
                "tradable": True,
                "is_st": False,
                "adjusted_close": 8.0,
            }
        ],
    }


class ExpandedPoolTests(unittest.TestCase):
    def setUp(self):
        self.db = connect_memory()
        self.addCleanup(self.db.close)
        with tx(self.db):
            pools.init_pools(self.db)

    def test_dated_csv_and_extra_quotes_rank_independently_as_watch_only(self):
        snap = make_main_snapshot("2026-11-26")
        dates = snap["market_dates"]
        # 池外高涨幅标的：通过 provider 独立报价字典与本地授权 CSV 行情文件两种方式验证。
        extra_stock = make_stock_quote("sz.300750", "宁德时代", dates, start_price=150.0, end_price=225.0)
        csv_members = (
            "date,code,name\n"
            "2026-11-26,sh.600000,浦发银行\n"
            "2026-11-26,sh.600036,招商银行\n"
            "2026-11-26,sz.300750,宁德时代\n"
        )
        with tx(self.db):
            published = pools.publish_pool(
                self.db,
                "新能源与金融观察池",
                snap,
                csv_members,
                extra_quotes=[extra_stock],
            )

        self.assertEqual(published["name"], "新能源与金融观察池")
        self.assertEqual(published["date"], "2026-11-26")
        self.assertEqual(published["stock_count"], 3)
        # 独立池内 sz.300750 涨幅 +50% 居第 1，sh.600036 +20% 居第 2，sh.600000 +10% 居第 3；sz.000001 不混入。
        for h in ("5", "20", "120"):
            rows = published["rankings"][h]
            self.assertEqual([r["code"] for r in rows], ["sz.300750", "sh.600036", "sh.600000"])
            self.assertIn("在3只可比较股票中排第1", rows[0]["reason"])
            # 扩展名单绝不能计作已验证买入（严禁出现 consider）。
            self.assertTrue(all(r["decision"] == "watch" and r["evidence"] is None for r in rows))

        # 验证本地授权的带当日历史行情 CSV 文件与带日期文件名的 (code,name) CSV 均可完整建池。
        with tempfile.TemporaryDirectory() as tmp:
            members_path = Path(tmp) / "members_2026-11-26.csv"
            wrong_date_path = Path(tmp) / "members_2026-11-27.csv"
            undated_path = Path(tmp) / "members.csv"
            quotes_path = Path(tmp) / "authorized_quotes_2026-11-26.csv"
            members_path.write_text("code,name\nsh.600036,招商银行\nsh.688981,中芯国际\n", encoding="utf-8")
            wrong_date_path.write_text("code,name\nsh.600036,招商银行\n", encoding="utf-8")
            undated_path.write_text("code,name\nsh.600036,招商银行\n", encoding="utf-8")
            smic = make_stock_quote("sh.688981", "中芯国际", dates, start_price=50.0, end_price=80.0)
            lines = ["code,name,date,open,high,low,close,previous_close,adjusted_close,volume,tradable,is_st"]
            for bar in smic["history"]:
                lines.append(
                    f"sh.688981,中芯国际,{bar['date']},{bar['open']},{bar['high']},{bar['low']},"
                    f"{bar['close']},{bar['previous_close']},{bar['adjusted_close']},{bar['volume']},1,0"
                )
            quotes_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

            with self.assertRaises(ValueError):
                with tx(self.db):
                    pools.publish_pool(self.db, "错日文件池", snap, wrong_date_path)
            with self.assertRaises(ValueError):
                with tx(self.db):
                    pools.publish_pool(self.db, "无日期文件池", snap, undated_path)

            with tx(self.db):
                file_pool = pools.publish_pool(
                    self.db,
                    "硬科技双核池",
                    snap,
                    members_path,
                    extra_quotes=quotes_path,
                )
            self.assertEqual(file_pool["stock_count"], 2)
            self.assertEqual([r["code"] for r in file_pool["rankings"]["20"]], ["sh.688981", "sh.600036"])

        summary = pools.pool_summary(self.db, "2026-11-26")
        self.assertEqual([p["name"] for p in summary["pools"]], ["新能源与金融观察池", "硬科技双核池"])

        # 禁止冒用主基准名单名称「沪深300」。
        with self.assertRaisesRegex(ValueError, "沪深300"):
            with tx(self.db):
                pools.publish_pool(self.db, "沪深300", snap, csv_members, extra_quotes=[extra_stock])

    def test_missing_coverage_never_silently_drops_stocks_or_borrows_tracking_quotes(self):
        snap = make_main_snapshot("2026-11-26")
        # sz.000400 完全无行情；sz.000002 仅存在于持仓退出用的单日 tracking_quotes（无完整历史）。
        for bad_code in ("sz.000400", "sz.000002"):
            csv_text = f"date,code,name\n2026-11-26,sh.600000,浦发银行\n2026-11-26,{bad_code},缺失样本\n"
            with self.assertRaises(ValueError):
                with tx(self.db):
                    pools.publish_pool(self.db, "残缺池", snap, csv_text)
        self.assertEqual(pools.pool_summary(self.db, "2026-11-26"), {"pools": []})

    def test_rejects_retroactive_members_future_bars_stale_quotes_and_main_price_override(self):
        snap = make_main_snapshot("2026-11-26")
        dates = snap["market_dates"]

        # 反例 1：把 2026-11-27 的未来/次日名单回套到 2026-11-26 快照上。
        future_csv = "date,code,name\n2026-11-27,sh.600000,浦发银行\n"
        with self.assertRaisesRegex(ValueError, "2026-11-27"):
            with tx(self.db):
                pools.publish_pool(self.db, "穿越名单池", snap, future_csv)

        # 反例 2：名单内混杂不同日期或重复股票代码。
        mixed_csv = "date,code,name\n2026-11-26,sh.600000,浦发银行\n2026-11-25,sh.600036,招商银行\n"
        dup_csv = "date,code,name\n2026-11-26,sh.600000,浦发银行\n2026-11-26,sh.600000,浦发银行\n"
        for invalid_csv in (mixed_csv, dup_csv):
            with self.assertRaises(ValueError):
                with tx(self.db):
                    pools.publish_pool(self.db, "异常名单池", snap, invalid_csv)

        # 反例 3：extra_quotes 混入 2026-11-27 未来 K 线、缺少当日收盘，或仅有 1 日报价缺少最短 5 日回看历史。
        future_dates = [*dates, "2026-11-27"]
        future_quote = make_stock_quote("sz.300750", "宁德时代", future_dates)
        stale_quote = make_stock_quote("sz.300750", "宁德时代", dates[:-1])
        one_day_quote = make_stock_quote("sz.300750", "宁德时代", [dates[-1]])
        valid_ext_csv = "date,code,name\n2026-11-26,sh.600000,浦发银行\n2026-11-26,sz.300750,宁德时代\n"
        for bad_quote in (future_quote, stale_quote, one_day_quote):
            with self.assertRaises(ValueError):
                with tx(self.db):
                    pools.publish_pool(self.db, "时间错位池", snap, valid_ext_csv, extra_quotes=[bad_quote])

        # 反例 4：extra_quotes 试图篡改主快照已有沪深300成分股的当日价格。
        tampered = make_stock_quote("sh.600000", "浦发银行", dates, start_price=10.0, end_price=99.0)
        with self.assertRaises(ValueError):
            with tx(self.db):
                pools.publish_pool(
                    self.db,
                    "篡改主行情池",
                    snap,
                    "date,code,name\n2026-11-26,sh.600000,浦发银行\n",
                    extra_quotes=[tampered],
                )

    def test_retains_each_date_snapshot_immutably_without_overwrite_or_cross_day_leak(self):
        snap_d1 = make_main_snapshot("2026-11-26")
        snap_d2 = make_main_snapshot("2026-11-27")

        csv_d1 = "date,code,name\n2026-11-26,sh.600000,浦发银行\n2026-11-26,sz.000001,平安银行\n"
        csv_d2 = (
            "date,code,name\n"
            "2026-11-27,sh.600000,浦发银行\n"
            "2026-11-27,sh.600036,招商银行\n"
            "2026-11-27,sz.000001,平安银行\n"
        )
        with tx(self.db):
            p1 = pools.publish_pool(self.db, "个人红利池", snap_d1, csv_d1)
            # 完全相同输入重跑保持幂等，不重复写入也不报错。
            p1_retry = pools.publish_pool(self.db, "个人红利池", snap_d1, csv_d1)
            p2 = pools.publish_pool(self.db, "个人红利池", snap_d2, csv_d2)
        self.assertEqual(p1, p1_retry)

        # 同一日期试图用另一份成员覆盖既有快照必须拒绝。
        overwrite_d1 = "date,code,name\n2026-11-26,sh.600036,招商银行\n"
        with self.assertRaises(ValueError):
            with tx(self.db):
                pools.publish_pool(self.db, "个人红利池", snap_d1, overwrite_d1)

        # 核对两日快照各自独立保留，且未发布日返回空列表而不跨日回套。
        sum_d0 = pools.pool_summary(self.db, "2026-11-25")
        sum_d1 = pools.pool_summary(self.db, "2026-11-26")
        sum_d2 = pools.pool_summary(self.db, "2026-11-27")
        self.assertEqual(sum_d0, {"pools": []})
        self.assertEqual(len(sum_d1["pools"]), 1)
        self.assertEqual(sum_d1["pools"][0]["stock_count"], 2)
        self.assertEqual(len(sum_d2["pools"]), 1)
        self.assertEqual(sum_d2["pools"][0]["stock_count"], 3)
        self.assertEqual(sum_d2["pools"][0], p2)

        # 数据库级不可变触发器同样拦截直接篡改或删除。
        with self.assertRaises(sqlite3.IntegrityError):
            with tx(self.db):
                self.db.execute("DELETE FROM pool_archives WHERE day = '2026-11-26'")


if __name__ == "__main__":
    unittest.main()
