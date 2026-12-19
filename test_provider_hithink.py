"""个人研究接口的离线契约测试。"""
import io
import json
import os
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import guanshi
import provider_hithink as th


CODES = ["600519.SH", "000001.SZ"]
NOW = datetime(2026, 12, 16, 18, tzinfo=th.SHANGHAI)


def ms(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=th.SHANGHAI).timestamp() * 1000)


def fake(path, params):
    if path == "news/notice/list":
        return {"items": [{"title": "公告一", "date": "2026-12-11", "pc_url": "invalid"}]}
    items = []
    for code in reversed(CODES):
        row = {"thscode": code}
        if "ths-index" in path:
            row["index_list"] = [{"type": "industry", "name": "银行", "thscode": "881155.TI"},
                                 {"type": "cn_concept", "name": "样本概念", "thscode": "XX.TI"}]
        elif "prices" in path:
            row.update(last_price=42 if code == CODES[0] else 13, price_change_ratio_pct=0, turnover=876, volume=71)
        elif "valuations" in path:
            row.update(name="样本", pe_ttm=-0.1, pb_mrq=None, ps_ttm=0)
        else:
            row["item"] = []
            for y in (2025, 2023, 2024):
                disclosure = f"{y+1}-10-31" if "balance-sheets" in path else f"{y+1}-04-17"
                row["item"].append(dict(thscode=code, period_end_ms=ms(f"{y}-12-31"),
                                        report_date_ms=ms(disclosure), currency="CNY", period="annual",
                                        net_profit=0, act_cash_flow_net=-(y-2020), accounts_receivable=None,
                                        operating_income=5, parent_holder_net_profit=0, assets_total=10, total_debt=0))
        items.append(row)
    return dict(item=items, timestamp=ms("2026-12-16T15:00:01"))


def collect(request=fake):
    return th.collect(CODES, request, clock=lambda: NOW)


