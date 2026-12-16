"""观测增量复用隔离单测：纯合成行情，不访问真实库、凭据或网络。"""
import copy
from datetime import datetime, timedelta
import unittest

import hithink_observation as obs
import provider_hithink as th


def _ms(iso_str):
    dt = datetime.fromisoformat(iso_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=th.SHANGHAI)
    return int(dt.timestamp() * 1000)


def _trading_days(clock):
    days = (clock - timedelta(days=i) for i in reversed(range(31)))
    return [d.date().isoformat() for d in days if d.weekday() < 5]


def _annual_years(today_date):
    """返回在 today_date 当日已披露完毕的最近三个完整年报年份（披露日 <= today_date）。"""
    latest_year = today_date.year - 1 if today_date.month >= 5 else today_date.year - 2
    return (latest_year, latest_year - 1, latest_year - 2)


def make_fake_source(clock, *, price=42, industry_name="银行", industry_code="881155.TI", calls=None,
                     fail_industry=False, fail_balance=False):
    today = clock.date()
    today_iso = today.isoformat()
    years = _annual_years(today)

    def request(path, params):
        if calls is not None:
            calls.append((path, dict(params)))
        if "calendar" in path:
            return {"item": [{"date": d.replace("-", ""), "date_ms": _ms(d)} for d in _trading_days(clock)]}
        if path == "news/notice/list":
            return {"items": [{"title": "公告一", "date": today_iso, "pc_url": None}]}
        codes = (params.get("thscodes") or params["thscode"]).split(",")
        if "historical" in path:
            return {
                "interval": "1d",
                "adjust": "none",
                "item": [
                    {"thscode": c, "item": [{"date_ms": _ms(today_iso), "close_price": price, "volume": 120}]}
                    for c in reversed(codes)
                ],
            }
        if "ths-index" in path and fail_industry:
            raise th.SourceError("行业接口暂不可用")
        if "balance-sheets" in path and fail_balance:
            raise th.SourceError("资产负债表暂不可用")

        items = []
        for code in reversed(codes):
            row = {"thscode": code}
            if "ths-index" in path:
                row["index_list"] = [{"type": "industry", "name": industry_name, "thscode": industry_code}]
            elif "prices" in path:
                row.update(last_price=price, price_change_ratio_pct=0.5, turnover=876, volume=120)
            elif "valuations" in path:
                row.update(name=f"样本{code[:6]}", pe_ttm=12.5, pb_mrq=1.8, ps_ttm=2.1)
            else:
                row["item"] = []
                for y in years:
                    disclosed = f"{y + 1}-04-28" if "balance-sheets" in path else f"{y + 1}-04-17"
                    row["item"].append(dict(
                        thscode=code, period_end_ms=_ms(f"{y}-12-31"), report_date_ms=_ms(disclosed),
                        currency="CNY", period="annual", operating_income=50, net_profit=10,
                        parent_holder_net_profit=9, accounts_receivable=None, assets_total=100,
                        total_debt=30, act_cash_flow_net=12,
                    ))
            items.append(row)
        return {"item": items, "timestamp": _ms(f"{today_iso}T15:00:01")}

    return request


def make_quotes(clock, *, price=42, seen=None):
    day = clock.date().isoformat()

    def reference(symbols):
        if seen is not None:
            seen.extend(symbols)
        return {
            sym: dict(code=sym, price=price, quote_at=f"{day} 15:02:00",
                      trade_date=day, source="tencent", tradable=True)
            for sym in symbols
        }

    return reference


