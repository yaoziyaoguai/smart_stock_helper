import csv
import io
import json
import math
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import guanshi
import live_http
import live_research
import local_planner
import research_history
import research_model
from test_guanshi import snapshot
from test_research_strategy import sample


class ResearchIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.personal = directory / "personal.sqlite3"
        self.history = directory / "research.sqlite3"
        guanshi.initialize(self.personal)
        self.db = self.enterContext(closing(guanshi.connect(self.personal)))

    def test_old_backtest_and_unknown_future_archive_have_separate_cutoffs(self):
        first = snapshot()
        second = snapshot("2026-11-27", first["date"])
        for data in [first, second]:
            guanshi.persist(self.db, data, mode="backfill", at=guanshi.now(), membership=None)
        result = live_http.dispatch(self.db, "GET", "/api/backtest", {"date": first["date"]}, {})
        self.assertEqual(result["archive_through"], first["date"])
        self.assertEqual(result["asof"], first["date"])
        self.assertEqual(result["comparison"]["status"], "unavailable")
        self.assertEqual(result["periods"], 0)
        early = live_http.dispatch(self.db, "GET", "/api/backtest", {"date": "2020-01-01"}, {})
        self.assertIsNone(early["archive_through"])
        self.assertIsNone(early["net_return"])

    def test_research_history_is_not_an_unseen_holdout(self):
        with closing(guanshi.connect(self.history)) as db:
            research_history._setup(db)
            db.execute("INSERT INTO span VALUES('2024-01-02','2024-12-31','2023-07-01')")
        with self.assertRaisesRegex(ValueError, "研究库"):
            guanshi.register_holdout(self.db, "2023-12-01", "2024-02-01")
        guanshi.register_holdout(self.db, "2025-01-02", "2025-02-01")

    def test_local_model_can_call_tools_in_sequence_but_cannot_invent_evidence(self):
        data = snapshot()
        report = guanshi.persist(self.db, data, mode="backfill", at=guanshi.now(), membership=None)
        calls = []
        def chat(endpoint, payload):
            calls.append(payload["messages"][-1]["role"])
            if len(calls) == 3:
                return {"message": {"role": "assistant", "content": "收益999%"}}
            args = {"topic": "backtest"} if len(calls) == 1 else {"topic": "candidates"}
            return {"message": {"role": "assistant", "tool_calls": [
                {"function": {"name": "read_evidence", "arguments": args}}]}}
        result = local_planner.model_answer(self.db, "test", report, 20, "历史表现如何，谁入选？", None, None, chat=chat)
        self.assertEqual(calls, ["user", "tool", "tool"])
        self.assertIn("研究库", result["answer"])
        self.assertNotIn("999", result["answer"])
        self.assertTrue(any("#backtest" in e["url"] for e in result["evidence"]))
        self.assertEqual(result["context"]["date"], data["date"])

    def test_local_mode_rejects_remotely_hosted_model(self):
        with patch.object(local_planner, "_post", return_value={"capabilities": ["tools"], "remote_host": "cloud"}):
            with self.assertRaisesRegex(local_planner.LocalModelError, "本机"):
                local_planner.configure_model("remote")

    def test_local_planner_rejects_malformed_ollama_payloads_cleanly(self):
        data = snapshot()
        report = guanshi.persist(self.db, data, mode="backfill", at=guanshi.now(), membership=None)
        for bad_show in ([], {"capabilities": "tools"}, {"capabilities": None}):
            with self.subTest(bad_show=bad_show):
                with patch.object(local_planner, "_post", return_value=bad_show):
                    with self.assertRaises(local_planner.LocalModelError):
                        local_planner.configure_model("qwen3")
        bad_chats = [
            "not-a-dict",
            {},
            {"message": "not-a-dict"},
            {"message": {"tool_calls": "bad"}},
            {"message": {"tool_calls": [123]}},
            {"message": {"tool_calls": [{"function": {"name": "read_evidence", "arguments": "{bad-json"}}]}},
            {"message": {"tool_calls": [{"function": {"name": "read_evidence", "arguments": {"topic": "backtest", "method": "bad"}}}]}},
            {"message": {"tool_calls": [{"function": {"name": "read_evidence", "arguments": {"topic": "stock", "code": 123}}}]}},
        ]
        for bad_reply in bad_chats:
            with self.subTest(bad_reply=bad_reply):
                with self.assertRaises(local_planner.LocalModelError):
                    local_planner.model_answer(
                        self.db, "qwen3", report, 20, "回测表现", None, None,
                        chat=lambda _ep, _pl, r=bad_reply: r,
                    )

    def test_research_model_bundle_two_scorers_history_and_tamper_rejection(self):
        days, bars = sample(n=540)
        stamps = {b["date"]: i for i, b in enumerate(bars[::5])}
        first, last = days[0]["date"], days[-1]["date"]
        with closing(guanshi.connect(self.history)) as rdb:
            research_history._setup(rdb)
            rdb.execute("INSERT INTO build_state(id,status,revision) VALUES(1,'ready','test-rev')")
            rdb.execute("INSERT INTO quality VALUES(1,'test-rev',1,1,1,1,1,1,0)")
            rdb.execute("INSERT INTO span VALUES(?,?,?)", (first, last, bars[0]["date"]))
            rdb.execute("INSERT INTO weeks VALUES(?,?,?)", (first, first, first))
            rdb.executemany("INSERT INTO calendar VALUES(?,?,?)", [(d["date"], d["previous_trading_date"], first) for d in days])
            rdb.executemany("INSERT INTO members VALUES(?,?,?)", [(first, s["code"], s["name"]) for s in days[0]["stocks"]])
            for b in bars:
                if b["code"] != "sh.510300":
                    i = stamps[b["date"]]
                    ix = int(b["code"][-1])
                    p = b["close"] * (1 + 0.12 * math.sin(i * 0.035 * ix) + i * 0.0003 * ix)
                    b.update(close=p, open=p * 0.999, low=0.98 * p, high=p * 1.02, previous_close=p * 0.998, adjusted_close=p,
                             amount=1e8 * ix, turnover=1.2 + 0.2 * ix, pe_ttm=12.0 * ix, pb=1.5 * ix)
                else:
                    b.update(turnover=None, pe_ttm=None, pb=None)
            cols = ",".join("?" for _ in research_history.COLUMNS)
            rdb.executemany(f"INSERT INTO bars VALUES({cols})", [tuple(b[k] for k in research_history.COLUMNS) for b in bars])
            rdb.commit()

        empty = live_http.dispatch(self.db, "GET", "/api/research/model", {"date": last, "horizon": "20"}, {})
        self.assertEqual(empty["status"], "missing")

        bundle_bytes = live_http.dispatch(self.db, "GET", "/api/research/model-bundle", {"date": last, "horizon": "20"}, {})
        with ZipFile(io.BytesIO(bundle_bytes)) as zf:
            spec = json.loads(zf.read("manifest.json"))
            predict = list(csv.DictReader(io.StringIO(zf.read("predict.csv").decode("utf-8"))))
        self.assertLess(spec["train_label_through"], spec["evaluation_start"])

        def make_payload(name, fn):
            base = {k: spec[k] for k in ("format", "as_of", "horizon", "dataset_sha256", "train_label_through")}
            base["model_name"] = name
            base["scores"] = [[r["date"], r["code"], fn(r)] for r in predict]
            return base

        run1 = live_http.dispatch(self.db, "POST", "/api/research/model", {}, make_payload("单因子动量", lambda r: float(r["mom20"])))
        run2 = live_http.dispatch(self.db, "POST", "/api/research/model", {}, make_payload("反向动量", lambda r: -float(r["mom20"])))
        self.assertEqual(run1["metrics"]["model"], run1["metrics"]["momentum"])
        self.assertEqual(len(run2["runs"]), 2)
        fetched = live_http.dispatch(self.db, "GET", "/api/research/model", {"date": last, "horizon": "20", "id": run1["run_id"]}, {})
        self.assertEqual(fetched["model_name"], "单因子动量")

        bad = make_payload("伪造指纹", lambda r: 0.0)
        bad["dataset_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "指纹"):
            live_http.dispatch(self.db, "POST", "/api/research/model", {}, bad)

        wf = live_http.dispatch(self.db, "GET", "/api/research/walk-forward", {"date": last, "horizon": "20"}, {})
        self.assertEqual(wf["status"], "ready")
        self.assertGreaterEqual(len(wf["folds"]), 2)
        self.assertIn("amount_med20", wf["features"])
        self.assertIn("turnover_rel20", wf["features"])

        # P2-9 细粒度锁回归：已缓存的回测对比绝不被另一线程的冷 walk-forward 计算串行阻塞。
        rpath = live_research.research_path(self.db)
        rinfo = live_research.status(rpath)
        warm = live_research.comparison(rpath, rinfo, last, 20, "momentum")
        self.assertEqual(warm["status"], "ready")
        live_research._walk_forward_cached.cache_clear()
        entered = threading.Event()
        release = threading.Event()
        orig_wf = research_model.walk_forward_summary

        def slow_wf(market, *, as_of, horizon):
            entered.set()
            release.wait(timeout=3.0)
            return orig_wf(market, as_of=as_of, horizon=horizon)

        worker_result = {}
        def run_wf():
            with closing(guanshi.connect(self.personal)) as wdb:
                worker_result["wf"] = live_research.walk_forward(wdb, last, 20)

        with patch.object(research_model, "walk_forward_summary", side_effect=slow_wf):
            t = threading.Thread(target=run_wf, daemon=True)
            t.start()
            self.assertTrue(entered.wait(timeout=2.0))
            t0 = time.monotonic()
            fast_comp = live_research.comparison(rpath, rinfo, last, 20, "momentum")
            elapsed = time.monotonic() - t0
            release.set()
            t.join(timeout=5.0)
        self.assertEqual(fast_comp["status"], "ready")
        self.assertLess(elapsed, 0.25)
        self.assertEqual(worker_result["wf"]["status"], "ready")

    def test_local_planner_enforces_historical_date_followup_and_rejects_future_asof(self):
        # 复现审计 P0-4：即使本地模型发起不含 as_of 的合法工具调用，也必须按用户问题中的 2024-06-28 取数，绝不混入当前日报日期。
        data = snapshot("2026-12-02", "2026-12-01")
        report = guanshi.persist(self.db, data, mode="backfill", at=guanshi.now(), membership=None)
        summary_calls = []

        def fake_sum(db, horizon, through=None, method="momentum", start=None):
            summary_calls.append((horizon, through, method, start))
            if through == "2024-06-28" and method == "momentum":
                return {
                    "horizon": horizon, "periods": 6, "completed": 6, "net_return": -0.2115, "max_drawdown": 0.2376,
                    "description": "测试", "records": [],
                    "comparison": {
                        "status": "ready", "start": "2023-12-01", "end": "2024-06-28", "completed": 6,
                        "strategy_return": -0.2115, "benchmark_return": 0.0015, "excess_return": -0.2130,
                        "max_drawdown": 0.2376, "benchmark_drawdown": 0.08, "benchmark_name": "510300", "reason": "",
                        "rankings": [], "rankings_date": "2024-06-28",
                    },
                }
            if through == "2024-06-28" and method == "horizon":
                return {
                    "horizon": horizon, "periods": 6, "completed": 6, "net_return": -0.1700, "max_drawdown": 0.1840,
                    "description": "测试", "records": [],
                    "comparison": {
                        "status": "ready", "start": "2023-12-01", "end": "2024-06-28", "completed": 6,
                        "strategy_return": -0.1700, "benchmark_return": 0.0015, "excess_return": -0.1715,
                        "max_drawdown": 0.1840, "benchmark_drawdown": 0.08, "benchmark_name": "510300", "reason": "",
                        "rankings": [], "rankings_date": "2024-06-28",
                    },
                }
            return {
                "horizon": horizon, "periods": 34, "completed": 34, "net_return": 0.2924, "max_drawdown": 0.2955,
                "description": "测试", "records": [],
                "comparison": {
                    "status": "ready", "start": "2023-12-01", "end": "2026-12-02", "completed": 34,
                    "strategy_return": 0.2924, "benchmark_return": 0.1885, "excess_return": 0.1039,
                    "max_drawdown": 0.2955, "benchmark_drawdown": 0.12, "benchmark_name": "510300", "reason": "",
                    "rankings": [], "rankings_date": "2026-12-02",
                },
            }

        def chat_omit_asof(_ep, payload):
            if payload["messages"][-1]["role"] == "tool":
                return {"message": {"role": "assistant", "content": "done"}}
            return {"message": {"role": "assistant", "tool_calls": [
                {"function": {"name": "read_evidence", "arguments": {"topic": "backtest", "horizon": 20, "method": "momentum"}}}
            ]}}

        with patch("guanshi.summary", side_effect=fake_sum):
            res1 = local_planner.model_answer(
                self.db, "qwen3", report, 20, "截至 2024-06-28 的月档动量收益是多少？", None, None, chat=chat_omit_asof
            )
            self.assertEqual(res1["date"], "2024-06-28")
            self.assertIn("-21.15%", res1["answer"])
            self.assertNotIn("+29.24%", res1["answer"])
            self.assertEqual(summary_calls[-1], (20, "2024-06-28", "momentum", None))
            self.assertTrue(any("date=2024-06-28" in e["url"] for e in res1["evidence"]))

            # 追问「分期限规则呢？」继续保留 query_asof=2024-06-28。
            def chat_horizon(_ep, payload):
                if payload["messages"][-1]["role"] == "tool":
                    return {"message": {"role": "assistant", "content": "done"}}
                return {"message": {"role": "assistant", "tool_calls": [
                    {"function": {"name": "read_evidence", "arguments": {"topic": "backtest", "horizon": 20, "method": "horizon"}}}
                ]}}

            res2 = local_planner.model_answer(
                self.db, "qwen3", report, 20, "分期限规则呢？", None, res1["context"], chat=chat_horizon
            )
            self.assertEqual(res2["date"], "2024-06-28")
            self.assertIn("-17.00%", res2["answer"])
            self.assertEqual(summary_calls[-1], (20, "2024-06-28", "horizon", None))

        # 模型试图传入未来日期必须直接拒绝。
        def chat_future(_ep, _pl):
            return {"message": {"role": "assistant", "tool_calls": [
                {"function": {"name": "read_evidence", "arguments": {"topic": "backtest", "as_of": "2026-12-31"}}}
            ]}}

        with self.assertRaisesRegex(local_planner.LocalModelError, "未来日期"):
            local_planner.model_answer(self.db, "qwen3", report, 20, "回测收益", None, None, chat=chat_future)

        # 支持 digest 主题查询个人账本买得起核对。
        def chat_digest(_ep, payload):
            if payload["messages"][-1]["role"] == "tool":
                return {"message": {"role": "assistant", "content": "done"}}
            return {"message": {"role": "assistant", "tool_calls": [
                {"function": {"name": "read_evidence", "arguments": {"topic": "digest", "horizon": 20}}}
            ]}}

        res_dig = local_planner.model_answer(self.db, "qwen3", report, 20, "谁买不起？", None, None, chat=chat_digest)
        self.assertIn("个人账户可买核对", res_dig["answer"])

        # P0-3：用户显式指定「截至 2024-06-28」时，即便本机模型强行传入第三个合法日期 2026-12-01，仍须锁定 2024-06-28！
        def chat_third_date(_ep, payload):
            if payload["messages"][-1]["role"] == "tool":
                return {"message": {"role": "assistant", "content": "done"}}
            return {"message": {"role": "assistant", "tool_calls": [
                {"function": {"name": "read_evidence", "arguments": {
                    "topic": "backtest", "horizon": 20, "method": "momentum", "as_of": "2026-12-01"
                }}}
            ]}}

        with patch("guanshi.summary", side_effect=fake_sum):
            res_locked = local_planner.model_answer(
                self.db, "qwen3", report, 20, "截至 2024-06-28 的月档动量收益是多少？", None, None, chat=chat_third_date
            )
            self.assertEqual(res_locked["date"], "2024-06-28")
            self.assertIn("-21.15%", res_locked["answer"])
            self.assertNotIn("+29.24%", res_locked["answer"])
            self.assertEqual(summary_calls[-1], (20, "2024-06-28", "momentum", None))

        # 本机模型可调用新增的 changes / decisions 工具主题。
        for topic_name, q_txt, expect_s in (
            ("changes", "从上次收盘起变了什么？", "收盘变化清单"),
            ("decisions", "看看我的决策日记和到期复盘", "决策日记与到期周复盘"),
        ):
            def make_chat(tn):
                def _c(_ep, payload):
                    if payload["messages"][-1]["role"] == "tool":
                        return {"message": {"role": "assistant", "content": "done"}}
                    return {"message": {"role": "assistant", "tool_calls": [
                        {"function": {"name": "read_evidence", "arguments": {"topic": tn, "horizon": 20}}}
                    ]}}
                return _c
            res_new = local_planner.model_answer(self.db, "qwen3", report, 20, q_txt, None, None, chat=make_chat(topic_name))
            self.assertIn(expect_s, res_new["answer"])