class HithinkTests(unittest.TestCase):
    def test_codes_and_documented_batch_limit(self):
        self.assertEqual(th.codes_for("sh.600519，000001.sz,600519"), CODES)
        for invalid in ("", "300001,", "000001.SH", "510300", "AAPL", ",".join(["600519"] * 11)):
            with self.subTest(code=invalid), self.assertRaises(ValueError):
                th.codes_for(invalid)

    def test_group_order_year_join_units_and_distinct_disclosure_dates(self):
        calls = []

        def request(path, params):
            calls.append((path, params))
            return fake(path, params)
        data = collect(request)
        self.assertEqual((data["succeeded"], data["planned"]), (8, 8))
        self.assertEqual(calls[1][1], {"thscode": ",".join(CODES)})
        self.assertEqual(calls[3][1]["thscodes"], ",".join(CODES))
        self.assertEqual([p["thscode"] for _, p in calls[6:]], CODES)
        first, second = data["rows"]
        self.assertFalse(first["errors"])
        self.assertEqual(first["industry"]["name"], "银行")
        self.assertEqual([first["quotes"]["last_price"], second["quotes"]["last_price"]], [42, 13])
        self.assertEqual(first["quotes"]["amount"], 876)
        self.assertNotIn("turnover", first["quotes"])
        self.assertIsNone(first["valuations"]["pb_mrq"])
        self.assertEqual(first["valuations"]["pe_ttm"], -0.1)
        self.assertEqual(first["valuations"]["ps_ttm"], 0)
        self.assertEqual([r["act_cash_flow_net"] for r in first["years"]], [-5, -4, -3])
        self.assertEqual(first["years"][0]["dates"], ["2026-04-17", "2026-10-31", "2026-04-17"])
        self.assertTrue(first["years"][0]["mixed_dates"])
        self.assertEqual(first["years"][0]["net_profit"], 0)
        self.assertIsNone(first["notices"][0]["url"])

    def test_empty_missing_duplicate_and_notices_are_distinct(self):
        def request(path, params):
            data = fake(path, params)
            if "ths-index" in path:
                data["item"].pop()
                data["item"][0]["index_list"].clear()
            if "prices" in path:
                data["item"].append(data["item"][0])
            if "balance" in path:
                data["item"][0]["item"] = []
            if "news" in path:
                data["items"] = []
            return data
        first, second = collect(request)["rows"]
        self.assertIn("缺少该股", first["errors"]["industry"])
        self.assertIn("没有匹配", second["errors"]["industry"])
        self.assertIn("重复", first["errors"]["quotes"])
        self.assertIn("无可用", second["errors"]["balance-sheets"])
        self.assertFalse(second["years"][0]["complete"])
        self.assertEqual(first["notices"], [])
        self.assertNotIn("notices", first["errors"])

    def test_late_report_wrong_code_stale_quote_and_multi_industry(self):
        def request(path, params):
            data = fake(path, params)
            if "ths-index" in path:
                data["item"][0]["index_list"].append(dict(type="industry",name="其他",thscode="X.TI"))
            if "income" in path:
                data["item"][0]["item"][0]["report_date_ms"] = ms("2026-12-17")
            if "cash-flow" in path:
                data["item"][1]["item"][1]["thscode"] = CODES[1]
            if "prices" in path:
                data["timestamp"] = ms("2026-12-15")
            return data
        first, second = collect(request)["rows"]
        self.assertIn("多个行业", second["errors"]["industry"])
        self.assertIn("quotes", first["errors"])
        self.assertIn("income-statements", second["errors"])
        self.assertIn("cash-flow-statements", first["errors"])
        self.assertIsNone(first["years"][0]["dates"][-1])

    def test_weekend_uses_last_trading_day_and_older_data_stays_marked(self):
        saturday = NOW.replace(day=19)
        def request(path, params):
            if "calendar" in path:
                return {"item": [{"date": "20261218", "date_ms": ms("2026-12-18")}]}
            data = fake(path, params)
            data["timestamp"] = ms("2026-12-18T15:00:00")
            return data

        result = th.collect(CODES, request, clock=lambda: saturday)
        self.assertEqual((result["market_day"], result["succeeded"], result["planned"]), ("2026-12-18", 9, 9))
        self.assertFalse(result["rows"][0]["errors"])

        def older(path, params):
            data = request(path, params)
            if "valuations" in path:
                data["timestamp"] = ms("2026-12-17T15:00:00")
            return data
        result = th.collect(CODES, older, clock=lambda: saturday)
        self.assertIn("2026-12-18", result["rows"][0]["errors"]["valuations"])
        self.assertNotIn("quotes", result["rows"][0]["errors"])

    def test_core_fields_and_annual_gaps_are_independent_of_notice_errors(self):
        for field in th.CORE_FIELDS:
            def request(path, params):
                if "notice" in path:
                    raise th.SourceError("本次未取得")
                data = fake(path, params)
                if "financials" in path:
                    data["item"][0]["item"][0][field] = None
                return data
            ok, partial = collect(request)["rows"]
            self.assertTrue(ok["years"][0]["complete"])
            self.assertFalse(partial["years"][0]["complete"], field)
            self.assertIn("years", partial["errors"])
            self.assertIn("notices", partial["errors"])

    def test_envelope_and_limits_stop_without_logging_body(self):
        for status, text in [(429,b""), (200,b'{"code":4001}'), (200,b'{"code":2001}')]:
            with self.assertRaises(th.StopCollection):
                th._response(status, text)
        for status, text in [(301,b"raw body"), (200,b'{"code":2003,"message":"raw body"}'),
                             (200,b'{"code":false, "data":{}}'), (200,b"raw body")]:
            with self.assertRaises(th.SourceError) as error:
                th._response(status, text)
            self.assertNotIn("raw body", str(error.exception))
        calls = []
        def request(path, params):
            calls.append(path)
            raise th.StopCollection("测试限流")
        with self.assertRaises(th.StopCollection):
            collect(request)
        self.assertEqual(len(calls), 1)

    def test_notice_permission_failure_stops_repeat_queries(self):
        calls = []

        def request(path, params):
            if path == "news/notice/list":
                calls.append(params["thscode"])
                raise th.SourceError("账号缺少该接口权限")
            return fake(path, params)

        data = collect(request)
        self.assertEqual(calls, CODES[:1])
        self.assertEqual((data["succeeded"], data["planned"]), (6, 8))
        self.assertIn("缺少", data["rows"][0]["errors"]["notices"])
        self.assertIn("停止", data["rows"][1]["errors"]["notices"])

    def test_transport_rejects_reflected_key_and_uses_fixed_host(self):
        with patch.object(th.http.client, "HTTPSConnection") as connection:
            conn = connection.return_value
            response = conn.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"code":0, "data":{"name":"private-example"}}'
            with self.assertRaises(th.SourceError) as failed:
                th.client("private-example")("a-share/prices/snapshot", {"thscodes": CODES[0]})
            connection.assert_called_once_with("fuyao.aicubes.cn", timeout=10)
            self.assertNotIn("private-example", str(failed.exception))
            self.assertNotIn("private-example", conn.request.call_args.args[1])
            conn.close.assert_called_once()

    def test_cli_uses_private_new_file_without_database_or_remote_key_in_report(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "study.html"
            def request(route, params):
                data = fake(route, params)
                if "news" in route:
                    data["items"][0].update(title="</script><script>alert(1)</script>", pc_url="javascript:test")
                return data
            output = io.StringIO()
            with patch.object(guanshi,"initialize",side_effect=AssertionError), \
                 patch.object(th,"client",return_value=request), \
                 patch.object(th,"now",return_value=NOW), \
                 patch.dict(os.environ, HITHINK_FINANCE_API_KEY="fake-private-value"), \
                 patch("sys.argv", ["guanshi.py","hithink-check","--codes",",".join(CODES),"--report",str(path)]), \
                 redirect_stdout(output), self.assertRaises(SystemExit) as exit_status:
                guanshi.cli()
            self.assertEqual(exit_status.exception.code, 0)
            self.assertEqual(path.stat().st_mode & 0o077, 0)
            content = path.read_text()
            self.assertNotIn("fake-private-value", output.getvalue()+content)
            self.assertNotIn("javascript:test", content)
            self.assertNotIn("</script><script>alert(1)", content)
            stored = json.loads(content.split('type="application/json">')[1].split("</script>")[0])
            self.assertEqual(len(stored["rows"]), 2)
            with self.assertRaises(ValueError):
                th.run(",".join(CODES), path)