class IncrementalReuseTests(unittest.TestCase):
    def test_full_reuse_skips_industry_and_statements_but_always_fetches_daily(self):
        day1 = datetime(2026, 12, 10, 15, 20, tzinfo=th.SHANGHAI)
        day2 = datetime(2026, 12, 16, 15, 20, tzinfo=th.SHANGHAI)

        calls1 = []
        r1 = obs.observe(make_fake_source(day1, price=42, industry_name="旧行业", calls=calls1),
                         make_quotes(day1, price=42), clock=lambda: day1)
        self.assertEqual((r1["planned"], r1["succeeded"], len(calls1)), (16, 16, 16))
        self.assertTrue(all(row["industry_as_of"] == "2026-12-10" for row in r1["rows"]))
        self.assertTrue(all(row["years_as_of"] == "2026-12-10" for row in r1["rows"]))

        reuse = {row["code"]: dict(copy.deepcopy(row), day="2026-12-10") for row in r1["rows"]}
        reuse_before = copy.deepcopy(reuse)

        calls2, ref_seen = [], []
        r2 = obs.observe(make_fake_source(day2, price=55, industry_name="新行业", calls=calls2),
                         make_quotes(day2, price=55, seen=ref_seen), clock=lambda: day2, reuse=reuse)

        # 仅保留日历(1) + 行情(1) + 估值(1) + 日线(3) = 6 次，行业与三表零请求
        self.assertEqual((r2["planned"], r2["succeeded"], len(calls2)), (6, 6, 6))
        self.assertFalse(any("ths-index" in p or "financials" in p for p, _ in calls2))
        self.assertEqual(sum("calendar" in p for p, _ in calls2), 1)
        self.assertEqual(sum("prices/snapshot" in p for p, _ in calls2), 1)
        self.assertEqual(sum("valuations/snapshot" in p for p, _ in calls2), 1)
        self.assertEqual(sum("historical-batch" in p for p, _ in calls2), 3)
        self.assertEqual(len(ref_seen), 30)
        self.assertEqual([row["code"] for row in r2["rows"]], obs.CODES)
        self.assertEqual(obs._stats(r2["rows"]), dict(
            matched=30, different=0, conflict=0, snapshot_missing=0, missing=0, expected=30, complete=30, mixed=30))
        # 当日价格与独立比对更新为 55，复用字段沿用原始采集日 2026-12-10 且未改动入参 reuse
        self.assertEqual(r2["rows"][0]["quotes"]["last_price"], 55)
        self.assertEqual(r2["rows"][0]["verification"]["daily_fen"], 5500)
        self.assertEqual(r2["rows"][0]["industry"]["name"], "旧行业")
        self.assertEqual(r2["rows"][0]["industry_as_of"], "2026-12-10")
        self.assertEqual(r2["rows"][0]["years_as_of"], "2026-12-10")
        self.assertEqual(reuse, reuse_before)

    def test_legacy_row_falls_back_to_day_and_raw_tables_while_explicit_empty_refetches(self):
        day1 = datetime(2026, 12, 12, 15, 20, tzinfo=th.SHANGHAI)
        day2 = datetime(2026, 12, 16, 15, 20, tzinfo=th.SHANGHAI)
        codes = obs.CODES[:3]
        base = th.collect(codes, make_fake_source(day1, industry_name="旧白酒"), observation=True, clock=lambda: day1)

        # 1) 旧行：不含 industry_as_of / years_as_of 字段，仅含 day -> 回退 day
        legacy = copy.deepcopy(base["rows"][0])
        legacy.pop("industry_as_of")
        legacy.pop("years_as_of")
        legacy["day"] = "2026-12-12"

        # 2) 新行：显式带 industry_as_of=None / years_as_of=""，即使 day 很新也绝不回退 day
        explicit_empty = copy.deepcopy(base["rows"][1])
        explicit_empty["day"] = "2026-12-15"
        explicit_empty["industry_as_of"] = None
        explicit_empty["years_as_of"] = ""

        # 3) 旧行：无 years 键但提供原始标准化三表字典 + day -> 兼容解析并产出 years，不泄漏三表键
        raw_tables_row = copy.deepcopy(base["rows"][2])
        raw_tables_row.pop("industry_as_of")
        raw_tables_row.pop("years_as_of")
        old_years = raw_tables_row.pop("years")
        raw_tables_row["day"] = "2026-12-12"
        for idx, (kind, fields) in enumerate(th.STATEMENTS.items()):
            raw_tables_row[kind] = {
                y["period"]: dict(disclosed=y["dates"][idx], **{f: y[f] for f in fields})
                for y in old_years
            }

        calls = []
        res = th.collect(
            codes,
            make_fake_source(day2, industry_name="新采行业", calls=calls),
            observation=True,
            clock=lambda: day2,
            reuse={codes[0]: legacy, codes[1]: explicit_empty, codes[2]: raw_tables_row},
        )
        ind_calls = [p["thscode"] for path, p in calls if "ths-index" in path]
        fin_calls = [p["thscodes"] for path, p in calls if "financials" in path]
        self.assertEqual(ind_calls, [codes[1]])
        self.assertEqual(fin_calls, [codes[1]] * 3)

        r0, r1, r2 = res["rows"]
        self.assertEqual((r0["industry"]["name"], r0["industry_as_of"], r0["years_as_of"]),
                         ("旧白酒", "2026-12-12", "2026-12-12"))
        self.assertEqual((r1["industry"]["name"], r1["industry_as_of"], r1["years_as_of"]),
                         ("新采行业", "2026-12-16", "2026-12-16"))
        self.assertEqual((r2["industry_as_of"], r2["years_as_of"], len(r2["years"])),
                         ("2026-12-12", "2026-12-12", 3))
        for kind in th.STATEMENTS:
            self.assertNotIn(kind, r2)

    def test_anti_sliding_renewal_ttl_seasons_and_cross_year(self):
        codes = obs.CODES[:2]

        # 1) 非年报季（12月）：行业 7 天防滑动、三表 30 天
        d1 = datetime(2026, 12, 1, 15, 20, tzinfo=th.SHANGHAI)
        r_d1 = th.collect(codes, make_fake_source(d1, industry_name="初次行业"), observation=True, clock=lambda: d1)
        reuse_d1 = {r["code"]: dict(r, day="2026-12-01") for r in r_d1["rows"]}

        # 第 7 天（2026-12-08）：行业恰好 7 天仍复用，但 industry_as_of 严禁滑动到 12-08
        d7 = datetime(2026, 12, 8, 15, 20, tzinfo=th.SHANGHAI)
        calls_d7 = []
        r_d7 = th.collect(codes, make_fake_source(d7, industry_name="七日新行业", calls=calls_d7),
                          observation=True, clock=lambda: d7, reuse=reuse_d1)
        self.assertFalse(any("ths-index" in p or "financials" in p for p, _ in calls_d7))
        self.assertEqual(r_d7["rows"][0]["industry_as_of"], "2026-12-01")
        self.assertEqual(r_d7["rows"][0]["years_as_of"], "2026-12-01")

        # 第 8 天（2026-12-09）：即使入参 day="2026-12-08"，因 industry_as_of="2026-12-01" 满 8 天必须重采行业；三表仍复用
        d8 = datetime(2026, 12, 9, 15, 20, tzinfo=th.SHANGHAI)
        reuse_d7 = {r["code"]: dict(r, day="2026-12-08") for r in r_d7["rows"]}
        calls_d8 = []
        r_d8 = th.collect(codes, make_fake_source(d8, industry_name="八日重采行业", calls=calls_d8),
                          observation=True, clock=lambda: d8, reuse=reuse_d7)
        self.assertEqual(sum("ths-index" in p for p, _ in calls_d8), 1)
        self.assertEqual(sum("financials" in p for p, _ in calls_d8), 0)
        self.assertEqual(r_d8["rows"][0]["industry"]["name"], "八日重采行业")
        self.assertEqual(r_d8["rows"][0]["industry_as_of"], "2026-12-09")
        self.assertEqual(r_d8["rows"][0]["years_as_of"], "2026-12-01")

        # 2) 年报季（1-4 月）：三表不超过 3 天防滑动；第 3 天复用，第 4 天重采三表而行业（4 <= 7）继续复用
        m1 = datetime(2026, 3, 2, 15, 20, tzinfo=th.SHANGHAI)
        r_m1 = th.collect(codes, make_fake_source(m1), observation=True, clock=lambda: m1)
        reuse_m1 = {r["code"]: dict(r, day="2026-03-02") for r in r_m1["rows"]}

        m3 = datetime(2026, 3, 5, 15, 20, tzinfo=th.SHANGHAI)
        calls_m3 = []
        r_m3 = th.collect(codes, make_fake_source(m3, calls=calls_m3), observation=True, clock=lambda: m3, reuse=reuse_m1)
        self.assertFalse(any("ths-index" in p or "financials" in p for p, _ in calls_m3))
        self.assertEqual(r_m3["rows"][0]["years_as_of"], "2026-03-02")

        m4 = datetime(2026, 3, 6, 15, 20, tzinfo=th.SHANGHAI)
        reuse_m3 = {r["code"]: dict(r, day="2026-03-05") for r in r_m3["rows"]}
        calls_m4 = []
        r_m4 = th.collect(codes, make_fake_source(m4, calls=calls_m4), observation=True, clock=lambda: m4, reuse=reuse_m3)
        self.assertEqual(sum("ths-index" in p for p, _ in calls_m4), 0)
        self.assertEqual(sum("financials" in p for p, _ in calls_m4), 3)
        self.assertEqual(r_m4["rows"][0]["industry_as_of"], "2026-03-02")
        self.assertEqual(r_m4["rows"][0]["years_as_of"], "2026-03-06")

        # 3) 非年报季（5-12 月）：30 天边界，第 30 天复用，第 31 天重采
        may1 = datetime(2026, 5, 1, 15, 20, tzinfo=th.SHANGHAI)
        r_may1 = th.collect(codes, make_fake_source(may1), observation=True, clock=lambda: may1)
        reuse_may1 = {r["code"]: dict(r, day="2026-05-01") for r in r_may1["rows"]}

        may31 = datetime(2026, 5, 31, 15, 20, tzinfo=th.SHANGHAI)
        calls_30 = []
        r_30 = th.collect(codes, make_fake_source(may31, calls=calls_30), observation=True, clock=lambda: may31, reuse=reuse_may1)
        self.assertEqual(sum("financials" in p for p, _ in calls_30), 0)
        self.assertEqual(r_30["rows"][0]["years_as_of"], "2026-05-01")

        jun1 = datetime(2026, 6, 1, 15, 20, tzinfo=th.SHANGHAI)
        calls_31 = []
        r_31 = th.collect(codes, make_fake_source(jun1, calls=calls_31), observation=True, clock=lambda: jun1, reuse=reuse_may1)
        self.assertEqual(sum("financials" in p for p, _ in calls_31), 3)
        self.assertEqual(r_31["rows"][0]["years_as_of"], "2026-06-01")

        # 4) 跨年：仅隔 2 天（2026-12-31 -> 2027-01-02）也必须重采行业与三表
        dec31 = datetime(2026, 12, 31, 15, 20, tzinfo=th.SHANGHAI)
        r_dec31 = th.collect(codes, make_fake_source(dec31), observation=True, clock=lambda: dec31)
        reuse_dec31 = {r["code"]: dict(r, day="2026-12-31") for r in r_dec31["rows"]}

        jan2 = datetime(2027, 1, 2, 15, 20, tzinfo=th.SHANGHAI)
        calls_ny = []
        r_ny = th.collect(codes, make_fake_source(jan2, calls=calls_ny), observation=True, clock=lambda: jan2, reuse=reuse_dec31)
        self.assertEqual(sum("ths-index" in p for p, _ in calls_ny), 1)
        self.assertEqual(sum("financials" in p for p, _ in calls_ny), 3)
        self.assertEqual((r_ny["rows"][0]["industry_as_of"], r_ny["rows"][0]["years_as_of"]),
                         ("2027-01-02", "2027-01-02"))

    def test_future_illegal_corrupt_missing_and_error_entries_force_refetch(self):
        day = datetime(2026, 12, 16, 15, 20, tzinfo=th.SHANGHAI)
        prev = datetime(2026, 12, 15, 15, 20, tzinfo=th.SHANGHAI)
        code = obs.CODES[0]
        good = dict(th.collect([code], make_fake_source(prev), observation=True, clock=lambda: prev)["rows"][0], day="2026-12-15")

        bad_both_cases = [
            ("未来 day", dict(good, day="2026-12-17")),
            ("未来 as_of", dict(good, industry_as_of="2026-12-17", years_as_of="2026-12-17")),
            ("as_of 晚于 day", dict(good, day="2026-12-14", industry_as_of="2026-12-15", years_as_of="2026-12-15")),
            ("非法日期格式", dict(good, day="2026-02-30", industry_as_of="2026-02-30", years_as_of="2026/12/15")),
            ("代码不匹配", dict(good, code=obs.CODES[1])),
            ("errors 非字典", dict(good, errors=None)),
        ]
        for label, bad_row in bad_both_cases:
            with self.subTest(case=label):
                calls = []
                res = th.collect([code], make_fake_source(day, calls=calls), observation=True,
                                 clock=lambda: day, reuse={code: bad_row})
                self.assertEqual(sum("ths-index" in p for p, _ in calls), 1)
                self.assertEqual(sum("financials" in p for p, _ in calls), 3)
                self.assertEqual(res["rows"][0]["industry_as_of"], "2026-12-16")
                self.assertEqual(res["rows"][0]["years_as_of"], "2026-12-16")

        # 单域故障与缺字段：行业有错误/缺字段只重采行业；三表有错误/缺字段/布尔值/未来披露日只重采三表
        ind_err = copy.deepcopy(good)
        ind_err["errors"]["industry"] = "没有匹配的行业"
        calls = []
        res = th.collect([code], make_fake_source(day, calls=calls), observation=True, clock=lambda: day, reuse={code: ind_err})
        self.assertEqual(sum("ths-index" in p for p, _ in calls), 1)
        self.assertEqual(sum("financials" in p for p, _ in calls), 0)
        self.assertEqual((res["rows"][0]["industry_as_of"], res["rows"][0]["years_as_of"]), ("2026-12-16", "2026-12-15"))

        bad_years_cases = []
        for name, mutate in [
            ("余额表错误", lambda r: r["errors"].__setitem__("balance-sheets", "无可用年报")),
            ("跨表错误", lambda r: r["errors"].__setitem__("years", "未齐")),
            ("仅两年", lambda r: r["years"].pop()),
            ("标记未完成", lambda r: r["years"][0].__setitem__("complete", False)),
            ("缺核心金额", lambda r: r["years"][0].__setitem__("net_profit", None)),
            ("布尔伪装数字", lambda r: r["years"][0].__setitem__("operating_income", True)),
            ("缺少字段键", lambda r: r["years"][0].pop("accounts_receivable")),
            ("披露日缺失", lambda r: r["years"][0]["dates"].__setitem__(1, None)),
            ("披露日晚于采集日", lambda r: r["years"][0]["dates"].__setitem__(0, "2026-12-16")),
        ]:
            row = copy.deepcopy(good)
            mutate(row)
            bad_years_cases.append((name, row))

        for label, bad_row in bad_years_cases:
            with self.subTest(years_case=label):
                calls = []
                res = th.collect([code], make_fake_source(day, calls=calls), observation=True,
                                 clock=lambda: day, reuse={code: bad_row})
                self.assertEqual(sum("ths-index" in p for p, _ in calls), 0)
                self.assertEqual(sum("financials" in p for p, _ in calls), 3)
                self.assertEqual((res["rows"][0]["industry_as_of"], res["rows"][0]["years_as_of"]),
                                 ("2026-12-15", "2026-12-16"))

        # 本次采集本身失败时，对应 *_as_of 必须为空 (None)
        failed = th.collect([code], make_fake_source(day, fail_industry=True, fail_balance=True),
                            observation=True, clock=lambda: day)
        self.assertIsNone(failed["rows"][0]["industry_as_of"])
        self.assertIsNone(failed["rows"][0]["years_as_of"])

    def test_mixed_subset_rebatches_statements_by_10_and_industry_in_single_batch(self):
        day1 = datetime(2026, 12, 10, 15, 20, tzinfo=th.SHANGHAI)
        day2 = datetime(2026, 12, 16, 15, 20, tzinfo=th.SHANGHAI)
        r1 = obs.observe(make_fake_source(day1, industry_name="旧行业"), make_quotes(day1), clock=lambda: day1)
        reuse = {row["code"]: dict(copy.deepcopy(row), day="2026-12-10") for row in r1["rows"]}

        # 15 只行业过期（跨全部 3 批，行业仍合并为 1 批）；12 只三表缺/错（跨全部 3 批，重排为 10+2 共 2 批×3=6 次）
        missing_ind_idx = list(range(0, 30, 2))
        missing_yr_idx = [1, 3, 5, 7, 11, 13, 15, 17, 21, 23, 25, 27]
        missing_ind_codes = [obs.CODES[i] for i in missing_ind_idx]
        missing_yr_codes = [obs.CODES[i] for i in missing_yr_idx]

        for c in missing_ind_codes:
            reuse[c]["industry_as_of"] = "2026-12-08"  # 满 8 天过期
        for c in missing_yr_codes[:6]:
            reuse[c]["errors"]["income-statements"] = "旧错"
        for c in missing_yr_codes[6:]:
            reuse[c]["years"] = reuse[c]["years"][:2]

        calls, ref_seen = [], []
        r2 = obs.observe(make_fake_source(day2, industry_name="重采行业", calls=calls),
                         make_quotes(day2, seen=ref_seen), clock=lambda: day2, reuse=reuse)

        # 日历(1) + 行情(1) + 行业(1) + 估值(1) + 三表(2×3=6) + 日线(3) = 13 次
        self.assertEqual((r2["planned"], r2["succeeded"], len(calls)), (13, 13, 13))
        ind_batches = [p["thscode"].split(",") for path, p in calls if "ths-index" in path]
        self.assertEqual(ind_batches, [missing_ind_codes])
        income_batches = [p["thscodes"].split(",") for path, p in calls if "income-statements" in path]
        self.assertEqual(income_batches, [missing_yr_codes[:10], missing_yr_codes[10:]])
        self.assertEqual(len(ref_seen), 30)

        by_code = {row["code"]: row for row in r2["rows"]}
        for c in obs.CODES:
            if c in missing_ind_codes:
                self.assertEqual(by_code[c]["industry"]["name"], "重采行业")
                self.assertEqual(by_code[c]["industry_as_of"], "2026-12-16")
            else:
                self.assertEqual(by_code[c]["industry"]["name"], "旧行业")
                self.assertEqual(by_code[c]["industry_as_of"], "2026-12-10")
            self.assertEqual(by_code[c]["years_as_of"], "2026-12-16" if c in missing_yr_codes else "2026-12-10")

    def test_observation_false_ignores_reuse_and_verified_rows_forwards_reuse(self):
        day1 = datetime(2026, 12, 15, 15, 20, tzinfo=th.SHANGHAI)
        day2 = datetime(2026, 12, 16, 15, 20, tzinfo=th.SHANGHAI)
        codes = obs.CODES[:2]
        r1 = th.collect(codes, make_fake_source(day1, industry_name="旧行业"), observation=True, clock=lambda: day1)
        reuse = {row["code"]: dict(row, day="2026-12-15") for row in r1["rows"]}

        # observation=False 严禁采用 reuse
        calls_non_obs = []
        r_non_obs = th.collect(codes, make_fake_source(day2, industry_name="现采行业", calls=calls_non_obs),
                               observation=False, clock=lambda: day2, reuse=reuse)
        self.assertEqual((r_non_obs["planned"], r_non_obs["succeeded"], len(calls_non_obs)), (8, 8, 8))
        self.assertEqual(r_non_obs["rows"][0]["industry"]["name"], "现采行业")
        self.assertEqual(r_non_obs["rows"][0]["industry_as_of"], "2026-12-16")
        self.assertEqual(r_non_obs["rows"][0]["years_as_of"], "2026-12-16")

        # verified_rows 直接透传 reuse（2 只全部命中复用：行情1 + 估值1 + 日线1 = 3 次）
        calls_vr = []
        r_vr = obs.verified_rows(codes, make_fake_source(day2, industry_name="不应采", calls=calls_vr),
                                 make_quotes(day2), clock=lambda: day2, started=day2, reuse=reuse)
        self.assertEqual((r_vr["planned"], r_vr["succeeded"], len(calls_vr)), (3, 3, 3))
        self.assertEqual(r_vr["rows"][0]["industry"]["name"], "旧行业")
        self.assertEqual(r_vr["rows"][0]["industry_as_of"], "2026-12-15")
        self.assertEqual(r_vr["rows"][0]["years_as_of"], "2026-12-15")

        # 部分 reuse 缺键 + 当日行业重采失败：已复用标的保留旧行业与原采集日，缺失标的报行业错且 industry_as_of=None
        partial_reuse = {codes[0]: reuse[codes[0]]}
        r_part = th.collect(codes, make_fake_source(day2, fail_industry=True),
                            observation=True, clock=lambda: day2, reuse=partial_reuse)
        self.assertEqual(r_part["rows"][0]["industry"]["name"], "旧行业")
        self.assertEqual(r_part["rows"][0]["industry_as_of"], "2026-12-15")
        self.assertNotIn("industry", r_part["rows"][0]["errors"])
        self.assertIn("industry", r_part["rows"][1]["errors"])
        self.assertIsNone(r_part["rows"][1]["industry_as_of"])
        self.assertEqual(r_part["rows"][1]["years_as_of"], "2026-12-16")


if __name__ == "__main__":
    unittest.main()
