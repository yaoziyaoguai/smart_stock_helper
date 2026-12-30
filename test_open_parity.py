"""P02：开盘能看到的事实与收盘后才知道的资料分开。"""
from contextlib import closing
from datetime import datetime
import gc
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

import guanshi
import live_http
import market_feed
import quant_auto as qa
import quant_open
import research_history
import workbench_v2
from test_quant_auto import EtfScenarioFeed, QuantFakeFeed, _bot_ledger, _settled_etf_holdings, _weekdays


GOLD = 'sh.518880'
CSI300 = 'sh.510300'
CSI500 = 'sh.510500'
BOND = 'sh.511010'
STOCK = 'sh.600036'


class OpeningParity(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.research_path = root / 'research.sqlite3'
        self.db = self.enterContext(closing(guanshi.connect(root / 'parity.db')))
        qa.invalidate_quant_caches()
        self.addCleanup(qa.invalidate_quant_caches)

    def _assert_fill_parity(self, history, bot, through, *, credits_fen=None):
        """按真实成交顺序对账，逐笔从初始资金复算余额，同时检查开盘撮合留存的证据。"""
        fills = [t for t in reversed(history['recent_trades']) if t['trade_date'] <= through]
        orders = list(reversed(bot['orders']))
        self.assertEqual(len(fills), len(orders))
        self.assertEqual(history['initial_cash'], bot['initial_cash'])
        signals = {s['order_id']: s for s in bot['signals'] if s['status'] == 'filled'}
        evidence = {
            row['order_id']: json.loads(row['evidence_json'])
            for row in self.db.execute(
                "SELECT order_id, evidence_json FROM v2_quant_signals WHERE bot_id=? AND status='filled'",
                (bot['id'],),
            )
        }
        cash = round(bot['initial_cash'] * 100)
        credits = dict(credits_fen or {})
        for fill, order in zip(fills, orders, strict=True):
            for day in sorted(credits):
                if day <= order['trade_date']:
                    cash += credits.pop(day)
            for key in ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee'):
                self.assertEqual(fill[key], order[key], (order['id'], key))
            self.assertEqual(fill['price'], order['exec_price'])
            self.assertEqual(fill['pnl'], order['realized_pnl'])
            proof = evidence[order['id']]
            self.assertIsInstance(fill['budget_fen'], int)
            self.assertEqual(fill['budget_fen'], signals[order['id']]['budget_fen'])
            self.assertEqual(fill['budget_fen'], proof['budget_fen'])
            self.assertEqual(proof['cash_before_fen'], cash)
            sign = 1 if order['side'] == 'sell' else -1
            cash += sign * round(order['amount'] * 100) - round(order['fee'] * 100)
            self.assertEqual(proof['cash_after_fen'], cash)
            self.assertEqual(fill['cash_after_fen'], cash)
        self.assertEqual(round(bot['cash'] * 100), cash + sum(v for d, v in credits.items() if d <= through))
        return fills

    def compare_first_open(self, strategy, *, shock=False, opening_scale=1, params=None, initial=100000, expected_orders=None):
        previous, opening = QuantFakeFeed(), QuantFakeFeed(extra_day=True)
        previous.now_dt = datetime.fromisoformat('2026-11-16T20:30:00+08:00')
        opening.now_dt = datetime.fromisoformat('2026-11-17T09:35:00+08:00')
        # 用同一份 11-16 历史和同一组原始开盘生成两条输入。后续 38 日仅供回测观察。
        replay = QuantFakeFeed()
        replay.days += _weekdays('2026-11-17', 39)
        replay.trade_date = replay.days[-1]
        replay.now_dt = datetime.fromisoformat(replay.trade_date + 'T16:00:00+08:00')
        for code, bars in replay.bars_by_code.items():
            prior = previous.quotes[code]
            bars[-1].update(pe_ttm=prior['pe_dynamic'], pb=prior['pb'], roe=prior['roe'])
            quote = opening.quotes[code]
            digits = 3 if market_feed.is_etf_code(code) else 2
            px = round(quote['open'] * opening_scale, digits)
            lo, hi = market_feed.calc_price_limits(code, prior['price'], day=opening.trade_date)
            quote.update(open=px, prev_close=prior['price'], limit_down=lo, limit_up=hi)
            if shock:
                quote.update(high=px * 3, low=px / 2, price=px * 2, volume_lots=0)
            first = dict(date=opening.trade_date, previous_close=prior['price'], open=px, tradable=True,
                         price_basis='raw', high=quote['high'], low=quote['low'], close=quote['price'],
                         volume=quote['volume_lots'], turnover_rate=quote['turnover_rate'])
            bars.append(first)
            for day in replay.days[-38:]:
                bars.append(dict(first, date=day, open=px, close=px, previous_close=px, volume=500))
        qa.invalidate_quant_caches()
        payload = dict(strategy_id=strategy, initial_cash=initial)
        if params is not None:
            payload['params'] = params
        bot = qa.create_bot(self.db, payload, feed=previous)
        result = qa.sync_bot(self.db, bot['id'], feed=opening)
        self.assertEqual(result['benchmark_code'], 'sh.000300')
        want_orders = expected_orders if expected_orders is not None else (2 if strategy == 'etf_rotation' else 5)
        self.assertEqual(len(result['orders']), want_orders)
        history = qa.run_portfolio_backtest(self.db, strategy, params=result['params'], initial_cash=initial,
                                            lookback_days=40, slippage_bps=0, feed=replay)
        self.assertEqual(history['period_start'], previous.trade_date)
        self.assertEqual(history['benchmark_code'], 'sh.510300')
        self.assertEqual(history['slippage_bps'], 0)
        same_day = self._assert_fill_parity(history, result, opening.trade_date)
        for trade, order in zip(same_day, reversed(result['orders']), strict=True):
            self.assertEqual(trade['open_evidence'], 'raw')
            self.assertEqual(trade['open_price'], opening.quotes[order['code']]['open'])
        print(strategy, 'shock', shock, 'scale', opening_scale, json.dumps(same_day, ensure_ascii=False))
        return same_day

    def test_public_backtest_and_simulator_compare_like_for_like(self):
        # 20 万 / 50 万主流本金：adaptive_alpha 纯化后不再做微本金顺位递补，排名前 5 中买不起的
        # 高价龙头（贵州茅台）不再用后排标的凑席位，故成交数为 4 / 4。
        cases = (
            ('etf_rotation', None, 100000, 2),
            ('low_vol_value', None, 100000, 5),
            ('adaptive_alpha', {'market_filter': False}, 200000, 4),
            ('adaptive_alpha', {'market_filter': False}, 500000, 4),
        )
        for strategy, params, initial, want_orders in cases:
            with self.subTest(strategy=strategy, initial=initial):
                initial_fills = self.compare_first_open(
                    strategy, params=params, initial=initial, expected_orders=want_orders
                )
                self.assertEqual(
                    initial_fills,
                    self.compare_first_open(
                        strategy, shock=True, params=params, initial=initial, expected_orders=want_orders
                    ),
                )
                repriced = self.compare_first_open(
                    strategy, opening_scale=1.01, params=params, initial=initial, expected_orders=want_orders
                )
                self.assertNotEqual([t['amount'] for t in initial_fills], [t['amount'] for t in repriced])

    def test_adaptive_alpha_chandelier_trailing_exit_matches_backtest_to_the_cent(self):
        """adaptive_alpha 的 2.8×ATR 吊灯锁利在自动模拟舱与零滑点回测间保持逐笔分精度一致（20万/50万主流本金）。"""
        for initial in (200_000, 500_000):
            with self.subTest(initial=initial):
                qa.invalidate_quant_caches()
                self._assert_chandelier_trailing_exit_parity(initial)

    def _assert_chandelier_trailing_exit_parity(self, initial: int):
        base = QuantFakeFeed()
        days = _weekdays(base.trade_date, 45)
        params = {'market_filter': False, 'max_positions': 5, 'rebalance_days': 20}

        def _clone_feed_at(day_str: str, hms: str, bars_map: dict[str, list[dict]]) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.days = [b['date'] for b in bars_map[qa.BENCHMARK_CODE]]
            f.trade_date = day_str
            f.now_dt = datetime.fromisoformat(f'{day_str}T{hms}+08:00')
            f.bars_by_code = {c: [dict(b) for b in bs] for c, bs in bars_map.items()}
            for code, bs in f.bars_by_code.items():
                last = bs[-1]
                prev = bs[-2]
                lo, hi = market_feed.calc_price_limits(code, prev['close'], day=day_str)
                f.quotes[code].update(
                    trade_date=day_str,
                    quote_at=f'{day_str} {hms}',
                    open=last['open'],
                    high=last['high'],
                    low=last['low'],
                    price=last['close'],
                    prev_close=prev['close'],
                    limit_down=lo,
                    limit_up=hi,
                    volume_lots=last['volume'],
                    turnover_rate=last['turnover_rate'],
                    tradable=True,
                )
            return f

        # 第 0 天（base.trade_date）收盘建仓冻结信号；第 1 天开盘成交；第 2-3 天连涨 +7%/+7%（浮盈超 +12% 创高点）；第 4-5 天回撤触发 2.8×ATR 吊灯锁利；第 6 天开盘锁利成交。
        bars_t0 = {c: [dict(b) for b in bs] for c, bs in base.bars_by_code.items()}
        for c, bs in bars_t0.items():
            q0 = base.quotes[c]
            bs[-1].update(pe_ttm=q0['pe_dynamic'], pb=q0['pb'], roe=q0['roe'])

        day1, day2, day3, day4, day5, day6 = days[1], days[2], days[3], days[4], days[5], days[6]
        feed_t0 = _clone_feed_at(base.trade_date, '20:30:00', bars_t0)
        bot = qa.create_bot(self.db, dict(strategy_id='adaptive_alpha', params=params, initial_cash=initial), feed=feed_t0)
        target_code = bot['pending_signals'][0]['code']

        bars_seq = {c: [dict(b) for b in bs] for c, bs in bars_t0.items()}

        def _append_day(day_str: str, scale_target: float, scale_other: float = 1.0):
            for c, bs in bars_seq.items():
                prev_c = bs[-1]['close']
                digits = 3 if market_feed.is_etf_code(c) else 2
                sc = scale_target if c == target_code else scale_other
                op = round(prev_c, digits)
                cl = round(prev_c * sc, digits)
                hi = round(max(op, cl) * 1.005, digits)
                lo = round(min(op, cl) * 0.995, digits)
                bs.append(dict(
                    date=day_str, open=op, high=hi, low=lo, close=cl,
                    previous_close=prev_c, volume=150_000.0, amount=cl * 150_000.0 * 100.0,
                    turnover_rate=1.6, tradable=True, price_basis='raw',
                    pe_ttm=base.quotes[c]['pe_dynamic'], pb=base.quotes[c]['pb'], roe=base.quotes[c]['roe'],
                ))

        _append_day(day1, 1.01)
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day1, '15:30:00', bars_seq))

        _append_day(day2, 1.07)
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day2, '15:30:00', bars_seq))

        _append_day(day3, 1.07)
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day3, '15:30:00', bars_seq))

        _append_day(day4, 0.91)
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day4, '15:30:00', bars_seq))

        _append_day(day5, 0.94)
        after_t5 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day5, '15:30:00', bars_seq))
        sell_sigs = [s for s in after_t5['pending_signals'] if s['code'] == target_code and s['side'] == 'sell']
        self.assertEqual(len(sell_sigs), 1)
        self.assertIn('移动锁利', sell_sigs[0]['reason'])

        _append_day(day6, 1.00)
        after_t6 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day6, '09:35:00', bars_seq))

        # 构造相同前 6 天 + 后续平盘观测日用于回测同口径核对
        for extra_d in days[7:]:
            _append_day(extra_d, 1.00)
        replay_feed = _clone_feed_at(days[-1], '16:00:00', bars_seq)
        qa.invalidate_quant_caches()
        bt = qa.run_portfolio_backtest(
            self.db, 'adaptive_alpha', params=after_t6['params'],
            initial_cash=initial, lookback_days=len(days), slippage_bps=0, feed=replay_feed,
        )
        bt_sells = [t for t in bt['recent_trades'] if t['trade_date'] == day6 and t['side'] == 'sell']
        bot_sells = [o for o in after_t6['orders'] if o['trade_date'] == day6 and o['side'] == 'sell']
        self.assertEqual(len(bt_sells), 1)
        self.assertEqual(len(bot_sells), 1)
        self.assertIn('移动锁利', bt_sells[0]['reason'])
        self._assert_fill_parity(bt, after_t6, day6)

    def test_adaptive_alpha_default_market_filter_parity_on_long_history_and_60pct_regime(self):
        """阻塞问题 1B 回归：>180 日行情下使用默认 market_filter=True，回测与 open-v2 在 100%/60%/0% 敞口下均保持 RSRS 与成交分精度一致（含 shock/scale 检验，20万/50万主流本金）。"""
        # 选用 2026-02-23 起 190 个工作日，避开国庆法定休市日，末日落在 2026-11-13（正常 A 股交易日），总回测序列 229 日 > 160
        base_days = _weekdays('2026-02-23', 190)
        future_days = _weekdays(base_days[-1], 40)[1:]

        def _make_long_feed(day_list: list[str], bench_tail_mode: str) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.days = list(day_list)
            f.trade_date = day_list[-1]
            f.now_dt = datetime.fromisoformat(f'{f.trade_date}T20:30:00+08:00')
            new_bars: dict[str, list[dict]] = {}
            for code, old_bars in f.bars_by_code.items():
                is_etf = market_feed.is_etf_code(code)
                digits = 3 if is_etf else 2
                q_meta = f.quotes[code]
                price = old_bars[0]['close']
                rows: list[dict] = []
                for idx, d in enumerate(day_list):
                    prev = price
                    if code == qa.BENCHMARK_CODE:
                        if idx < 155:
                            ret = 0.0004 + (0.004 if idx % 3 != 0 else -0.0025)
                            hi_m, lo_m = 1.010 + (0.003 if idx % 4 == 0 else 0.0), 0.990
                        elif bench_tail_mode == 'bull':
                            # 末段多头抬升且上影斜率扩大，确保 RSRS > 0 且站上 MA20 -> 100% 满额敞口
                            ret = 0.0045
                            step_k = max(0, idx - 170)
                            hi_m, lo_m = 1.012 + step_k * 0.0012, 0.995
                        elif bench_tail_mode == 'bear':
                            # 末段弱势下探且下影逐步走弱，令 RSRS < -0.70 -> 0% 尾部熔断空仓
                            ret = -0.0038
                            step_k = max(0, idx - 172)
                            hi_m, lo_m = 1.007, 0.990 - step_k * 0.0003
                        else:
                            # 末段跌破 MA60*0.95 与 MA20 且 -0.70 <= RSRS < -0.35 -> 60% 深度弱势震荡控仓
                            ret = -0.0038
                            step_k = max(0, idx - 172)
                            hi_m, lo_m = 1.007, 0.990 - step_k * 0.00003
                    else:
                        ret = 0.0012 + (0.003 if idx % 4 != 2 else -0.002)
                        hi_m, lo_m = 1.012, 0.988
                    op = round(max(1.0, prev * (1.0 + ret * 0.3)), digits)
                    cl = round(max(1.0, prev * (1.0 + ret)), digits)
                    hi = round(max(op, cl) * hi_m, digits)
                    lo = round(min(op, cl) * lo_m, digits)
                    rows.append(dict(
                        date=d, open=op, high=hi, low=lo, close=cl,
                        previous_close=prev, volume=180_000.0, amount=round(cl * 180_000.0 * 100.0, 2),
                        turnover_rate=1.6, tradable=True, price_basis='raw',
                        pe_ttm=q_meta['pe_dynamic'], pb=q_meta['pb'], roe=q_meta['roe'],
                    ))
                    price = cl
                new_bars[code] = rows
                last, prev = rows[-1], rows[-2]
                lim_lo, lim_hi = market_feed.calc_price_limits(code, prev['close'], day=f.trade_date)
                f.quotes[code].update(
                    trade_date=f.trade_date, quote_at=f'{f.trade_date} 15:00:00',
                    open=last['open'], high=last['high'], low=last['low'], price=last['close'],
                    prev_close=prev['close'], limit_down=lim_lo, limit_up=lim_hi,
                    volume_lots=last['volume'], turnover_rate=last['turnover_rate'], tradable=True,
                )
            f.bars_by_code = new_bars
            f.pool_rows = [f.quotes[c] for c in f.quotes if not market_feed.is_etf_code(c)]
            return f

        def _run_one(mode: str, want_scale: float, init_cash: int, *, shock: bool = False, opening_scale: float = 1.0):
            qa.invalidate_quant_caches()
            prev = _make_long_feed(base_days, mode)
            p_check = qa._load_live_stock_panel(prev, 'hs300')
            self.assertEqual(
                qa._regime_exposure_scale(p_check, len(p_check.dates) - 1, 'adaptive_alpha', qa.normalize_strategy_params('adaptive_alpha')),
                want_scale,
            )
            opening = _make_long_feed(base_days + [future_days[0]], mode)
            opening.now_dt = datetime.fromisoformat(f'{future_days[0]}T09:35:00+08:00')
            for c, q in opening.quotes.items():
                digits = 3 if market_feed.is_etf_code(c) else 2
                px = round(q['open'] * opening_scale, digits)
                lo, hi = market_feed.calc_price_limits(c, prev.quotes[c]['price'], day=future_days[0])
                q.update(open=px, prev_close=prev.quotes[c]['price'], limit_down=lo, limit_up=hi,
                         quote_at=f'{future_days[0]} 09:35:00')
                if shock:
                    q.update(high=px * 3, low=px / 2, price=px * 2, volume_lots=0)

            replay = _make_long_feed(base_days, mode)
            replay.days = base_days + future_days
            replay.trade_date = replay.days[-1]
            replay.now_dt = datetime.fromisoformat(f'{replay.trade_date}T16:00:00+08:00')
            for c, bars in replay.bars_by_code.items():
                q_op = opening.quotes[c]
                first = dict(
                    date=future_days[0], previous_close=prev.quotes[c]['price'], open=q_op['open'],
                    tradable=True, price_basis='raw', high=q_op['high'], low=q_op['low'], close=q_op['price'],
                    volume=q_op['volume_lots'], turnover_rate=q_op['turnover_rate'],
                    pe_ttm=prev.quotes[c]['pe_dynamic'], pb=prev.quotes[c]['pb'], roe=prev.quotes[c]['roe'],
                )
                bars.append(first)
                for d_extra in future_days[1:]:
                    bars.append(dict(first, date=d_extra, open=q_op['open'], close=q_op['open'], previous_close=q_op['open'], volume=500.0))

            # 严格使用默认参数（market_filter=True）
            bot = qa.create_bot(self.db, dict(strategy_id='adaptive_alpha', initial_cash=init_cash), feed=prev)
            self.assertTrue(bot['params']['market_filter'])
            res = qa.sync_bot(self.db, bot['id'], feed=opening)
            if want_scale == 0.0:
                # 0% 敞口：收盘不得冻结任何买入信号，开盘也不得有成交。
                self.assertEqual(res['orders'], [])
                self.assertEqual([s for s in res['signals'] if s['side'] == 'buy'], [])
            else:
                self.assertGreater(len(res['orders']), 0)

            qa.invalidate_quant_caches()
            bt = qa.run_portfolio_backtest(
                self.db, 'adaptive_alpha', params=res['params'], initial_cash=init_cash,
                lookback_days=len(future_days) + 1, slippage_bps=0, feed=replay,
            )
            same_day = self._assert_fill_parity(bt, res, future_days[0])
            # 释放活跃策略舱名额，避免同一用例内超过 12 个上限。
            qa.delete_bot(self.db, bot['id'], feed=opening)
            return same_day

        for mode, want_scale, init_cash in (
            ('bull', 1.0, 200_000),
            ('range60', 0.60, 200_000),
            ('bull', 1.0, 500_000),
            ('range60', 0.60, 500_000),
            ('bear', 0.0, 200_000),
            ('bear', 0.0, 500_000),
        ):
            with self.subTest(mode=mode, initial=init_cash):
                base_fills = _run_one(mode, want_scale, init_cash)
                self.assertEqual(base_fills, _run_one(mode, want_scale, init_cash, shock=True))
                repriced = _run_one(mode, want_scale, init_cash, opening_scale=1.01)
                if want_scale > 0.0:
                    self.assertNotEqual([t['amount'] for t in base_fills], [t['amount'] for t in repriced])
                else:
                    self.assertEqual(base_fills, [])
                    self.assertEqual(repriced, [])

    def test_adaptive_alpha_fee_inclusive_cost_boundary_parity_for_chandelier_and_stoploss(self):
        """阻塞问题 1A 回归：20万/50万主流本金下按实际成交含买费单位成本动态取 tick 边界（+12% 吊灯激活线与 -9.5% 硬止损线），open-v2 与零滑点回测逐笔 100% 一致。"""
        base = QuantFakeFeed()
        days = _weekdays(base.trade_date, 48)
        params = {'market_filter': False, 'max_positions': 5, 'rebalance_days': 25, 'stop_loss_pct': 9.5}

        def _clone_feed_at(day_str: str, hms: str, bars_map: dict[str, list[dict]]) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.days = [b['date'] for b in bars_map[qa.BENCHMARK_CODE]]
            f.trade_date = day_str
            f.now_dt = datetime.fromisoformat(f'{day_str}T{hms}+08:00')
            f.bars_by_code = {c: [dict(b) for b in bs] for c, bs in bars_map.items()}
            for code, bs in f.bars_by_code.items():
                last, prev = bs[-1], bs[-2]
                lo, hi = market_feed.calc_price_limits(code, prev['close'], day=day_str)
                f.quotes[code].update(
                    trade_date=day_str, quote_at=f'{day_str} {hms}',
                    open=last['open'], high=last['high'], low=last['low'], price=last['close'],
                    prev_close=prev['close'], limit_down=lo, limit_up=hi,
                    volume_lots=last['volume'], turnover_rate=last['turnover_rate'], tradable=True,
                )
            return f

        # 按实际成交后的含买费单位成本 avg_cost 动态取分价位边界（A 股 10% 涨跌停约束内分两日推升至 +12% 激活线）：
        # 1) below：d3 收盘取严格低于 avg_cost*1.12 的最高分价 -> 不得激活吊灯，d4 回撤也不得卖出；
        # 2) above：d3 收盘取不低于 avg_cost*1.12 的最低分价 -> 激活吊灯，d4 回撤触发 2.8×ATR 移动锁利卖出；
        # 3) stop：d4 收盘取不高于 avg_cost*0.905 的最高分价 -> 触发 9.5% 硬止损卖出。
        for initial in (200_000, 500_000):
            for label in ('below_fee_chandelier', 'above_fee_chandelier', 'fee_inclusive_stoploss'):
                with self.subTest(initial=initial, scenario=label):
                    qa.invalidate_quant_caches()
                    bars_t0 = {c: [dict(b) for b in bs] for c, bs in base.bars_by_code.items()}
                    for c, bs in bars_t0.items():
                        q0 = base.quotes[c]
                        bs[-1].update(pe_ttm=q0['pe_dynamic'], pb=q0['pb'], roe=q0['roe'])

                    feed_t0 = _clone_feed_at(base.trade_date, '20:30:00', bars_t0)
                    bot = qa.create_bot(self.db, dict(strategy_id='adaptive_alpha', params=params, initial_cash=initial), feed=feed_t0)
                    target_code = bot['pending_signals'][0]['code']
                    self.assertEqual(target_code, 'sh.600036')

                    bars_seq = {c: [dict(b) for b in bs] for c, bs in bars_t0.items()}

                    def _push_day(day_str: str, target_open: float | None = None, target_close: float | None = None):
                        for c, bs in bars_seq.items():
                            prev_c = bs[-1]['close']
                            digits = 3 if market_feed.is_etf_code(c) else 2
                            if c == target_code and target_open is not None and target_close is not None:
                                op, cl = round(target_open, digits), round(target_close, digits)
                            else:
                                op, cl = round(prev_c, digits), round(prev_c, digits)
                            hi = round(max(op, cl) * 1.002, digits)
                            lo = round(min(op, cl) * 0.998, digits)
                            bs.append(dict(
                                date=day_str, open=op, high=hi, low=lo, close=cl,
                                previous_close=prev_c, volume=150_000.0, amount=round(cl * 150_000.0 * 100.0, 2),
                                turnover_rate=1.6, tradable=True, price_basis='raw',
                                pe_ttm=base.quotes[c]['pe_dynamic'], pb=base.quotes[c]['pb'], roe=base.quotes[c]['roe'],
                            ))

                    entry_px = round(bars_t0[target_code][-1]['close'], 2)
                    _push_day(days[1], entry_px, entry_px)
                    qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(days[1], '15:30:00', bars_seq))
                    pos_row = self.db.execute(
                        'SELECT avg_cost FROM v2_quant_positions WHERE bot_id=? AND code=?',
                        (bot['id'], target_code),
                    ).fetchone()
                    self.assertIsNotNone(pos_row)
                    avg_cost = float(pos_row[0])
                    line = avg_cost * 1.12
                    stop_line = avg_cost * 0.905
                    below = math.floor(line * 100) / 100.0
                    while below >= line:
                        below = round(below - 0.01, 2)
                    above = math.ceil(line * 100) / 100.0
                    while above < line:
                        above = round(above + 0.01, 2)
                    stop_px = math.floor(stop_line * 100) / 100.0
                    while stop_px > stop_line:
                        stop_px = round(stop_px - 0.01, 2)
                    mid_up = round(avg_cost * 1.07, 2)
                    pullback_px = round(avg_cost * 0.96, 2)
                    if label == 'below_fee_chandelier':
                        d2_close, d3_close, d4_close, expect_sell, reason_kw = mid_up, below, pullback_px, False, ''
                        self.assertLess(d3_close, line)
                        self.assertGreater(d4_close, stop_line)
                    elif label == 'above_fee_chandelier':
                        d2_close, d3_close, d4_close, expect_sell, reason_kw = mid_up, above, pullback_px, True, '移动锁利'
                        self.assertGreaterEqual(d3_close, line)
                        self.assertGreater(d4_close, stop_line)
                    else:
                        d2_close, d3_close, d4_close, expect_sell, reason_kw = entry_px, round(avg_cost * 0.96, 2), stop_px, True, '硬止损'
                        self.assertLess(d3_close, line)
                        self.assertLessEqual(d4_close, stop_line)

                    _push_day(days[2], entry_px, d2_close)
                    qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(days[2], '15:30:00', bars_seq))
                    _push_day(days[3], d2_close, d3_close)
                    qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(days[3], '15:30:00', bars_seq))
                    _push_day(days[4], d3_close, d4_close)
                    qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(days[4], '15:30:00', bars_seq))
                    _push_day(days[5], d4_close, d4_close)
                    after_d5 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(days[5], '09:35:00', bars_seq))

                    for extra_d in days[6:]:
                        _push_day(extra_d)
                    replay_feed = _clone_feed_at(days[-1], '16:00:00', bars_seq)
                    qa.invalidate_quant_caches()
                    bt = qa.run_portfolio_backtest(
                        self.db, 'adaptive_alpha', params=after_d5['params'],
                        initial_cash=initial, lookback_days=len(days), slippage_bps=0, feed=replay_feed,
                    )
                    bot_sells = [o for o in after_d5['orders'] if o['trade_date'] == days[5] and o['side'] == 'sell']
                    bt_sells = [t for t in bt['recent_trades'] if t['trade_date'] == days[5] and t['side'] == 'sell']

                    if not expect_sell:
                        self.assertEqual(bot_sells, [])
                        self.assertEqual(bt_sells, [])
                    else:
                        self.assertEqual(len(bot_sells), 1)
                        self.assertEqual(len(bt_sells), 1)
                        self.assertIn(reason_kw, bot_sells[0]['reason'])
                        self.assertIn(reason_kw, bt_sells[0]['reason'])
                    self._assert_fill_parity(bt, after_d5, days[5])

    def test_rotation_uses_held_opening_values_and_does_not_borrow_close(self):
        prior = QuantFakeFeed()
        day_two = QuantFakeFeed(extra_day=True)
        days = _weekdays(prior.trade_date, 40)
        for code, q in day_two.quotes.items():
            yesterday = prior.quotes[code]['price']
            # 刻意保持黄金 ETF 在 MA60 上方，温和压低红利 ETF 并小幅拉升中证500，构造保留一仓、等换一仓且不触发高波国债余仓的场景。
            closing = round(yesterday * {'sh.510880': 0.94, 'sh.510300': 0.96, 'sh.510500': 1.04, 'sh.518880': 1.02}.get(code, 1), 3)
            q.update(price=closing, prev_close=yesterday, tradable=True)
            day_two.bars_by_code[code] = prior.bars_by_code[code] + [dict(
                day_two.bars_by_code[code][-1], close=closing, previous_close=yesterday,
                price_basis='raw', tradable=True)]
        args = dict(strategy_id='etf_rotation', params=dict(rebalance_days=1), initial_cash=100000)
        for missing in (False, True):
            with self.subTest(missing=missing):
                qa.invalidate_quant_caches()
                bot = qa.create_bot(self.db, args, feed=prior)
                after_buy = qa.sync_bot(self.db, bot['id'], feed=day_two)
                self.assertEqual({(s['code'], s['side']) for s in after_buy['pending_signals']},
                                 {('sh.510880', 'sell'), ('sh.510500', 'buy')})
                later = QuantFakeFeed()
                later.trade_date = days[2]
                later.now_dt = datetime.fromisoformat(days[2] + 'T10:00:00+08:00')
                history = QuantFakeFeed()
                for code, q in later.quotes.items():
                    prev = day_two.quotes[code]['price']
                    price = round(prev * (1.03 if code == 'sh.518880' else 1), 3)
                    op = None if missing and code == 'sh.518880' else price
                    low, high = market_feed.calc_price_limits(code, prev, day=days[2])
                    q.update(quote_at=days[2] + ' 09:30:00', trade_date=days[2], open=op, prev_close=prev,
                             limit_up=high, limit_down=low, price=price * 3, high=price * 5, low=0.01)
                    bars = list(day_two.bars_by_code[code])
                    for date in days[2:]:
                        bars.append(dict(date=date, open=op, high=price * 5, low=0.01, close=price * 3,
                                         volume=12345, tradable=True, price_basis='raw', previous_close=prev))
                    history.bars_by_code[code] = bars
                observed = qa.sync_bot(self.db, bot['id'], feed=later)
                backtest = qa.run_portfolio_backtest(self.db, **args, slippage_bps=0, lookback_days=40, feed=history)
                fills = [t for t in reversed(backtest['recent_trades']) if t['trade_date'] == days[2]]
                trades = [o for o in reversed(observed['orders']) if o['trade_date'] == days[2]]
                self.assertEqual([o['side'] for o in trades], [] if missing else ['sell', 'buy'])
                self._assert_fill_parity(backtest, observed, days[2])
                print('rotation missing', missing, json.dumps(fills, ensure_ascii=False))

    def test_etf_rotation_vol_cap_safe_haven_third_slot_matches_backtest_to_the_cent(self):
        """高波风险 ETF 触发目标波动率控仓时，2 只风险仓 + 国债避险第 3 仓须与零滑点回测逐笔按分一致。"""
        prior = QuantFakeFeed()
        opening = QuantFakeFeed(extra_day=True)
        replay = QuantFakeFeed()
        days = _weekdays(prior.trade_date, 40)
        # 给所有风险 ETF 注入交替 ±2.5% 波动且整体向上（确保年化波动率明显高于 15%，触发国债余仓避险）。
        for code in ('sh.518880', 'sh.510880', 'sh.510300', 'sh.510500', 'sz.159915'):
            bars = [dict(b) for b in prior.bars_by_code[code]]
            base_tail = bars[-30:]
            start_px = base_tail[0]['close']
            for i, b in enumerate(base_tail):
                if i == 0:
                    continue
                swing = 1.028 if (i % 2 == 1) else 0.976
                prev_c = base_tail[i - 1]['close']
                new_c = round(prev_c * swing * 1.001, 3)
                b.update(open=round(prev_c, 3), high=round(max(prev_c, new_c) * 1.005, 3),
                         low=round(min(prev_c, new_c) * 0.995, 3), close=new_c, previous_close=prev_c)
            last_c = base_tail[-1]['close']
            prev_c = base_tail[-2]['close']
            prior.bars_by_code[code] = bars
            prior.quotes[code].update(price=last_c, prev_close=prev_c, tradable=True)
        opening.trade_date = days[1]
        opening.now_dt = datetime.fromisoformat(days[1] + 'T10:00:00+08:00')
        for code, _name, _role in qa.CORE_ETFS:
            prev_c = prior.quotes[code]['price']
            op_px = round(prev_c * 1.002, 3)
            low, high = market_feed.calc_price_limits(code, prev_c, day=days[1])
            opening.quotes[code].update(
                quote_at=days[1] + ' 09:30:00', trade_date=days[1], open=op_px, prev_close=prev_c,
                price=op_px, high=op_px, low=op_px, limit_up=high, limit_down=low, tradable=True,
            )
            rbars = [dict(b) for b in prior.bars_by_code[code]]
            for d in days[1:]:
                rbars.append(dict(rbars[-1], date=d, open=op_px, high=op_px, low=op_px, close=op_px,
                                  previous_close=prev_c, volume=10000, tradable=True, price_basis='raw'))
            replay.bars_by_code[code] = rbars

        qa.invalidate_quant_caches()
        args = dict(strategy_id='etf_rotation', params=dict(max_positions=2, rebalance_days=20), initial_cash=500_000.0)
        bot = qa.create_bot(self.db, args, feed=prior)
        pending_codes = {s['code'] for s in bot['pending_signals'] if s['side'] == 'buy'}
        self.assertEqual(len(pending_codes), 3, f'预期 2 风险 + 1 国债，实际={pending_codes}')
        self.assertIn(qa.SAFE_HAVEN_ETF, pending_codes)

        synced = qa.sync_bot(self.db, bot['id'], feed=opening)
        self.assertEqual(len(synced['orders']), 3)
        self.assertIn(qa.SAFE_HAVEN_ETF, {o['code'] for o in synced['orders']})

        bt = qa.run_portfolio_backtest(self.db, **args, slippage_bps=0, lookback_days=40, feed=replay)
        fills = [t for t in reversed(bt['recent_trades']) if t['trade_date'] == days[1]]
        orders = [o for o in reversed(synced['orders']) if o['trade_date'] == days[1]]
        self.assertEqual(len(fills), 3)
        self.assertEqual(len(orders), 3)
        self.assertIn(qa.SAFE_HAVEN_ETF, {f['code'] for f in fills})
        self._assert_fill_parity(bt, synced, days[1])
        # 同时验证 current_signals 不再被 max_positions=2 截断：截止到高波信号日（days[0]）应返回全部 3 条。
        bt_at_sig = qa.run_portfolio_backtest(self.db, **args, slippage_bps=0, lookback_days=40, end_date=days[0], feed=replay)
        self.assertEqual(len(bt_at_sig['current_signals']), 3)
        self.assertIn(qa.SAFE_HAVEN_ETF, {s['code'] for s in bt_at_sig['current_signals']})

    def test_default_slippage_and_chart_limitations_are_disclosed(self):
        feed = QuantFakeFeed()
        for bars in feed.bars_by_code.values():
            for row in bars:
                row['price_basis'] = 'qfq'
        result = qa.run_portfolio_backtest(self.db, 'etf_rotation', feed=feed)
        self.assertTrue(result['recent_trades'])
        self.assertEqual({row['open_evidence'] for row in result['recent_trades']}, {'adjusted_chart'})
        self.assertEqual(result['slippage_bps'], 5)
        no_slip = qa.run_portfolio_backtest(self.db, 'etf_rotation', feed=feed, slippage_bps=0)
        self.assertNotEqual(result['final_equity'], no_slip['final_equity'])
        with self.assertRaises(ValueError):
            qa.run_portfolio_backtest(self.db, 'etf_rotation', feed=feed, slippage_bps=-1)

    def test_open_status_is_independent_of_volume_close_or_later_extremes(self):
        day = '2026-06-17'  # 7 月 6 日前主板 ST 的涨跌幅限制为 5%。
        code = 'sh.600036'

        def observe(side, **changes):
            bar = dict(date=day, open=101, high=110, low=92, close=102, volume=100,
                       previous_close=100, price_basis='raw', tradable=True)
            bars = [dict(bar, date='2026-06-16', close=100), {**bar, **changes}]
            panel = qa._build_panel_from_charts({code: ('样本', bars, {})}, bench_code=code, data_source='history')
            return qa._can_fill_at_open(panel.series[code], 1, day, side)[0]

        self.assertTrue(observe('buy'))
        self.assertTrue(observe('buy', volume=0, low=0, high=500, close=None))
        self.assertFalse(observe('buy', tradable=False))
        self.assertFalse(observe('buy', open_tradable=False, tradable=True))
        self.assertFalse(observe('buy', open_tradable=None, tradable=True))
        self.assertTrue(observe('buy', open_tradable=True, tradable=False))
        self.assertFalse(observe('buy', open=None))
        self.assertFalse(observe('buy', open=0))
        self.assertFalse(observe('buy', open=110))
        self.assertTrue(observe('sell', open=110))
        self.assertTrue(observe('buy', open=90))
        self.assertFalse(observe('sell', open=90))
        self.assertFalse(observe('buy', open=105, is_st=True))
        self.assertFalse(observe('buy', open=55, previous_close=50))

    def test_risk_off_day_does_not_advance_rebalance_schedule(self):
        """大盘处于 risk_off 时不得消耗定期调仓周期，恢复 risk_on 后 open-v2 应与零滑点回测同步建仓。"""
        qa.invalidate_quant_caches()
        base = QuantFakeFeed()
        days = _weekdays(base.trade_date, 10)
        d0, d1, d2 = base.trade_date, days[1], days[2]
        params = {'market_filter': True, 'max_positions': 4, 'rebalance_days': 10, 'stop_loss_pct': 9.5}

        def _make_bars_with_bench(bench_closes: list[float], extra_days: list[str]) -> dict[str, list[dict]]:
            bars_map = {c: [dict(b) for b in bs] for c, bs in base.bars_by_code.items()}
            # 基准先在 d0 跌破 MA60（触发 steady_momentum 的 risk_off），d1 重返 MA60 之上恢复 risk_on
            for idx, (day_str, b_cl) in enumerate(zip([d0, *extra_days], bench_closes)):
                for c, bs in bars_map.items():
                    if idx == 0:
                        if c == qa.BENCHMARK_CODE:
                            bs[-1]['close'] = b_cl
                            bs[-1]['open'] = b_cl
                            bs[-1]['high'] = round(b_cl * 1.005, 3)
                            bs[-1]['low'] = round(b_cl * 0.995, 3)
                        continue
                    prev_c = bs[-1]['close']
                    digits = 3 if market_feed.is_etf_code(c) else 2
                    cl = round(b_cl if c == qa.BENCHMARK_CODE else prev_c, digits)
                    op = cl
                    bs.append(dict(
                        date=day_str, open=op, high=round(cl * 1.005, digits), low=round(cl * 0.995, digits),
                        close=cl, previous_close=prev_c, volume=150_000.0,
                        amount=round(cl * 150_000.0 * 100.0, 2), turnover_rate=1.5,
                        tradable=True, price_basis='raw',
                        pe_ttm=base.quotes[c]['pe_dynamic'], pb=base.quotes[c]['pb'], roe=base.quotes[c]['roe'],
                    ))
            return bars_map

        def _feed_at(day_str: str, hms: str, bars_map: dict[str, list[dict]]) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.days = [b['date'] for b in bars_map[qa.BENCHMARK_CODE]]
            f.trade_date = day_str
            f.now_dt = datetime.fromisoformat(f'{day_str}T{hms}+08:00')
            f.bars_by_code = {c: [dict(b) for b in bs] for c, bs in bars_map.items()}
            for c, bs in f.bars_by_code.items():
                last, prev = bs[-1], bs[-2]
                lo, hi = market_feed.calc_price_limits(c, prev['close'], day=day_str)
                f.quotes[c].update(
                    trade_date=day_str, quote_at=f'{day_str} {hms}',
                    open=last['open'], high=last['high'], low=last['low'], price=last['close'],
                    prev_close=prev['close'], limit_down=lo, limit_up=hi,
                    volume_lots=last['volume'], turnover_rate=last['turnover_rate'], tradable=True,
                )
            return f

        bench_tail = [b['close'] for b in base.bars_by_code[qa.BENCHMARK_CODE][-60:]]
        ma60_ref = sum(bench_tail) / len(bench_tail)
        # d0 基准收于 MA60 下方 15%（稳态触发 risk_off），d1 收于 MA60 上方 15%（恢复 risk_on），d2 正常开盘成交
        low_b = round(ma60_ref * 0.85, 3)
        high_b = round(ma60_ref * 1.15, 3)

        bars_d0 = _make_bars_with_bench([low_b], [])
        bars_d1 = _make_bars_with_bench([low_b, high_b], [d1])
        bars_d2 = _make_bars_with_bench([low_b, high_b, high_b], [d1, d2])

        def _regime_seq(panel, t, strategy_id, _params, *, prev_regime='risk_on'):
            if panel.dates[t] <= d0:
                return 'risk_off', '大盘风控避险（测试）'
            return 'risk_on', '沪深300位于MA60之上（风控放行）'

        with mock.patch.object(qa, '_evaluate_regime_at', side_effect=_regime_seq):
            # 先在 d0 收盘后创建自动模拟舱（当日处于 risk_off，无待执行买单）
            bot = qa.create_bot(
                self.db,
                dict(strategy_id='steady_momentum', params=params, initial_cash=500_000),
                feed=_feed_at(d0, '20:30:00', bars_d0),
            )
            self.assertEqual(bot['regime_state'], 'risk_off')
            self.assertEqual(bot['pending_signals'], [])
            rebal_d0 = self.db.execute(
                'SELECT last_rebalance_date FROM v2_quant_bots WHERE id=?', (bot['id'],)
            ).fetchone()[0]
            self.assertIsNone(rebal_d0)

            # d1 收盘大盘转强（risk_on），距离 d0 仅 1 个交易日（远小于 rebalance_days=10）
            bot_d1 = qa.sync_bot(self.db, bot['id'], feed=_feed_at(d1, '15:30:00', bars_d1))
            self.assertEqual(bot_d1['regime_state'], 'risk_on')
            self.assertGreater(len(bot_d1['pending_signals']), 0)
            rebal_d1 = self.db.execute(
                'SELECT last_rebalance_date FROM v2_quant_bots WHERE id=?', (bot['id'],)
            ).fetchone()[0]
            self.assertEqual(rebal_d1, d1)

            # d2 开盘执行并核对与零滑点回测完全一致
            bot_d2 = qa.sync_bot(self.db, bot['id'], feed=_feed_at(d2, '09:35:00', bars_d2))
            bt = qa.run_portfolio_backtest(
                self.db,
                'steady_momentum',
                params=params,
                initial_cash=500_000,
                slippage_bps=0,
                lookback_days=40,
                feed=_feed_at(d2, '15:30:00', bars_d2),
            )
        bt_fills = [t for t in reversed(bt['recent_trades']) if t['trade_date'] == d2]
        bot_fills = [o for o in reversed(bot_d2['orders']) if o['trade_date'] == d2]
        self.assertGreater(len(bt_fills), 0)
        self.assertEqual(len(bot_fills), len(bt_fills))
        self.assertEqual([t['code'] for t in bt_fills], [o['code'] for o in bot_fills])
        self._assert_fill_parity(bt, bot_d2, d2)

    def test_industry_exposure_cap_backtest_and_open_v2_cent_parity(self):
        """单行业集中度上限（GroupExposure）：按比例压缩超限行业、保留现金、未分类不归并、无静态行业前视泄漏，且回测与 open-v2 分文一致。"""
        qa.invalidate_quant_caches()

        # 1. 纯数学单元测试：超限行业按比例缩放，留现不递补；未分类标的互不归并
        ind_map = {
            'sh.600001': '半导体',
            'sh.600002': '半导体',
            'sh.600003': '半导体',
            'sh.600004': '未分类',
            'sh.600005': '—',
        }
        scaled = qa._apply_industry_exposure_cap(
            [
                ('sh.600001', 0.25),
                ('sh.600002', 0.25),
                ('sh.600003', 0.25),
                ('sh.600004', 0.20),
                ('sh.600005', 0.20),
            ],
            industry_cap=0.45,
            kept_weights_by_industry={},
            industry_of=lambda c: ind_map.get(c),
        )
        clipped = {c for c, _, was_clipped in scaled if was_clipped}
        self.assertEqual(clipped, {'sh.600001', 'sh.600002', 'sh.600003'})
        w_map = {c: w for c, w, _ in scaled}
        for c in ('sh.600001', 'sh.600002', 'sh.600003'):
            self.assertAlmostEqual(w_map[c], 0.15, places=8)
        self.assertAlmostEqual(w_map['sh.600004'], 0.20, places=8)
        self.assertAlmostEqual(w_map['sh.600005'], 0.20, places=8)

        # 既有持仓占满 45% 时，同行业新买目标压缩为 0
        scaled_full = qa._apply_industry_exposure_cap(
            [('sh.600002', 0.25)],
            industry_cap=0.45,
            kept_weights_by_industry={'半导体': 0.45},
            industry_of=lambda c: ind_map.get(c),
        )
        self.assertEqual(scaled_full, [('sh.600002', 0.0, True)])

        # 2. 零前视偏差：静态 meta['industry'] 只能落到最后一天，绝不回填历史交易日
        base = QuantFakeFeed()
        charts_meta_only = {
            c: (
                base.quotes[c]['name'],
                [dict(b) for b in bars],
                {'industry': '科技'},
            )
            for c, bars in base.bars_by_code.items()
        }
        panel_meta = qa._build_panel_from_charts(charts_meta_only, bench_code=qa.BENCHMARK_CODE, data_source='unit_meta')
        sample_stock = next(c for c in panel_meta.series if c != qa.BENCHMARK_CODE)
        ind_arr = panel_meta.series[sample_stock].industry
        self.assertIsNotNone(ind_arr)
        self.assertTrue(all(x is None for x in ind_arr[:-1]))
        self.assertEqual(ind_arr[-1], '科技')

        # 3. 端到端回测 vs open-v2 分文一致（所有候选同属「核心资产」，设单行业上限 45%）
        d0 = base.trade_date
        d1 = _weekdays(d0, 2)[1]

        def _make_ind_feed(day_str: str, hms: str, with_d1: bool, extra_obs: int = 0) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.trade_date = day_str
            f.now_dt = datetime.fromisoformat(f'{day_str}T{hms}+08:00')
            obs_days = _weekdays(d1, extra_obs + 1)[1:] if (with_d1 and extra_obs > 0) else []
            for c, bars in f.bars_by_code.items():
                for b in bars:
                    b['industry'] = '核心资产' if not market_feed.is_etf_code(c) else None
                if with_d1:
                    prev_b = bars[-1]
                    cl = prev_b['close']
                    first_d1 = dict(
                        prev_b,
                        date=d1,
                        open=cl,
                        high=round(cl * 1.005, 3 if market_feed.is_etf_code(c) else 2),
                        low=round(cl * 0.995, 3 if market_feed.is_etf_code(c) else 2),
                        close=cl,
                        previous_close=cl,
                    )
                    bars.append(first_d1)
                    for od in obs_days:
                        bars.append(dict(first_d1, date=od))
                last, prev = bars[-1], bars[-2]
                end_day = last['date']
                lo, hi = market_feed.calc_price_limits(c, prev['close'], day=end_day)
                f.quotes[c].update(
                    trade_date=end_day, quote_at=f'{end_day} {hms}',
                    open=last['open'], high=last['high'], low=last['low'], price=last['close'],
                    prev_close=prev['close'], limit_down=lo, limit_up=hi,
                    industry=('核心资产' if not market_feed.is_etf_code(c) else ''),
                    tradable=True,
                )
            f.days = [b['date'] for b in f.bars_by_code[qa.BENCHMARK_CODE]]
            f.trade_date = f.days[-1]
            return f

        params_cap = {
            'market_filter': False,
            'max_positions': 4,
            'rebalance_days': 15,
            'single_cap_pct': 25.0,
            'stop_loss_pct': 10.0,
            'industry_cap_pct': 45.0,
        }
        bot = qa.create_bot(
            self.db,
            dict(strategy_id='steady_momentum', params=params_cap, initial_cash=500_000),
            feed=_make_ind_feed(d0, '20:30:00', with_d1=False),
        )
        self.assertEqual(bot['params']['industry_cap_pct'], 45.0)
        d0_buys = [s for s in bot['signals'] if s['signal_date'] == d0 and s['side'] == 'buy']
        all_buy_w = sum(float(s['weight']) * 100.0 for s in d0_buys)
        self.assertAlmostEqual(all_buy_w, 45.0, places=1)
        self.assertTrue(any('行业限额控仓' in str(s['reason']) for s in d0_buys))
        # 若有高价股因限额压缩后预算不足一手而被剔除，其拒单说明须如实指向单行业限额
        for s in d0_buys:
            if s['status'] == 'rejected':
                self.assertEqual(s['decision'], '单行业限额后预算不足一手，未进入待执行名单')

        bot_d1 = qa.sync_bot(self.db, bot['id'], feed=_make_ind_feed(d1, '09:35:00', with_d1=True))
        qa.invalidate_quant_caches()
        bt_cap = qa.run_portfolio_backtest(
            self.db,
            'steady_momentum',
            params=params_cap,
            initial_cash=500_000,
            slippage_bps=0,
            lookback_days=40,
            feed=_make_ind_feed(d1, '15:30:00', with_d1=True, extra_obs=38),
        )
        self.assertEqual(bt_cap['period_start'], d0)
        self.assertTrue(bt_cap['industry_cap_historical_covered'])
        self.assertGreater(bt_cap['industry_cap_applied_count'], 0)
        bt_fills = [t for t in reversed(bt_cap['recent_trades']) if t['trade_date'] == d1]
        bot_fills = [o for o in reversed(bot_d1['orders']) if o['trade_date'] == d1]
        self.assertGreater(len(bt_fills), 0)
        self.assertEqual([(t['code'], t['quantity']) for t in bt_fills], [(o['code'], o['quantity']) for o in bot_fills])
        self._assert_fill_parity(bt_cap, bot_d1, d1)
        # 总仓位被行业 45% 上限严格限制在 45% 以内
        self.assertLessEqual(bot_d1['position_ratio_pct'], 45.5)

        # 4. 当既有持仓已占满同行业 45% 上限时，下一期新买入同行业候选应明确记录拒单原因
        feed_full = _make_ind_feed(d1, '15:30:00', with_d1=True)
        d2 = _weekdays(d1, 2)[1]
        for c, bars in feed_full.bars_by_code.items():
            prev_b = bars[-1]
            cl = prev_b['close']
            bars.append(dict(prev_b, date=d2, open=cl, high=cl, low=cl, close=cl, previous_close=cl))
            feed_full.quotes[c].update(trade_date=d2, quote_at=f'{d2} 15:30:00')
        feed_full.trade_date = d2
        feed_full.now_dt = datetime.fromisoformat(f'{d2}T15:30:00+08:00')
        feed_full.days = [b['date'] for b in feed_full.bars_by_code[qa.BENCHMARK_CODE]]

        # 构造一个已有单股持仓占 50% 仓位且属于「核心资产」的 bot，强制 d2 调仓尝试增持同赛道
        qa.invalidate_quant_caches()
        params_full = dict(params_cap, max_positions=3, single_cap_pct=60.0)
        bot_full = qa.create_bot(
            self.db,
            dict(strategy_id='steady_momentum', params=params_full, initial_cash=500_000),
            feed=_make_ind_feed(d0, '20:30:00', with_d1=False),
        )
        # 手动把持仓设为 1 只占 55%（已超 45% 单行业上限）并触发 d2 调仓
        first_held = bot_full['pending_signals'][0]['code']
        px_held = float(feed_full.quotes[first_held]['price'])
        qty_55 = int((500_000 * 0.55) / px_held // 100) * 100
        with guanshi.transaction(self.db):
            self.db.execute("DELETE FROM v2_quant_signals WHERE bot_id=?", (bot_full['id'],))
            self.db.execute("DELETE FROM v2_quant_positions WHERE bot_id=?", (bot_full['id'],))
            self.db.execute(
                """INSERT INTO v2_quant_positions(bot_id, code, name, quantity, avg_cost, opened_date, last_buy_date, highest_price, stop_price)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (bot_full['id'], first_held, feed_full.quotes[first_held]['name'], qty_55, px_held, d0, d0, px_held, px_held * 0.8),
            )
            self.db.execute(
                "UPDATE v2_quant_bots SET cash=?, last_run_date=?, last_rebalance_date=?, force_rebalance_date=? WHERE id=?",
                (500_000.0 - qty_55 * px_held, d1, d0, d2, bot_full['id']),
            )
        bot_full_d2 = qa.sync_bot(self.db, bot_full['id'], feed=feed_full)
        rej_same_ind = [
            s for s in bot_full_d2['signals']
            if s['signal_date'] == d2 and s['side'] == 'buy' and s['status'] == 'rejected'
        ]
        self.assertGreater(len(rej_same_ind), 0)
        self.assertTrue(all(s['decision'] == '单行业仓位已达上限，未再加仓同赛道' for s in rej_same_ind))

    def test_etf_rotation_chandelier_exit_triggers_immediate_rebalance_parity(self):
        """etf_rotation 风险 ETF 触发 2.8×ATR 吊灯移动锁利后，须在非调仓日即刻重排接力且排除当期退出标的，并与零滑点回测逐笔按分一致。"""
        qa.invalidate_quant_caches()
        base = QuantFakeFeed()
        days = _weekdays(base.trade_date, 40)
        params = {'max_positions': 2, 'rebalance_days': 20, 'single_cap_pct': 50.0, 'stop_loss_pct': 12.0}

        def _clone_feed(day_str: str, hms: str, bars_map: dict[str, list[dict]]) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.days = [b['date'] for b in bars_map[qa.BENCHMARK_CODE]]
            f.trade_date = day_str
            f.now_dt = datetime.fromisoformat(f'{day_str}T{hms}+08:00')
            f.bars_by_code = {c: [dict(b) for b in bs] for c, bs in bars_map.items()}
            for c, bs in f.bars_by_code.items():
                last, prev = bs[-1], bs[-2]
                lo, hi = market_feed.calc_price_limits(c, prev['close'], day=day_str)
                f.quotes[c].update(
                    trade_date=day_str, quote_at=f'{day_str} {hms}',
                    open=last['open'], high=last['high'], low=last['low'], price=last['close'],
                    prev_close=prev['close'], limit_down=lo, limit_up=hi,
                    volume_lots=last['volume'], turnover_rate=last['turnover_rate'], tradable=True,
                )
            return f

        bars_seq = {c: [dict(b) for b in bs] for c, bs in base.bars_by_code.items()}
        # ATR14 在 d4 仍含此前十根 K 线。沿用下方合成日的 0.2% 影线，让合法回撤能触发吊灯。
        for code in qa.CORE_ETF_NAMES:
            for bar in bars_seq[code][-10:]:
                bar['high'] = round(max(bar['open'], bar['close']) * 1.002, 3)
                bar['low'] = round(min(bar['open'], bar['close']) * 0.998, 3)
        bot = qa.create_bot(
            self.db,
            dict(strategy_id='etf_rotation', params=params, initial_cash=500_000.0),
            feed=_clone_feed(base.trade_date, '20:30:00', bars_seq),
        )
        risk_buys = [s['code'] for s in bot['pending_signals'] if s['side'] == 'buy' and s['code'] != qa.SAFE_HAVEN_ETF]
        self.assertGreaterEqual(len(risk_buys), 1)
        target_etf = risk_buys[0]

        def _push_day(day_str: str, overrides: dict[str, tuple[float, float]] | None = None):
            overrides = overrides or {}
            for c, bs in bars_seq.items():
                prev_c = bs[-1]['close']
                digits = 3 if market_feed.is_etf_code(c) else 2
                if c in overrides:
                    op, cl = round(overrides[c][0], digits), round(overrides[c][1], digits)
                else:
                    op, cl = round(prev_c, digits), round(prev_c, digits)
                hi = round(max(op, cl) * 1.002, digits)
                lo = round(min(op, cl) * 0.998, digits)
                bs.append(dict(
                    date=day_str, open=op, high=hi, low=lo, close=cl,
                    previous_close=prev_c, volume=150_000.0, amount=round(cl * 150_000.0 * 100.0, 2),
                    turnover_rate=1.2, tradable=True, price_basis='raw',
                ))

        # d3 累计涨幅超过 14% 激活吊灯，d4 回撤至成本 +4.5%，在跌停范围内跌穿 2.8×ATR 吊灯线。
        entry_px = round(bars_seq[target_etf][-1]['close'], 3)
        _push_day(days[1], {target_etf: (entry_px, entry_px)})
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed(days[1], '15:30:00', bars_seq))
        pos_row = self.db.execute(
            'SELECT avg_cost FROM v2_quant_positions WHERE bot_id=? AND code=?',
            (bot['id'], target_etf),
        ).fetchone()
        self.assertIsNotNone(pos_row)
        avg_cost = float(pos_row[0])

        d2_cl = round(avg_cost * 1.07, 3)
        d3_cl = round(avg_cost * 1.145, 3)
        d4_cl = round(avg_cost * 1.045, 3)
        _push_day(days[2], {target_etf: (entry_px, d2_cl)})
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed(days[2], '15:30:00', bars_seq))
        _push_day(days[3], {target_etf: (d2_cl, d3_cl)})
        qa.sync_bot(self.db, bot['id'], feed=_clone_feed(days[3], '15:30:00', bars_seq))
        gc.collect()
        _push_day(days[4], {target_etf: (d3_cl, d4_cl)})
        after_d4 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed(days[4], '15:30:00', bars_seq))

        # 验证 d4（远早于 rebalance_days=20）立即触发吊灯卖出信号、同步接力买入信号且排除 target_etf，并刷新 last_rebalance_date=days[4]
        d4_sells = [s for s in after_d4['pending_signals'] if s['signal_date'] == days[4] and s['side'] == 'sell']
        d4_buys = [s for s in after_d4['pending_signals'] if s['signal_date'] == days[4] and s['side'] == 'buy']
        self.assertEqual([s['code'] for s in d4_sells], [target_etf])
        self.assertIn('移动锁利', d4_sells[0]['reason'])
        self.assertGreater(len(d4_buys), 0)
        self.assertNotIn(target_etf, {s['code'] for s in d4_buys})
        rebal_d4 = self.db.execute(
            'SELECT last_rebalance_date FROM v2_quant_bots WHERE id=?', (bot['id'],)
        ).fetchone()[0]
        self.assertEqual(rebal_d4, days[4])

        # d5 开盘成交，并与零滑点回测逐笔按分核对
        _push_day(days[5], {target_etf: (d4_cl, d4_cl)})
        after_d5 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed(days[5], '09:35:00', bars_seq))
        for extra_d in days[6:]:
            _push_day(extra_d)
        qa.invalidate_quant_caches()
        bt = qa.run_portfolio_backtest(
            self.db,
            'etf_rotation',
            params=after_d5['params'],
            initial_cash=500_000.0,
            lookback_days=len(days),
            slippage_bps=0,
            feed=_clone_feed(days[-1], '16:00:00', bars_seq),
        )
        bot_d5 = [o for o in reversed(after_d5['orders']) if o['trade_date'] == days[5]]
        bt_d5 = [t for t in reversed(bt['recent_trades']) if t['trade_date'] == days[5]]
        self.assertGreaterEqual(len(bot_d5), 2)
        self.assertEqual(len(bot_d5), len(bt_d5))
        self.assertEqual(bot_d5[0]['side'], 'sell')
        self.assertEqual(bot_d5[0]['code'], target_etf)
        self.assertIn('移动锁利', bot_d5[0]['reason'])
        self.assertIn('移动锁利', bt_d5[0]['reason'])
        self._assert_fill_parity(bt, after_d5, days[5])

    def _etf_portfolio(self, *leaders, initial=500_000, rally=(10.70, 11.45), relay=False):
        feed, bot = _settled_etf_holdings(self.db, *leaders, initial=initial, rally=rally, relay=relay)
        self.assertEqual(bot['execution_version'], 'open-v2')
        self.assertEqual(bot['last_run_date'], feed.trade_date)
        self.assertEqual(bot['pending_signals'], [])
        self.assertEqual([o['code'] for o in reversed(bot['orders']) if o['code'] != BOND], list(leaders))
        return feed, bot

    def _etf_replay(self, feed, bot, *, credits_fen=None, stress=False):
        history = qa.run_portfolio_backtest(
            self.db, 'etf_rotation', params=bot['params'], initial_cash=bot['initial_cash'],
            start_date=bot['started_date'], end_date=feed.trade_date, slippage_bps=0, feed=feed,
            include_stress=stress,
        )
        self.assertEqual(history['period_start'], bot['started_date'])
        self.assertEqual(history['period_end'], feed.trade_date)
        self._assert_fill_parity(history, bot, feed.trade_date, credits_fen=credits_fen)
        return history

    def _double_exit(self, *, relay=False):
        feed, bot = self._etf_portfolio(GOLD, CSI300, relay=relay)
        self.assertEqual(len({o['trade_date'] for o in bot['orders']}), 1)
        feed.advance({GOLD: 10.40, CSI300: 10.40})
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        sells = [s for s in bot['pending_signals'] if s['side'] == 'sell']
        self.assertEqual([s['code'] for s in sells], [CSI300, GOLD])
        for signal in sells:
            self.assertIn('2.8×ATR 吊灯止盈', signal['reason'])
        return feed, bot

    def test_out_of_bounds_qq_open_blocks_frozen_sales(self):
        """R3-01：昨收 10.40 的 25,000 份黄金不能按 1040 卖出，越过下界也须等待补证。"""
        feed, bot = self._double_exit()
        feed.advance(at='09:35:00')
        parts = [''] * 36
        parts[1:7] = ['黄金ETF', '518880', '10.40', '10.40', '', '100000']
        parts[30:35] = [feed.now_dt.strftime('%Y%m%d%H%M%S'), '0', '0', '10.40', '10.40']
        for price in ('1040', '0.001', '0.10'):
            with self.subTest(open=price):
                parts[5] = price
                quote = feed._parse_qq_line(GOLD, '~'.join(parts))
                self.assertEqual((quote['prev_close'], quote['trade_date'], quote['tradable']),
                                 (10.40, feed.trade_date, True))
                self.assertIsNone(quote['open'])
                self.assertIsNone(quote['open_tradable'])
                # 同时覆盖其他行情源原样透传越界今开的情形。
                for q in (quote, dict(quote, open=float(price), open_tradable=True)):
                    feed.quotes[GOLD] = q
                    waiting = qa.sync_bot(self.db, bot['id'], feed=feed)
                    self.assertEqual(waiting['orders'], bot['orders'])
                    self.assertEqual(waiting['cash'], bot['cash'])
                    self.assertEqual(waiting['total_pnl'], bot['total_pnl'])
                    self.assertEqual([s['code'] for s in waiting['pending_signals']], [CSI300, GOLD, BOND])
        parts[5] = '10.40'
        feed.quotes[GOLD] = feed._parse_qq_line(GOLD, '~'.join(parts))
        resumed = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(o['quantity'], o['amount']) for o in resumed['orders']
                          if o['code'] == GOLD and o['side'] == 'sell'], [(25_000, 260_000)])

    def test_same_day_chandelier_sells_in_opened_date_code_order(self):
        """P1-04：建仓顺序与代码顺序相反，不能只比最后一笔现金。"""
        feed, bot = self._double_exit()
        feed.advance(at='09:35:00')
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        history = self._etf_replay(feed, bot)
        fills = [t for t in reversed(history['recent_trades']) if t['trade_date'] == feed.trade_date]
        self.assertEqual([(t['code'], t['side'], t['budget_fen'], t['cash_after_fen']) for t in fills], [
            (CSI300, 'sell', 25_792_000, 25_973_102),
            (GOLD, 'sell', 26_000_000, 51_966_602),
            (BOND, 'buy', 51_966_602, 953_852),
        ])

    def test_safe_haven_rebalance_exact_eight_percent(self):
        """P1-01：偏离恰好 8 个百分点不调仓，开盘跳空不能重启已排除的买单。"""
        for value, direction in ((209_999.99, 1), (210_000, 0), (210_000.01, 0),
                                 (289_999.99, 0), (290_000, 0), (290_000.01, -1)):
            with self.subTest(current_mv=value):
                self.assertEqual(qa._safe_haven_rebal_dir(500_000, 0.5, value), direction)

        feed, bot = self._etf_portfolio(
            GOLD, initial=421_355, rally=(10.7, 11.45, 12.25, 13.1, 14, 15.2), relay=True,
        )
        self.assertEqual([(o['code'], o['quantity']) for o in reversed(bot['orders'])],
                         [(GOLD, 21_000), (BOND, 2_100)])
        feed.advance({GOLD: 13.75})
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(bot['settled_equity'], 500_000)
        self.assertEqual([(s['code'], s['side']) for s in bot['signals'] if s['signal_date'] == feed.trade_date],
                         [(GOLD, 'sell'), (CSI500, 'buy')])
        preview = self._etf_replay(feed, bot)
        self.assertEqual([(s['code'], s['target_weight_pct']) for s in preview['current_signals']],
                         [(CSI500, 50), (BOND, 50)])
        feed.advance(opens={GOLD: 14, CSI500: 5.05}, at='09:35:00')
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self._etf_replay(feed, bot)
        self.assertEqual([(o['code'], o['quantity']) for o in reversed(bot['orders']) if o['trade_date'] == feed.trade_date],
                         [(GOLD, 21_000), (CSI500, 50_000)])
        self.assertEqual(bot['cash'], 42_613.37)

    def test_missing_candidate_quote_uses_same_day_lot_threshold(self):
        """P1-02：次日开盘降价到买得起，不能补发信号日不足一手的买单。"""
        for initial, equity, can_buy in ((10_600, 9_990, False), (10_610, 10_000, True)):
            with self.subTest(equity=equity):
                feed, bot = self._etf_portfolio(GOLD, initial=initial, rally=(9.40,))
                feed.advance({GOLD: 8.79})
                saved = feed.quotes.pop(BOND)
                bot = qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual(bot['settled_equity'], equity)
                expected = [(GOLD, 'sell'), (BOND, 'buy')] if can_buy else [(GOLD, 'sell')]
                self.assertEqual([(s['code'], s['side']) for s in bot['pending_signals']], expected)
                if not can_buy:
                    self.assertEqual([(s['status'], s['decision']) for s in bot['signals']
                                      if s['code'] == BOND and s['signal_date'] == feed.trade_date],
                                     [('rejected', '信号日预算不足一手，未进入待执行名单')])
                feed.quotes[BOND] = saved
                feed.advance(opens={BOND: 99.80}, at='09:35:00')
                bot = qa.sync_bot(self.db, bot['id'], feed=feed)
                self._etf_replay(feed, bot)
                self.assertEqual([(o['code'], o['side']) for o in reversed(bot['orders'])
                                  if o['trade_date'] == feed.trade_date], expected)
                self.assertEqual(bot['cash'], 10 if can_buy else 9_985)

    def test_freeze_rejects_ranked_candidate_without_any_close(self):
        """P1-02：直接给冻结层一个已入选但无同日价格依据的目标，避免选股层先把它过滤掉。"""
        feed = EtfScenarioFeed()
        feed.now_dt = feed.now_dt.replace(hour=14)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation'), feed=feed)
        feed.now_dt = feed.now_dt.replace(hour=15)
        feed.quotes.pop(BOND)
        feed.bars_by_code[BOND].pop()
        panel = qa._load_etf_panel(feed)
        self.assertIsNone(panel.series[BOND].close[-1])
        ranked = [dict(code=BOND, name='国债ETF', weight_hint=1.0, reason='避险')]
        cycle = (feed.trade_date, 'risk_on', '避险', ranked, {}, None, panel)
        row = self.db.execute('SELECT * FROM v2_quant_bots WHERE id=?', (bot['id'],)).fetchone()
        qa._freeze_next_signals(self.db, row, {}, cycle, qa._now_iso(feed), '2026-12-02', bot['cash'])
        signals = self.db.execute('SELECT code, status, decision FROM v2_quant_signals WHERE bot_id=?', (bot['id'],))
        self.assertEqual([tuple(s) for s in signals], [(BOND, 'rejected', '缺少信号日收盘价依据，未进入待执行名单')])

    def test_missing_first_relay_open_blocks_later_buys(self):
        """P1-05：卖单已成交，第一笔买单待补证时，第二笔不得动用卖出所得。"""
        feed, bot = self._double_exit(relay=True)
        frozen_day = feed.trade_date
        self.assertEqual([(s['code'], s['weight']) for s in bot['pending_signals'] if s['side'] == 'buy'],
                         [(CSI500, 0.5), (BOND, 0.5)])
        feed.advance(opens={CSI500: None})
        self.assertEqual(feed.quotes[BOND]['open'], 100)
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(s['code'], s['decision']) for s in bot['pending_signals']], [
            (CSI500, '缺少目标交易日可核验的开盘证据'), (BOND, '等待前序开盘信号核验后核算预算'),
        ])
        self.assertEqual(bot['last_run_date'], frozen_day)
        self.assertEqual(bot['cash'], 519_666.02)
        history = self._etf_replay(feed, bot)
        self.assertEqual([t['side'] for t in history['recent_trades'] if t['trade_date'] == feed.trade_date],
                         ['sell', 'sell'])
        # 只补回首单的开盘证据，两笔买单都应恢复，排除次单本身不可成交的可能。
        open_price = feed.quotes[CSI500]['prev_close']
        feed.quotes[CSI500]['open'] = open_price
        feed.bars_by_code[CSI500][-1]['open'] = open_price
        qa.invalidate_quant_caches()
        resumed = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([o['code'] for o in reversed(resumed['orders']) if o['trade_date'] == feed.trade_date],
                         [CSI300, GOLD, CSI500, BOND])
        complete = self._etf_replay(feed, resumed)
        self.assertFalse(complete.get('incomplete_open_evidence'))
        self.assertIs(history.get('incomplete_open_evidence'), True,
                      '回测缺开盘证据时必须标记 incomplete_open_evidence=True')

    def test_unknown_relay_open_blocks_bond_but_limit_up_releases_budget(self):
        """B-05：只有明确拒单才允许后序国债动用卖出所得。"""
        for case in ('missing_bar', 'unknown_state', 'no_price_suspended', 'precision', 'limit_up'):
            with self.subTest(case=case):
                feed, frozen = self._double_exit(relay=True)
                limit_up = case == 'limit_up'
                if limit_up:
                    _, price = market_feed.calc_price_limits(CSI500, feed.quotes[CSI500]['price'], day='2026-12-22')
                else:
                    price = {'precision': 5.0123, 'unknown_state': 5.014}.get(case)
                feed.advance(opens={CSI500: price})
                if case == 'missing_bar':
                    feed.bars_by_code[CSI500].pop()
                    feed.quotes.pop(CSI500)
                elif case in ('unknown_state', 'no_price_suspended'):
                    for row in (feed.bars_by_code[CSI500][-1], feed.quotes[CSI500]):
                        row.update({'open_tradable': None} if case == 'unknown_state' else {'tradable': False})
                panel = qa._load_etf_panel(feed)
                state, _ = qa._classify_open_fill(panel.series[CSI500], len(panel.dates) - 1, feed.trade_date, 'buy')
                self.assertEqual(state, 'rejected' if limit_up else 'unknown')
                bot = qa.sync_bot(self.db, frozen['id'], feed=feed)
                buys = [(s['code'], s['status']) for s in bot['signals']
                        if s['signal_date'] == frozen['last_run_date'] and s['side'] == 'buy']
                self.assertEqual(buys, [(CSI500, 'rejected'), (BOND, 'filled')] if limit_up else
                                 [(CSI500, 'pending'), (BOND, 'pending')])
                self.assertEqual(bot['cash'], 269_603.52 if limit_up else 519_666.02)
                history = self._etf_replay(feed, bot)
                self.assertIs(history['incomplete_open_evidence'], not limit_up)
                self.assertEqual([(t['code'], t['quantity']) for t in history['recent_trades']
                                  if t['trade_date'] == feed.trade_date and t['side'] == 'buy'],
                                 [(BOND, 2_500)] if limit_up else [])

    def test_unknown_open_expires_without_a_phantom_daily_rebalance(self):
        """B-06：12-02 收盘没有决策，最早只能按 12-03 的新信号在 12-04 成交。"""
        feed = EtfScenarioFeed(GOLD)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000,
                                         params=dict(max_positions=2, single_cap_pct=50, rebalance_days=1)), feed=feed)
        self.assertEqual([s['code'] for s in bot['pending_signals']], [GOLD, BOND])
        feed.advance(opens={GOLD: None})
        waiting = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(waiting['last_run_date'], '2026-12-01')
        self.assertEqual([s['code'] for s in waiting['pending_signals']], [GOLD, BOND])
        feed.advance()
        resumed = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(resumed['orders'], [])
        self.assertEqual(resumed['last_run_date'], '2026-12-03')
        self.assertCountEqual([(s['signal_date'], s['status'], s['code']) for s in resumed['signals']],
                              [(d, status, c) for d, status in (('2026-12-01', 'expired'), ('2026-12-03', 'pending'))
                               for c in (GOLD, BOND)])
        for _ in range(12):
            feed.advance()
            resumed = qa.sync_bot(self.db, bot['id'], feed=feed)
        history = self._etf_replay(feed, resumed, stress=True)
        self.assertEqual([(r['signal_date'], r['trade_date'], r['code']) for r in reversed(history['recent_trades'])],
                         [('2026-12-03', '2026-12-04', c) for c in (GOLD, BOND)])
        self.assertIs(history['incomplete_open_evidence'], True)
        self.assertIs(history['slippage_stress']['incomplete_open_evidence'], True)
        card = qa._showcase_card_ready(qa.STRATEGY_BY_ID['etf_rotation'], history)
        self.assertIs(card['metrics']['incomplete_open_evidence'], True)

    def _single_exit_with_gold_held(self):
        feed, bot = self._etf_portfolio(GOLD, CSI300)
        feed.advance({CSI300: 10.40})
        frozen = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(s['code'], s['side']) for s in frozen['pending_signals']], [(CSI300, 'sell'), (BOND, 'buy')])
        self.assertEqual({p['code'] for p in frozen['positions']}, {GOLD, CSI300})
        return feed, frozen

    def test_out_of_bounds_untraded_open_blocks_backtest_budget(self):
        """R3-P0-05：黄金没有委托，越界今开仍不能用于核算沪深 300 卖单和国债买单的预算。"""
        feed, frozen = self._single_exit_with_gold_held()
        feed.advance()
        for price in (1040, 0.001, 0.10):
            with self.subTest(open=price):
                feed.bars_by_code[GOLD][-1].update(open=price, open_tradable=True)
                qa.invalidate_quant_caches()
                history = self._etf_replay(feed, frozen)
                self.assertIs(history['incomplete_open_evidence'], True)
                self.assertEqual([t for t in history['recent_trades'] if t['trade_date'] == feed.trade_date], [])

    def test_untraded_holding_blocks_portfolio_open_and_slippage_stress(self):
        """B-05：黄金没有订单，开盘状态和报价精度仍是整个组合的预算依据。"""
        for change in (dict(open_tradable=None), dict(open=11.4501)):
            with self.subTest(change=change):
                feed, frozen = self._single_exit_with_gold_held()
                feed.advance()
                for row in (feed.quotes[GOLD], feed.bars_by_code[GOLD][-1]):
                    row.update(change)
                waiting = qa.sync_bot(self.db, frozen['id'], feed=feed)
                self.assertEqual(waiting['last_run_date'], frozen['last_run_date'])
                self.assertEqual(waiting['orders'], frozen['orders'])
                self.assertEqual(waiting['cash'], 1_875.50)
                self.assertEqual([s['code'] for s in waiting['pending_signals']], [CSI300, BOND])
                history = self._etf_replay(feed, waiting, stress=True)
                self.assertIs(history['incomplete_open_evidence'], True)
                self.assertIs(history['slippage_stress']['incomplete_open_evidence'], True)
                self.assertEqual(history['current_signals'], [])

                for row in (feed.quotes[GOLD], feed.bars_by_code[GOLD][-1]):
                    row.update(open_tradable=True, open=11.45)
                qa.invalidate_quant_caches()
                resumed = qa.sync_bot(self.db, frozen['id'], feed=feed)
                self.assertEqual(resumed['cash'], 9_668.52)
                complete = self._etf_replay(feed, resumed, stress=True)
                self.assertEqual([(t['code'], t['side']) for t in reversed(complete['recent_trades'])
                                  if t['trade_date'] == feed.trade_date], [(CSI300, 'sell'), (BOND, 'buy')])
                self.assertIs(complete['incomplete_open_evidence'], False)
                self.assertIs(complete['slippage_stress']['incomplete_open_evidence'], False)

    def test_blocked_day_excluded_from_curve_and_drawdown(self):
        """B-06 / R3-P2-05：卖出后买单缺证，黄金当日的下跌不得扩大正式回撤。"""
        feed, frozen = self._single_exit_with_gold_held()
        prefix = self._etf_replay(feed, frozen)
        feed.advance({GOLD: 10.50}, opens={BOND: None})
        blocked_day = feed.trade_date
        waiting = qa.sync_bot(self.db, frozen['id'], feed=feed)
        last = self._etf_replay(feed, waiting)
        self.assertEqual([(t['code'], t['side']) for t in last['recent_trades']
                          if t['trade_date'] == blocked_day], [(CSI300, 'sell')])
        self.assertIs(last['signals_blocked'], True)
        self.assertEqual(last['current_signals'], [])
        self.assertEqual(last['equity_curve'], prefix['equity_curve'])
        self.assertEqual(last['final_equity'], prefix['final_equity'])
        self.assertEqual(last['max_drawdown_pct'], prefix['max_drawdown_pct'])

        # 恢复日黄金较阻塞前上涨一分，足以抵消卖出手续费，无新增回撤。
        feed.advance({GOLD: 11.46})
        resumed = qa.sync_bot(self.db, frozen['id'], feed=feed)
        extended = self._etf_replay(feed, resumed)
        self.assertIs(extended['incomplete_open_evidence'], True)
        self.assertIs(extended['signals_blocked'], False)
        self.assertEqual(extended['equity_curve'][:-1], prefix['equity_curve'])
        self.assertEqual(extended['equity_curve'][-1]['date'], feed.trade_date)
        self.assertEqual(extended['max_drawdown_pct'], prefix['max_drawdown_pct'])

    def test_blocked_close_freezes_highest_and_highest_raw_after_partial_fill(self):
        """B-06：保留已成交的卖单，阻塞日 12.50 不得进入恢复后的吊灯高点。"""
        for basis in ('raw', 'qfq'):
            with self.subTest(basis=basis):
                feed, frozen = self._single_exit_with_gold_held()
                feed.advance({GOLD: 12.50}, opens={BOND: None})
                blocked_day = feed.trade_date
                waiting = qa.sync_bot(self.db, frozen['id'], feed=feed)
                self.assertEqual(waiting['last_run_date'], frozen['last_run_date'])
                self.assertEqual([s['code'] for s in waiting['pending_signals']], [BOND])
                self.assertEqual([(o['code'], o['side']) for o in waiting['orders']
                                  if o['trade_date'] == blocked_day], [(CSI300, 'sell')])
                self.assertEqual(qa._positions_locked(self.db, frozen['id'])[GOLD]['highest_price'], 11.45)
                for _ in range(2):
                    feed.advance({GOLD: 11.40})
                    resumed = qa.sync_bot(self.db, frozen['id'], feed=feed)
                    self.assertEqual(resumed['last_run_date'], feed.trade_date)
                    self.assertEqual(resumed['orders'], waiting['orders'])
                    self.assertEqual(resumed['pending_signals'], [])
                for bar in feed.bars_by_code[GOLD]:
                    bar['price_basis'] = basis
                qa.invalidate_quant_caches()
                with mock.patch.object(qa, '_adaptive_chandelier_exit_reason',
                                       wraps=qa._adaptive_chandelier_exit_reason) as chandelier:
                    history = self._etf_replay(feed, resumed)
                self.assertIs(history['incomplete_open_evidence'], True)
                self.assertEqual([call.args[2] for call in chandelier.call_args_list if call.args[0] == 11.40],
                                 [11.45, 11.45])
                self.assertEqual([t for t in history['recent_trades'] if t['trade_date'] > blocked_day], [])
                self.assertEqual(history['final_equity'], resumed['settled_equity'])

    def test_last_day_exit_preview_and_archived_regime_note(self):
        """P1-06：末日只做退出重排，不提前成交。"""
        feed, bot = self._double_exit()
        history = self._etf_replay(feed, bot)
        self.assertEqual(history['trade_count'], 2)
        self.assertEqual([(s['code'], s['target_weight_pct']) for s in history['current_signals']], [(BOND, 100)])
        self.assertEqual([(s['code'], s['weight']) for s in bot['pending_signals'] if s['side'] == 'buy'],
                         [(BOND, 1)])
        note = '风险资产占 0%（0/2 席），余仓 100% 切换国债ETF避险'
        self.assertEqual(history['regime_note'], note)
        self.assertEqual(bot['regime_note'], note)
        nav = self.db.execute('SELECT regime_note FROM v2_quant_nav WHERE bot_id=? AND day=?',
                              (bot['id'], feed.trade_date)).fetchone()
        self.assertEqual(nav['regime_note'], note)

    @staticmethod
    def _events(feed, *actions, verified=True, target=CSI300):
        events = feed.stock_events
        feed.stock_events = lambda code: (
            dict(_bonus_ok=verified, fetch_status='ok', corporate_actions=list(actions))
            if code == target else events(code)
        )

    def _waveh_stock_buy(self):
        # 把招商银行的历史价格等比例缩放到昨收 10 元，让真实策略冻结唯一的买单。
        prior = QuantFakeFeed()
        bars = prior.bars_by_code[STOCK]
        scale = 10 / bars[-1]['close']
        for bar in bars:
            for key in ('open', 'high', 'low', 'close'):
                bar[key] = round(bar[key] * scale, 2)
        prior.quotes[STOCK].update(price=10, prev_close=bars[-2]['close'], open=bars[-1]['open'],
                                   high=bars[-1]['high'], low=bars[-1]['low'])
        params = dict(max_positions=1, single_cap_pct=50, market_filter=False, stop_loss_pct=5)
        bot = qa.create_bot(self.db, dict(strategy_id='low_vol_value', initial_cash=500_000, params=params), feed=prior)
        self.assertEqual([(s['code'], s['side']) for s in bot['pending_signals']], [(STOCK, 'buy')])
        feed = QuantFakeFeed(extra_day=True)
        feed.bars_by_code[STOCK] = [*bars, dict(feed.bars_by_code[STOCK][-1], open=10.70, close=10, high=10.70,
                                               low=10, previous_close=10, price_basis='raw')]
        feed.quotes[STOCK].update(open=10.70, price=10, prev_close=10, high=10.70, low=10,
                                  limit_down=9, limit_up=11, source='eastmoney')
        return feed, bot

    def _waveh_stock_sale(self):
        feed, bot = self._waveh_stock_buy()
        frozen = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(s['code'], s['side']) for s in frozen['pending_signals']], [(STOCK, 'sell')])
        self.assertEqual(frozen['positions'][0]['quantity'], 23_300)
        feed.trade_date = _weekdays(feed.trade_date, 2)[1]
        feed.now_dt = datetime.fromisoformat(feed.trade_date + 'T09:35:00+08:00')
        feed.quotes[STOCK].update(trade_date=feed.trade_date, quote_at=feed.trade_date + ' 09:35:00',
                                  open=10, high=10, open_tradable=True)
        return feed, frozen

    def _waveh_pending_open(self, feed, bot, code):
        with mock.patch.object(quant_open, 'execute', wraps=quant_open.execute) as execute:
            waiting = qa.sync_bot(self.db, bot['id'], feed=feed)
        execute.assert_called_once()
        quotes, actions = execute.call_args.args[4:6]
        self.assertIsNone(quotes[code]['open'])
        self.assertIsNone(quotes[code]['open_tradable'])
        self.assertEqual(waiting['orders'], bot['orders'])
        self.assertEqual(waiting['cash'], bot['cash'])
        self.assertEqual([s['id'] for s in waiting['pending_signals']], [s['id'] for s in bot['pending_signals']])
        return actions

    def test_waveh_ex_date_bad_or_future_quote_withholds_shares_and_open(self):
        """G2 P0-02 / G3 2.9 / G4 #1：即使开盘印记有效，也不能按除权价卖掉旧股数。"""
        feed, bot = self._waveh_stock_sale()
        day = feed.trade_date
        action = dict(record_date=bot['last_run_date'], ex_date=day, bonus_share_per_10=10, share_listing_date=day)
        self._events(feed, action, target=STOCK)
        quote = feed.quotes[STOCK]
        quote.update(prev_close=5, limit_down=4.5, limit_up=5.5)
        for case, last, volume in (('price', 50, 100), ('volume', 5, -1), ('future', 5, 100)):
            with self.subTest(case=case):
                quote.update(market_feed._parse_quote_fields(
                    last, 5, 5, 5, 4.5, 5.5, raw_open=5, quote_at=quote['quote_at'], raw_volume=volume,
                ))
                self.assertEqual((quote['open'], quote['open_tradable']), (5, True))
                self.assertIs(quote['corrupt_quote'], case != 'future')
                if case == 'future':
                    quote['quote_at'] = day + ' 09:50:00'
                self.assertNotIn(STOCK, self._waveh_pending_open(feed, bot, STOCK))
                self.assertEqual(qa._positions_locked(self.db, bot['id'])[STOCK]['quantity'], 23_300)
                self.assertIsNone(self.db.execute('SELECT 1 FROM v2_corp_actions_applied WHERE scope_key=?',
                                                  (f"bot:{bot['id']}",)).fetchone())
        quote['quote_at'] = day + ' 09:35:00'
        sold = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(o['quantity'], o['exec_price']) for o in sold['orders'] if o['side'] == 'sell'],
                         [(46_600, 5)])
        self.assertEqual(sold['cash'], 483_448.10)

    def test_waveh_recomputed_stock_limit_reaches_matcher(self):
        feed, bot = self._waveh_stock_buy()
        feed.now_dt = feed.now_dt.replace(hour=9, minute=35)
        feed.quotes[STOCK].update(open=11, price=11, high=11, limit_up=12)
        with mock.patch.object(quant_open, 'execute', wraps=quant_open.execute) as execute:
            result = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(execute.call_args.args[4][STOCK]['limit_up'], 11)
        self.assertEqual([(s['status'], s['decision']) for s in result['signals']], [('rejected', '开盘涨停无法买入')])
        self.assertEqual(result['orders'], [])

    def test_waveh_joint_open_and_previous_close_spike_needs_independent_history(self):
        """G2 P0-01：自洽的百倍报价不能放行股票卖单或空仓 ETF 首单。"""
        for code in (STOCK, GOLD):
            with self.subTest(code=code):
                if code == STOCK:
                    feed, bot = self._waveh_stock_sale()
                else:
                    feed = EtfScenarioFeed(GOLD)
                    bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000,
                                                      params=dict(max_positions=1, single_cap_pct=100)), feed=feed)
                    self.assertEqual(bot['positions'], [])
                    self.assertEqual([s['code'] for s in bot['pending_signals']], [GOLD])
                    feed.advance(at='09:35:00')
                prior = [b for b in feed.bars_by_code[code] if b['date'] < feed.trade_date]
                self.assertEqual(prior[-1]['close'], 10)
                clean = dict(feed.quotes[code], source='eastmoney', open_tradable=True)
                feed.quotes[code] = dict(clean, open=1000, prev_close=1000, price=1000, high=1000, low=1000,
                                         limit_down=900, limit_up=1100)
                self._waveh_pending_open(feed, bot, code)
                feed.quotes[code] = clean
                resumed = qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual([(o['side'], o['exec_price']) for o in resumed['orders']
                                  if o['trade_date'] == feed.trade_date], [('sell' if code == STOCK else 'buy', 10)])

    def test_waveh_exact_etf_limits_gate_sales_and_held_opening_values(self):
        """G2 P0-03：卖单和没有订单的持仓都必须逐刻度核验，边界本身仍可用于卖出或估值。"""
        for code, field, limit, price in ((CSI300, 'limit_up', 11.440, 11.441), (GOLD, 'limit_down', 10.305, 10.295)):
            with self.subTest(code=code, price=price):
                feed, bot = self._single_exit_with_gold_held()
                feed.advance(at='09:35:00')
                self.assertEqual(feed.quotes[code][field], limit)
                for row in (feed.quotes[code], feed.bars_by_code[code][-1]):
                    row.update(open=price, open_tradable=True)
                self._waveh_pending_open(feed, bot, code)
                blocked = self._etf_replay(feed, bot)
                self.assertTrue(blocked['incomplete_open_evidence'])
                for row in (feed.quotes[code], feed.bars_by_code[code][-1]):
                    row['open'] = limit
                qa.invalidate_quant_caches()
                resumed = qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual([(o['code'], o['exec_price']) for o in resumed['orders']
                                  if o['trade_date'] == feed.trade_date and o['side'] == 'sell'],
                                 [(CSI300, limit if code == CSI300 else 10.40)])
                self.assertFalse(self._etf_replay(feed, resumed)['incomplete_open_evidence'])

    def test_waveh_qfq_jump_cannot_be_archived_the_following_day(self):
        """G2 P0-04：次日开盘与昨收都为 20，仍要回溯前复权历史中的翻倍断点。"""
        feed, bot = self._etf_portfolio(CSI300, rally=())
        self.assertEqual(bot['settled_equity'], 499_877.50)
        saved = _bot_ledger(self.db, bot['id'])
        self._events(feed, verified=False)
        feed.quotes[CSI300]['source'] = 'eastmoney'
        bars = feed.bars_by_code[CSI300]
        for bar in bars:
            bar['price_basis'] = 'qfq'
            bar.pop('previous_close')
        jump = _weekdays(feed.trade_date, 2)[1]
        for _ in range(2):
            feed.advance(previous={CSI300: 20})
            bars[-1]['price_basis'] = 'qfq'
            bars[-1].pop('previous_close')
            with self.assertRaisesRegex(market_feed.MarketDataError, rf'sh\.510300.*断层.*{jump}'):
                qa.sync_bot(self.db, bot['id'], feed=feed)
            self.assertEqual(_bot_ledger(self.db, bot['id']), saved)
        self.assertEqual([b['close'] for b in bars[-3:]], [10, 20, 20])
        self.assertEqual(qa.get_bot_detail(self.db, bot['id'], feed=feed)['settled_equity'], 499_877.50)

    def test_waveh_offsetting_quotes_without_prior_bars_block_open(self):
        """G2 P0-05 / G3 2.3：买价仍可核验或买价已滚出窗口，组合抵销都不能补两只昨收。"""
        feed, bot = self._double_exit()
        previous = {CSI300: 10.525, GOLD: 10.276}
        qty = {p['code']: p['quantity'] for p in bot['positions']}
        self.assertEqual([round((price - 10.40) * qty[code] * 100) for code, price in previous.items()],
                         [310_000, -310_000])
        self.assertEqual(sum(qty[c] * px for c, px in previous.items()), bot['settled_equity'] - bot['cash'])
        feed.advance(previous=previous, at='09:35:00')
        for code in previous:
            feed.quotes[code]['source'] = 'eastmoney'
            bars = feed.bars_by_code[code]
            self.assertEqual(bars.pop(-2)['date'], bot['last_run_date'])
            # 两个昨收都在距前一根收盘一个涨跌停内，不能借单券越界提前拦截。
            bars[-2]['close'] = 11.40
        saved = _bot_ledger(self.db, bot['id'])
        for window in ('with_buys', 'today_only'):
            with self.subTest(window=window):
                if window == 'today_only':
                    for code in qa.CORE_ETF_NAMES:
                        feed.bars_by_code[code] = feed.bars_by_code[code][-1:]
                    qa.invalidate_quant_caches()
                with mock.patch.object(quant_open, 'execute', wraps=quant_open.execute) as execute:
                    with self.assertRaisesRegex(market_feed.MarketDataError, '缺少历史成交或市值依据.*断层'):
                        qa.sync_bot(self.db, bot['id'], feed=feed)
                    execute.assert_not_called()
                self.assertEqual(_bot_ledger(self.db, bot['id']), saved)

    def test_waveh_post_close_continuity_failure_rolls_back_action_without_signals(self):
        """G3 2.1：首事务中先折股派息，核验失败时连同权益凭证一起回滚。"""
        feed, bot = self._etf_portfolio(CSI300, rally=())
        bot_id = bot['id']
        saved = _bot_ledger(self.db, bot_id)
        sql = 'SELECT * FROM v2_quant_bots WHERE id=?'
        before = tuple(self.db.execute(sql, (bot_id,)).fetchone())
        feed.advance()
        verify = qa._verify_held_etf_basis_continuity
        observed = []

        def inspect_posting(db, current, positions, *args, **kwargs):
            observed.append((positions[CSI300]['quantity'], current['cash']))
            return verify(db, current, positions, *args, **kwargs)

        events = feed.stock_events
        self._events(feed, dict(ex_date=feed.trade_date, bonus_share_per_10=-5, cash_div_per_10=5))
        with mock.patch.object(qa, '_verify_held_etf_basis_continuity', side_effect=inspect_posting):
            with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*昨收报价.*断层'):
                qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertEqual(observed, [(12_500, 22_377.50)])
        self.assertEqual(_bot_ledger(self.db, bot_id), saved)
        self.assertEqual(tuple(self.db.execute(sql, (bot_id,)).fetchone()), before)
        self.assertIsNone(self.db.execute('SELECT 1 FROM v2_corp_actions_applied WHERE scope_key=?',
                                          (f'bot:{bot_id}',)).fetchone())
        feed.stock_events = events
        recovered = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertEqual((recovered['last_run_date'], recovered['settled_equity']), (feed.trade_date, 499_877.50))

    def test_waveh_qfq_warmup_preserves_trading_period_raw_dividend(self):
        """G3 2.4：预热行情不能把交易期已核实的原价权益降为复权收益。"""
        feed, bot = self._etf_portfolio(CSI300, rally=())
        feed.advance(previous={CSI300: 9.50})
        self._events(feed, dict(ex_date=feed.trade_date, cash_div_per_10=5))
        paid = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(paid['cash'], bot['cash'] + 12_500)
        for basis in ('raw', 'qfq'):
            with self.subTest(warmup=basis):
                for bar in feed.bars_by_code[CSI300]:
                    if bar['date'] < bot['started_date']:
                        bar['price_basis'] = basis
                qa.invalidate_quant_caches()
                history = self._etf_replay(feed, paid, credits_fen={feed.trade_date: 1_250_000})
                self.assertEqual(history['accounting_basis'], 'cash_and_share_ledger')
                self.assertEqual(history['final_equity'], 499_877.50)

    def test_waveh_raw_close_copy_cannot_explain_final_bar_jump(self):
        """G4 #4：原价图表复制出的 adj_close 不能证明百倍收盘价。"""
        feed, bot = self._etf_portfolio(CSI300, rally=())
        feed.advance({CSI300: 1000}, opens={CSI300: 10})
        feed.quotes[CSI300].update(source='eastmoney', open=1000, prev_close=1000, low=1000,
                                   limit_down=900, limit_up=1100)
        with self.assertRaisesRegex(market_feed.MarketDataError, rf'sh\.510300 {feed.trade_date} 价格跳变'):
            self._etf_replay(feed, bot)

    def test_waveh_raw_fallback_does_not_chain_from_invalid_close(self):
        """G2 P1-03：无独立昨收和权益明细，第二天不能用昨天异常的收盘价为自己作证。"""
        feed, bot = self._etf_portfolio(CSI300, rally=())
        self._events(feed, verified=False)
        feed.advance({CSI300: 20}, opens={CSI300: 10})
        feed.advance()
        bars = feed.bars_by_code[CSI300]
        for bar in bars:
            bar.pop('previous_close')
        self.assertEqual([(b['open'], b['close']) for b in bars[-2:]], [(10, 20), (20, 20)])
        with self.assertRaisesRegex(market_feed.MarketDataError, rf'sh\.510300 {feed.trade_date} 原价跳变'):
            self._etf_replay(feed, bot)

    def test_waveh_backtest_checks_interior_and_explicit_end_decision_bars(self):
        """G2 P1-04 / G4 #9：后续完整行情不能补证历史决策日缺 K 或截止日零量。"""
        feed = EtfScenarioFeed(GOLD)
        end = feed.trade_date
        feed.advance()
        args = dict(start_date=feed.days[-22], end_date=end, feed=feed, slippage_bps=0)
        history = qa.run_portfolio_backtest(self.db, 'etf_rotation', **args)
        self.assertEqual(history['period_end'], end)
        bars = feed.bars_by_code[GOLD]
        # 相邻 K 也不给独立昨收，确保由缺 K 的决策日自身阻断。
        idx = len(bars) - 10
        middle = bars.pop(idx)
        previous = bars[idx].pop('previous_close')
        qa.invalidate_quant_caches()
        with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.518880 缺少完整同日日K'):
            qa.run_portfolio_backtest(self.db, 'etf_rotation', **args)
        bars[idx]['previous_close'] = previous
        bars.insert(idx, middle)
        self.assertEqual(bars[-2]['date'], end)
        bars[-2]['volume'] = 0
        qa.invalidate_quant_caches()
        with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.518880.*零量或停牌状态未核实'):
            qa.run_portfolio_backtest(self.db, 'etf_rotation', **args)

    def test_waveh_missing_listing_and_payment_dates_keep_both_rights_locked(self):
        """G2 P0-06：公告省略两项交付日期时，送股不可卖，应收股息不能增加国债预算。"""
        for evidence in (dict(record_date='2026-12-21'), dict(progress='实施')):
            with self.subTest(evidence=evidence):
                feed, bot = self._double_exit()
                feed.advance(previous={CSI300: 4.95})
                ex = feed.trade_date
                self._events(feed, dict(evidence, ex_date=ex, bonus_share_per_10=10, cash_div_per_10=5))
                for day in _weekdays(ex, 2):
                    if day != ex:
                        feed.advance()
                    closed = qa.sync_bot(self.db, bot['id'], feed=feed)
                    row = self.db.execute(
                        'SELECT bonus_status, share_listing_date, bonus_posted_at, pay_date, cash_posted_at, '
                        'cash_credited FROM v2_corp_actions_applied WHERE scope_key=? AND code=?',
                        (f"bot:{bot['id']}", CSI300),
                    ).fetchone()
                    self.assertEqual(tuple(row), ('scheduled', None, None, None, None, 0))
                    self.assertEqual(closed['last_run_date'], day)
                    self.assertEqual(closed['unlisted_shares'], {CSI300: 24_800})
                    self.assertEqual((closed['cash'], closed['receivable_dividend']), (4_444.81, 12_400))
                    self.assertEqual(closed['settled_equity'], 519_604.81)
                    history = self._etf_replay(feed, closed)
                    self.assertEqual([(t['code'], t['side'], t['quantity']) for t in reversed(history['recent_trades'])
                                      if t['trade_date'] == ex], [(CSI300, 'sell', 24_800), (GOLD, 'sell', 25_000),
                                                                  (BOND, 'buy', 3_800)])
                    self.assertEqual(history['final_equity'], 519_604.81)

    def test_waveh_first_dividend_after_exit_uses_registered_shares(self):
        """G2 P1-01 / G3 2.5：清仓时尚无公告，除息日通过历史成交发现登记库存。"""
        feed, bot = self._double_exit()
        record = feed.trade_date
        bot_id = bot['id']
        feed.advance()
        sold = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot_id))
        self.assertEqual(sold['pending_signals'], [])
        self.assertEqual((sold['cash'], sold['settled_equity']), (9_538.52, 519_538.52))
        self.assertIsNone(self.db.execute('SELECT 1 FROM v2_corp_actions_applied WHERE scope_key=?',
                                          (f'bot:{bot_id}',)).fetchone())
        feed.advance(previous={CSI300: 9.90})
        ex = feed.trade_date
        self.assertIn(CSI300, qa._bot_entitlement_codes(self.db, bot_id, ex))
        self._events(feed, dict(record_date=record, ex_date=ex, pay_date=ex, cash_div_per_10=5))
        for day in _weekdays(ex, 2):
            if day != ex:
                feed.advance()
            paid = qa.sync_bot(self.db, bot_id, feed=feed)
            self.assertEqual(paid['last_run_date'], day)
            self.assertEqual(paid['orders'], sold['orders'])
            self.assertEqual((paid['cash'], paid['receivable_dividend']), (21_938.52, 0))
            rows = self.db.execute(
                'SELECT record_date, entitled_qty, cash_credited, substr(cash_posted_at,1,10) '
                'FROM v2_corp_actions_applied WHERE scope_key=? AND code=?', (f'bot:{bot_id}', CSI300),
            )
            self.assertEqual([tuple(r) for r in rows], [(record, 24_800, 12_400, ex)])
            history = self._etf_replay(feed, paid, credits_fen={ex: 1_240_000})
            self.assertEqual(history['accounting_basis'], 'cash_and_share_ledger')
            self.assertEqual(round(paid['settled_equity'] * 100), 53_193_852)
            self.assertEqual(round(history['final_equity'] * 100), 53_193_852)

    def test_waveh_late_record_date_restates_shares_cost_and_paid_cash(self):
        """G3 2.6：国债登记后补仓，补报登记日须撤回多计的送股和现金，并恢复相同单位成本。"""
        def settle(late):
            feed, bot = self._etf_portfolio(CSI300)
            bot_id = bot['id']
            feed.advance({CSI300: 10.40})
            qa.sync_bot(self.db, bot_id, feed=feed)
            record = feed.trade_date
            self.assertEqual(qa._positions_locked(self.db, bot_id)[BOND]['quantity'], 2_400)
            feed.advance()
            topped = qa.sync_bot(self.db, bot_id, feed=feed)
            self.assertEqual(qa._positions_locked(self.db, bot_id)[BOND]['quantity'], 5_000)
            feed.advance(previous={BOND: 79.60}, at='09:35:00')
            ex = feed.trade_date
            terms = dict(ex_date=ex, bonus_share_per_10=2.5, cash_div_per_10=5, share_listing_date=ex)
            dates = dict(ex_date=ex, record_date=record, pay_date=ex)
            if late:
                self._events(feed, terms, target=BOND)
                provisional = qa.sync_bot(self.db, bot_id, feed=feed)
                self.assertEqual(qa._positions_locked(self.db, bot_id)[BOND]['quantity'], 6_250)
                self.assertEqual(provisional['cash'], topped['cash'] + 2_500)
            self._events(feed, dates if late else {**terms, **dates}, target=BOND)
            for _ in range(2):
                settled = qa.sync_bot(self.db, bot_id, feed=feed)
                pos = qa._positions_locked(self.db, bot_id)[BOND]
                self.assertEqual(pos['quantity'], 5_600)
                self.assertEqual(pos['avg_cost'], (500_125 - 1_200) / 5_600)
                self.assertEqual(settled['cash'], topped['cash'] + 1_200)
                row = self.db.execute(
                    'SELECT record_date, pre_qty, entitled_qty, bonus_entitled_qty, post_qty, cash_credited '
                    'FROM v2_corp_actions_applied WHERE scope_key=? AND code=?', (f'bot:{bot_id}', BOND),
                ).fetchone()
                self.assertEqual(tuple(row), (record, 2_400, 2_400, 600, 3_000, 1_200))
            return settled['cash'], pos['quantity'], pos['avg_cost'], pos['highest_price'], pos['stop_price']

        self.assertEqual(settle(late=True), settle(late=False))

    def test_waveh_repurchase_before_listing_merges_cost_and_original_high(self):
        """G3 2.7：送股上市时，复买仓的开仓日不能截断原批次的高点依据。"""
        feed, bot = self._double_exit()
        bot_id = bot['id']
        record = feed.trade_date
        feed.advance(previous={CSI300: 5.20})
        listing = _weekdays(feed.trade_date, 4)[-1]
        self._events(feed, dict(record_date=record, ex_date=feed.trade_date, bonus_share_per_10=10,
                                share_listing_date=listing))
        exited = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot_id))
        self.assertEqual(exited['unlisted_shares'], {CSI300: 24_800})
        feed.advance({CSI300: 5.30})
        qa.sync_bot(self.db, bot_id, feed=feed, force_rebalance=True)
        feed.advance({CSI300: 5.40})
        bought = qa.sync_bot(self.db, bot_id, feed=feed)
        pos = qa._positions_locked(self.db, bot_id)[CSI300]
        self.assertEqual((pos['opened_date'], pos['quantity'], pos['highest_price']), (feed.trade_date, 13_400, 5.40))
        self.assertEqual(bought['unlisted_shares'], {CSI300: 24_800})
        feed.advance()
        listed = qa.sync_bot(self.db, bot_id, feed=feed)
        merged = qa._positions_locked(self.db, bot_id)[CSI300]
        self.assertEqual(listed['last_run_date'], listing)
        self.assertEqual(listed['unlisted_shares'], {})
        self.assertEqual((merged['opened_date'], merged['quantity'], merged['highest_price']),
                         (pos['opened_date'], 38_200, 5.725))
        self.assertEqual(round(merged['avg_cost'] * 38_200 * 100), 7_103_776 + 12_403_100)
        self.assertEqual((listed['orders'], listed['settled_equity']), (bought['orders'], bought['settled_equity']))

    def test_waveh_progress_separates_same_day_backtest_cache_entries(self):
        """G3 2.8：同日同面板下只改变 progress，隔离上市日未知的送股与旧格式直接交付。"""
        feed, bot = self._double_exit()
        feed.advance(previous={CSI300: 5.20})
        action = dict(ex_date=feed.trade_date, bonus_share_per_10=10)
        self._events(feed, action)
        # 默认桩的报价成交量与日线不一致会驱逐缓存，先对齐以确保三次回测共用同一面板。
        for code in qa.CORE_ETF_NAMES:
            feed.quotes[code]['volume_lots'] = feed.bars_by_code[code][-1]['volume']
        qa.invalidate_quant_caches()
        for progress, qty, equity in ((None, 49_600, 519_538.52), ('实施', 24_800, 519_600.76),
                                      (None, 49_600, 519_538.52)):
            if progress is None:
                action.pop('progress', None)
            else:
                action['progress'] = progress
            history = qa.run_portfolio_backtest(
                self.db, 'etf_rotation', params=bot['params'], initial_cash=bot['initial_cash'],
                start_date=bot['started_date'], end_date=feed.trade_date, feed=feed, slippage_bps=0,
            )
            self.assertEqual([t['quantity'] for t in history['recent_trades']
                              if t['code'] == CSI300 and t['side'] == 'sell'], [qty])
            self.assertEqual(history['final_equity'], equity)
        self.assertEqual(len(qa._BACKTEST_CACHE), 2)
        self.assertEqual(len({key[0] for key in qa._BACKTEST_CACHE}), 1)

    def test_missing_or_stale_quote_withholds_ex_date_actions(self):
        """P1-R3-01：冻结撮合器无报价重放权益时，不能越过同日报价门槛。"""
        feed, bot = self._double_exit()
        feed.advance(previous={CSI300: 9.90}, at='09:35:00')
        self._events(feed, dict(ex_date=feed.trade_date, cash_div_per_10=5))
        fresh = feed.quotes[CSI300]
        key = (f"bot:{bot['id']}", CSI300, feed.trade_date)
        sql = 'SELECT cash_credited FROM v2_corp_actions_applied WHERE scope_key=? AND code=? AND ex_date=?'
        for case in ('missing', 'previous_day', 'stale'):
            with self.subTest(case=case):
                if case == 'missing':
                    feed.quotes.pop(CSI300)
                elif case == 'previous_day':
                    feed.quotes[CSI300] = dict(fresh, trade_date=bot['last_run_date'])
                else:
                    feed.quotes[CSI300] = dict(fresh, stale_quote=True)
                with mock.patch.object(quant_open, 'execute', wraps=quant_open.execute) as execute:
                    waiting = qa.sync_bot(self.db, bot['id'], feed=feed)
                execute.assert_called_once()
                self.assertNotIn(CSI300, execute.call_args.args[5])
                self.assertIsNone(self.db.execute(sql, key).fetchone())
                self.assertEqual(waiting['orders'], bot['orders'])
                self.assertEqual(waiting['cash'], bot['cash'])
        feed.quotes[CSI300] = fresh
        qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(self.db.execute(sql, key).fetchone()['cash_credited'], 12_400)

    def test_unverified_ex_date_blocks_open_before_any_sale(self):
        """A-01：双吊灯已冻结卖单，未核实缩股或除息必须在开盘撮合前阻断。"""
        for price in (20.80, 9.90):
            with self.subTest(ex_price=price):
                feed, bot = self._double_exit()
                bot_id = bot['id']
                feed.advance(previous={CSI300: price})
                feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
                saved = _bot_ledger(self.db, bot_id)
                sql = 'SELECT * FROM v2_quant_bots WHERE id=?'
                before = tuple(self.db.execute(sql, (bot_id,)).fetchone())
                with mock.patch.object(quant_open, 'execute', wraps=quant_open.execute) as execute:
                    with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*未核实.*断层'):
                        qa.sync_bot(self.db, bot_id, feed=feed, force_rebalance=True)
                    execute.assert_not_called()
                self.assertEqual(_bot_ledger(self.db, bot_id), saved)
                self.assertEqual(tuple(self.db.execute(sql, (bot_id,)).fetchone()), before)
                self.assertIsNone(self.db.execute('SELECT 1 FROM v2_corp_actions_applied WHERE scope_key=?',
                                                  (f'bot:{bot_id}',)).fetchone())
                if price == 20.80:
                    self._events(feed, dict(ex_date=feed.trade_date, bonus_share_per_10=-5, plan_text='10缩5'))
                    settled = qa.sync_bot(self.db, bot_id, feed=feed)
                    self.assertEqual([(o['code'], o['quantity']) for o in reversed(settled['orders'])
                                      if o['trade_date'] == feed.trade_date],
                                     [(CSI300, 12_400), (GOLD, 25_000), (BOND, 5_100)])
                    self.assertEqual(settled['settled_equity'], 519_538.52)

    def test_reverse_split_blocks_open_with_missing_bar_or_stale_coverage(self):
        """A-01：既不能用更早的买价替代缺失的昨日 K，也不能把过期空列表当作当日证明。"""
        for case in ('missing_previous_bar', 'stale_bonus'):
            with self.subTest(case=case):
                feed, bot = self._double_exit()
                feed.advance(previous={CSI300: 20.80}, at='09:35:00')
                if case == 'missing_previous_bar':
                    bars = feed.bars_by_code[CSI300]
                    self.assertEqual(bars.pop(-2)['date'], bot['last_run_date'])
                    for bar in bars:
                        bar['price_basis'] = 'qfq'
                        bar.pop('previous_close')
                    feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
                else:
                    stale = market_feed.empty_stock_events(CSI300, feed.trade_date)
                    stale['sources']['bonus']['through_date'] = bot['last_run_date']
                    events = feed.stock_events
                    feed.stock_events = lambda code: stale if code == CSI300 else events(code)
                saved = _bot_ledger(self.db, bot['id'])
                with mock.patch.object(quant_open, 'execute', wraps=quant_open.execute) as execute:
                    with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*断层'):
                        qa.sync_bot(self.db, bot['id'], feed=feed)
                    execute.assert_not_called()
                self.assertEqual(_bot_ledger(self.db, bot['id']), saved)

    def test_raw_double_without_previous_close_stays_blocked_on_d2(self):
        """A-01：D2 的昨收、开盘均为 20，仍须追查 D1 从 10 到 20 的断层。"""
        feed, bot = self._etf_portfolio(CSI300, rally=())
        feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
        saved = _bot_ledger(self.db, bot['id'])
        feed.advance(previous={CSI300: 20}, at='09:35:00')
        ex_day = feed.trade_date
        bars = feed.bars_by_code[CSI300]
        for bar in bars:
            bar.pop('previous_close')
        with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*断层'):
            qa.sync_bot(self.db, bot['id'], feed=feed)
        feed.advance()
        bars[-1].pop('previous_close')
        self.assertEqual([b['close'] for b in bars[-3:]], [10, 20, 20])
        self.assertEqual(feed.quotes[CSI300]['prev_close'], 20)
        with self.assertRaisesRegex(market_feed.MarketDataError, rf'sh\.510300.*断层.*{ex_day}'):
            qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(_bot_ledger(self.db, bot['id']), saved)

    def test_open_verification_cannot_use_target_high_or_close(self):
        """A-01：只有目标日稍后的价格能解释账面高点时，开盘仍须拒绝撮合。"""
        feed, bot = self._etf_portfolio(CSI300)
        feed.advance({CSI300: 10.50})
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(s['code'], s['side']) for s in bot['pending_signals']], [(CSI300, 'sell'), (BOND, 'buy')])
        feed.advance(at='09:35:00')
        bars = feed.bars_by_code[CSI300]
        # 历史行情被修订，昨日收盘、原买价和今日开盘均不变。
        bars[-3].update(close=11.43, high=11.435)
        bars[-2].update(previous_close=11.43, open=11.43, high=11.435)
        saved = _bot_ledger(self.db, bot['id'])
        for high, close in ((10.51, 10.50), (11.50, 10.50), (11.50, 11.49)):
            with self.subTest(high=high, close=close):
                bars[-1].update(high=high, close=close)
                qa.invalidate_quant_caches()
                with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*高点.*断层'):
                    qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual(_bot_ledger(self.db, bot['id']), saved)
        bars[-3]['high'] = 11.455
        qa.invalidate_quant_caches()
        opened = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(o['code'], o['side']) for o in reversed(opened['orders'])
                          if o['trade_date'] == feed.trade_date], [(CSI300, 'sell'), (BOND, 'buy')])

    def test_same_day_split_and_cash_merge_and_reject_conflicts(self):
        """A-02：缩股与派现均以登记日原份额为基数，冲突时两项均不得入账。"""
        split = dict(ex_date='2026-12-22', bonus_share_per_10=-5, plan_text='10缩5')
        cash = dict(ex_date='2026-12-22', cash_div_per_10=5, plan_text='10派5.0')
        combined = dict(split, cash_div_per_10=5, plan_text='10缩5派5.0')
        for actions, conflict in (([combined], False), ([split, cash], False), ([cash, split], False),
                                  ([split, dict(split, bonus_share_per_10=-4)], True)):
            with self.subTest(actions=actions):
                feed, bot = self._double_exit()
                feed.advance(previous={CSI300: 19.80})
                self._events(feed, *actions)
                if conflict:
                    saved = _bot_ledger(self.db, bot['id'])
                    with self.assertRaisesRegex(market_feed.MarketDataError, '同日权益.*冲突'):
                        qa.sync_bot(self.db, bot['id'], feed=feed)
                    self.assertEqual(_bot_ledger(self.db, bot['id']), saved)
                    continue
                settled = qa.sync_bot(self.db, bot['id'], feed=feed)
                rows = self.db.execute(
                    'SELECT pre_qty, post_qty, cash_credited FROM v2_corp_actions_applied WHERE scope_key=?',
                    (f"bot:{bot['id']}",),
                )
                self.assertEqual([tuple(r) for r in rows], [(24_800, 12_400, 12_400)])
                self.assertEqual([(o['code'], o['quantity']) for o in reversed(settled['orders'])
                                  if o['trade_date'] == feed.trade_date],
                                 [(CSI300, 12_400), (GOLD, 25_000), (BOND, 5_100)])
                self.assertEqual((settled['cash'], settled['settled_equity']), (9_541.62, 519_541.62))

    def test_dividend_receivable_survives_exit_without_funding_open(self):
        feed, bot = self._double_exit()
        feed.advance(previous={CSI300: 9.90})
        self._events(feed, dict(record_date='2026-12-21', ex_date='2026-12-22', pay_date='2026-12-24',
                                cash_div_per_10=5, plan_text='10派5.0'))
        for day in ('2026-12-22', '2026-12-23', '2026-12-24', '2026-12-25'):
            with self.subTest(day=day):
                self.assertEqual(feed.trade_date, day)
                bot = qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual(bot['last_run_date'], day)
                paid = day >= '2026-12-24'
                rows = self.db.execute('SELECT code,quantity FROM v2_quant_positions WHERE bot_id=?', (bot['id'],))
                self.assertEqual([tuple(r) for r in rows], [(BOND, 5_000)])
                self.assertEqual(bot['cash'], 19_544.12 if paid else 7_144.12)
                self.assertEqual(bot['settled_equity'], 519_544.12)
                records = self.db.execute(
                    'SELECT pay_date, entitled_qty, cash_credited, substr(cash_posted_at,1,10) '
                    'FROM v2_corp_actions_applied WHERE scope_key=?', (f"bot:{bot['id']}",),
                )
                self.assertEqual([tuple(r) for r in records],
                                 [('2026-12-24', 24_800, 12_400 if paid else 0, '2026-12-24' if paid else None)])
                history = self._etf_replay(feed, bot, credits_fen={'2026-12-24': 1_240_000})
                self.assertEqual(history['final_equity'], 519_544.12)
                feed.advance()

    def test_cross_batch_shares_and_dividend_use_registration_quantity(self):
        """A-02：开盘和收盘各只给一个分项，第二批不得按已折算数量重新登记。"""
        dates = dict(record_date='2026-12-18', ex_date='2026-12-21')
        cash = dict(dates, cash_div_per_10=5, pay_date='2026-12-22')
        for bonus, qty, share_price, combined in ((10, 50_000, 5.725, 5.475), (-5, 12_500, 22.90, 21.90)):
            shares = dict(dates, bonus_share_per_10=bonus)
            if bonus > 0:
                shares['share_listing_date'] = '2026-12-21'
            for shares_first in (True, False):
                with self.subTest(bonus=bonus, shares_first=shares_first):
                    feed, bot = self._etf_portfolio(CSI300)
                    bot_id = bot['id']
                    first, second = (shares, cash) if shares_first else (cash, shares)
                    feed.advance(previous={CSI300: share_price if shares_first else 10.95}, at='09:35:00')
                    self._events(feed, first)
                    opened = qa.sync_bot(self.db, bot_id, feed=feed)
                    self.assertEqual(opened['cash'], bot['cash'])
                    pos = qa._positions_locked(self.db, bot_id)[CSI300]
                    self.assertEqual(pos['quantity'], qty if shares_first else 25_000)
                    self.assertEqual(workbench_v2.quant_bot_receivable_dividend(self.db, bot_id, feed.trade_date),
                                     0 if shares_first else 12_500)

                    # 已落库的非零分项不得被下一次同步覆盖。
                    conflict = dict(first, bonus_share_per_10=5) if shares_first else dict(first, cash_div_per_10=4)
                    self._events(feed, conflict)
                    saved = _bot_ledger(self.db, bot_id)
                    with self.assertRaisesRegex(market_feed.MarketDataError, '同日权益.*冲突'):
                        qa.sync_bot(self.db, bot_id, feed=feed)
                    self.assertEqual(_bot_ledger(self.db, bot_id), saved)

                    feed.now_dt = feed.now_dt.replace(hour=15, minute=30)
                    bar = feed._bar(feed.trade_date, combined, combined, combined)
                    feed.bars_by_code[CSI300][-1] = bar
                    feed._quote(CSI300, bar)
                    self._events(feed, second)
                    closed = qa.sync_bot(self.db, bot_id, feed=feed)
                    pos = qa._positions_locked(self.db, bot_id)[CSI300]
                    self.assertEqual((pos['quantity'], pos['highest_price']), (qty, combined))
                    self.assertAlmostEqual(pos['avg_cost'], (250_062.50 - 12_500) / qty, places=8)
                    self.assertEqual((closed['cash'], closed['settled_equity']), (bot['cash'], bot['settled_equity']))
                    self.assertEqual(workbench_v2.quant_bot_receivable_dividend(self.db, bot_id, feed.trade_date), 12_500)
                    feed.advance()
                    self._events(feed, shares, cash)
                    paid = qa.sync_bot(self.db, bot_id, feed=feed)
                    self.assertEqual((paid['cash'], paid['settled_equity']), (bot['cash'] + 12_500, bot['settled_equity']))
                    rows = self.db.execute(
                        'SELECT pre_qty, entitled_qty, post_qty, bonus_per_10, cash_per_10, cash_credited '
                        'FROM v2_corp_actions_applied WHERE scope_key=?', (f'bot:{bot_id}',),
                    )
                    self.assertEqual([tuple(r) for r in rows], [(25_000, 25_000, qty, bonus, 5, 12_500)])

    def test_unknown_pay_date_stays_receivable_even_after_historical_requery(self):
        """A-02：未知发放日不能给国债买单融资，清仓后补发也不能冲掉历史应收。"""
        for evidence in (dict(pay_date=None), dict(record_date='2026-12-21')):
            with self.subTest(evidence=evidence):
                feed, bot = self._double_exit()
                bot_id = bot['id']
                feed.advance(previous={CSI300: 9.90})
                action = dict(evidence, ex_date=feed.trade_date, cash_div_per_10=5)
                self._events(feed, action)
                ex = qa.sync_bot(self.db, bot_id, feed=feed)
                self.assertEqual([(p['code'], p['quantity']) for p in ex['positions']], [(BOND, 5_000)])
                self.assertEqual((ex['cash'], ex['settled_equity']), (7_144.12, 519_544.12))
                self.assertEqual(workbench_v2.quant_bot_receivable_dividend(self.db, bot_id, feed.trade_date), 12_400)
                history = self._etf_replay(feed, ex)
                self.assertEqual(history['final_equity'], 519_544.12)
                feed.advance()
                self._events(feed, dict(action, pay_date='2026-12-24'))
                waiting = qa.sync_bot(self.db, bot_id, feed=feed)
                self.assertEqual(waiting['cash'], 7_144.12)
                feed.advance()
                paid = qa.sync_bot(self.db, bot_id, feed=feed)
                self.assertEqual((paid['cash'], paid['settled_equity']), (19_544.12, 519_544.12))
                self.assertEqual([workbench_v2.quant_bot_receivable_dividend(self.db, bot_id, day)
                                  for day in feed.days[-4:]], [0, 12_400, 12_400, 0])
                history = self._etf_replay(feed, paid, credits_fen={'2026-12-24': 1_240_000})
                self.assertEqual(history['final_equity'], 519_544.12)

    def test_unknown_listing_date_keeps_bonus_shares_unsellable(self):
        """R3-03：显式未知上市日的 10 送 10 只能卖出登记日原仓。"""
        feed, bot = self._double_exit()
        record = feed.trade_date
        feed.advance(previous={CSI300: 5.20})
        self._events(feed, dict(record_date=record, ex_date=feed.trade_date, bonus_share_per_10=10,
                                share_listing_date=None))
        exited = qa.sync_bot(self.db, bot['id'], feed=feed)
        row = self.db.execute(
            'SELECT share_listing_date, bonus_status, bonus_entitled_qty, bonus_posted_at, post_qty '
            'FROM v2_corp_actions_applied WHERE scope_key=? AND code=?', (f"bot:{bot['id']}", CSI300),
        ).fetchone()
        self.assertEqual(tuple(row), (None, 'scheduled', 24_800, None, 24_800))
        self.assertEqual([o['quantity'] for o in exited['orders']
                          if o['code'] == CSI300 and o['side'] == 'sell'], [24_800])
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot['id']))
        self.assertEqual(exited['unlisted_shares'], {CSI300: 24_800})
        self.assertEqual(exited['settled_equity'], 519_600.76)
        self.assertEqual(self._etf_replay(feed, exited)['final_equity'], 519_600.76)

    def test_unlisted_value_and_close_high_survive_listing_after_exit(self):
        """R3-04..05：原仓卖清后，按实际交付时间转出待上市份额并继承期间收盘高点。"""
        feed, bot = self._double_exit()
        bot_id = bot['id']
        record = feed.trade_date
        feed.advance(previous={CSI300: 5.20})
        listing = '2026-12-25'
        self._events(feed, dict(record_date=record, ex_date=feed.trade_date, bonus_share_per_10=10,
                                share_listing_date=listing))
        sql = 'SELECT bonus_highest_price FROM v2_corp_actions_applied WHERE scope_key=? AND code=?'
        for close, high in ((5.20, 5.725), (5.60, 5.725), (6.00, 6.00)):
            if close != 5.20:
                feed.advance({CSI300: close})
            waiting = qa.sync_bot(self.db, bot_id, feed=feed)
            self.assertEqual(waiting['last_run_date'], feed.trade_date)
            self.assertNotIn(CSI300, qa._positions_locked(self.db, bot_id))
            self.assertEqual(self.db.execute(sql, (f'bot:{bot_id}', CSI300)).fetchone()[0], high)
            self.assertEqual(waiting['settled_equity'], round(519_600.76 + (close - 5.20) * 24_800, 2))

        feed.advance({CSI300: 5.70})
        self.assertEqual(feed.trade_date, listing)
        self.assertEqual(workbench_v2.quant_bot_unlisted_shares(self.db, bot_id, listing), {CSI300: 24_800})
        before = qa.get_bot_detail(self.db, bot_id, feed=feed)
        self.assertEqual(before['equity'], 519_600.76 + 24_800 * 0.50)
        listed = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertEqual(listed['unlisted_shares'], {})
        pos = qa._positions_locked(self.db, bot_id)[CSI300]
        self.assertEqual((pos['opened_date'], pos['quantity'], pos['highest_price']), (listing, 24_800, 6.00))
        self.assertEqual(listed['settled_equity'], before['equity'])
        self.assertEqual(self._etf_replay(feed, listed)['final_equity'], before['equity'])

    def test_rebuilt_bonus_high_cannot_use_previous_holding_cycle(self):
        """R3-P0-06：前一轮 11.45 的高点不能为本轮送股重建仓的 5.725 作证。"""
        feed = EtfScenarioFeed(CSI300)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000,
                                         params=dict(max_positions=2, single_cap_pct=50, rebalance_days=20,
                                                     stop_loss_pct=6)), feed=feed)
        bot_id = bot['id']
        for close in (10.70, 11.45, 10.40, 10.40):
            feed.advance({CSI300: close})
            qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot_id))
        feed.advance({CSI300: 10.50})
        qa.sync_bot(self.db, bot_id, feed=feed, force_rebalance=True)
        feed.advance({CSI300: 10.60})
        qa.sync_bot(self.db, bot_id, feed=feed)
        opened = feed.trade_date
        feed.advance({CSI300: 9.60})
        qa.sync_bot(self.db, bot_id, feed=feed)
        record = feed.trade_date
        feed.advance(previous={CSI300: 4.80})
        self._events(feed, dict(record_date=record, ex_date=feed.trade_date, bonus_share_per_10=10,
                                share_listing_date='2026-12-14'))
        exited = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertEqual([o['side'] for o in reversed(exited['orders']) if o['code'] == CSI300],
                         ['buy', 'sell', 'buy', 'sell'])
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot_id))
        key = (f'bot:{bot_id}', CSI300)
        row = self.db.execute('SELECT bonus_opened_date, bonus_highest_price FROM v2_corp_actions_applied '
                              'WHERE scope_key=? AND code=?', key).fetchone()
        self.assertEqual(tuple(row), (opened, 5.30))
        feed.advance(at='09:35:00')
        # 注入仅旧周期能解释的高点，交付事务须回滚。恢复本轮高点后可重建。
        update = 'UPDATE v2_corp_actions_applied SET bonus_highest_price=? WHERE scope_key=? AND code=?'
        self.db.execute(update, (5.725, *key))
        with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*高点.*断层'):
            qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot_id))
        self.assertEqual(workbench_v2.quant_bot_unlisted_shares(self.db, bot_id, feed.trade_date),
                         exited['unlisted_shares'])
        self.db.execute(update, (5.30, *key))
        qa.sync_bot(self.db, bot_id, feed=feed)
        pos = qa._positions_locked(self.db, bot_id)[CSI300]
        self.assertEqual((pos['opened_date'], pos['highest_price']), (feed.trade_date, 5.30))

    def test_unlisted_shares_mark_to_market_and_join_or_rebuild_on_listing(self):
        """A-02：待上市的 10 送 10 计入净值，上市交付不依赖事件源重发或原仓存续。"""
        for exit_original in (False, True):
            with self.subTest(exit_original=exit_original):
                feed, before = self._double_exit() if exit_original else self._etf_portfolio(CSI300)
                qty, price = (24_800, 5.20) if exit_original else (25_000, 5.725)
                record = feed.trade_date
                feed.advance(previous={CSI300: price})
                ex_day, _, listing = _weekdays(feed.trade_date, 3)
                action = dict(record_date=record, ex_date=ex_day, bonus_share_per_10=10, share_listing_date=listing)
                self._events(feed, action)
                for day in _weekdays(ex_day, 3):
                    self.assertEqual(feed.trade_date, day)
                    # 同步只在除权日取得事件，独立历史回放始终保留当时已知的公告。
                    events = feed.stock_events if day == ex_day else market_feed.MarketFeed.stock_events.__get__(feed)
                    with mock.patch.object(feed, 'stock_events', events):
                        bot = qa.sync_bot(self.db, before['id'], feed=feed)
                    self.assertEqual(bot['last_run_date'], day)
                    listed = day == listing
                    locked = {} if listed else {CSI300: qty}
                    self.assertEqual(workbench_v2.quant_bot_unlisted_shares(self.db, bot['id'], day), locked)
                    self.assertEqual(bot['unlisted_shares'], locked)
                    positions = qa._positions_locked(self.db, bot['id'])
                    tradable = (0 if exit_original else qty) + (qty if listed else 0)
                    if tradable:
                        self.assertEqual(positions[CSI300]['quantity'], tradable)
                        self.assertAlmostEqual(positions[CSI300]['avg_cost'], 10.0025 / 2, places=8)
                    else:
                        self.assertNotIn(CSI300, positions)
                    sales = [(o['trade_date'], o['quantity']) for o in bot['orders']
                             if o['code'] == CSI300 and o['side'] == 'sell']
                    self.assertEqual(sales, [(ex_day, qty)] if exit_original else [])
                    expected = 519_600.76 if exit_original else before['settled_equity']
                    if day > ex_day:
                        expected += qty * (1 if exit_original else 2) * 0.01
                    self.assertEqual(bot['settled_equity'], expected)
                    history = self._etf_replay(feed, bot)
                    self.assertEqual(history['accounting_basis'], 'cash_and_share_ledger')
                    self.assertEqual(history['final_equity'], expected)
                    if not listed:
                        feed.advance({CSI300: round(price + 0.01, 3)})
                self.assertEqual(workbench_v2.quant_bot_unlisted_shares(self.db, bot['id'], ex_day), {CSI300: qty})

    def test_rebuilt_bonus_shares_match_first_sale_after_listing(self):
        """A-02 / B-01：重建仓继承除权前高点，首笔卖单仍应能用已归档的送股事实核验。"""
        feed, bot = self._double_exit()
        record = feed.trade_date
        feed.advance(previous={CSI300: 5.20})
        self._events(feed, dict(record_date=record, ex_date=feed.trade_date,
                                bonus_share_per_10=10, share_listing_date='2026-12-24'))
        exited = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertNotIn(CSI300, qa._positions_locked(self.db, bot['id']))
        self.assertEqual(exited['unlisted_shares'], {CSI300: 24_800})
        with mock.patch.object(feed, 'stock_events', market_feed.MarketFeed.stock_events.__get__(feed)):
            for _ in range(2):
                feed.advance()
                listed = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(listed['last_run_date'], '2026-12-24')
        self.assertEqual([(s['code'], s['side']) for s in listed['pending_signals'] if s['side'] == 'sell'],
                         [(CSI300, 'sell')])
        feed.advance()
        history = qa.run_portfolio_backtest(
            self.db, 'etf_rotation', params=bot['params'], initial_cash=bot['initial_cash'],
            start_date=bot['started_date'], end_date=feed.trade_date, slippage_bps=0, feed=feed,
        )
        sales = [(t['trade_date'], t['quantity'], t['price']) for t in reversed(history['recent_trades'])
                 if t['code'] == CSI300 and t['side'] == 'sell']
        self.assertEqual(sales, [('2026-12-22', 24_800, 5.20), ('2026-12-25', 24_800, 5.20)])
        self.assertEqual(history['final_equity'], 519_542.26)
        sold = qa.sync_bot(self.db, bot['id'], feed=feed)
        self._assert_fill_parity(history, sold, feed.trade_date)
        self.assertEqual(sold['settled_equity'], history['final_equity'])

    def _etf_ex_date(self, *, shrink=False, verified=True, adjusted=True):
        feed, before = self._etf_portfolio(CSI300)
        ex_price = 22.90 if shrink else 10.95
        if adjusted:
            # 前复权行情会同时改写建仓价和历史高点，账本仍保留真实成交价。
            for bar in feed.bars_by_code[CSI300]:
                for key in ('open', 'high', 'low', 'close', 'previous_close'):
                    if adjusted == 'proportional':
                        bar[key] = round(bar[key] * (11.45 - 0.50) / 11.45, 3)
                    else:
                        bar[key] = round(bar[key] * 2 if shrink else bar[key] - 0.50, 3)
                bar['price_basis'] = 'qfq'
        feed.advance(previous={CSI300: ex_price})
        action = dict(ex_date=feed.trade_date, plan_text='10缩5' if shrink else '10派5.0',
                      cash_div_per_10=0 if shrink else 5.0, bonus_share_per_10=-5.0 if shrink else 0)
        self._events(feed, action, verified=verified)
        return feed, before

    def test_legacy_paid_dividend_is_not_receivable_before_or_after_migration(self):
        """R3-02 / R3-P1-13：旧账已付股息不能重复计入应收，补齐过账信息也不能再派一次。"""
        feed, before = self._etf_ex_date(adjusted=False)
        bot_id = before['id']
        paid = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertEqual(paid['cash'], before['cash'] + 12_500)
        # 保留实际入账后的现金和持仓，只按旧版字段重建流水。
        scope = f'bot:{bot_id}'
        stamp = feed.trade_date + ' 15:30:00'
        self.db.execute(
            'INSERT OR REPLACE INTO v2_corp_actions_applied '
            '(scope_key, code, ex_date, cash_per_10, pre_qty, post_qty, cash_credited, applied_at) '
            'VALUES (?, ?, ?, 5, 25000, 25000, 12500, ?)', (scope, CSI300, feed.trade_date, stamp),
        )
        sql = 'SELECT cash_credited, cash_posted_at, entitled_qty FROM v2_corp_actions_applied WHERE scope_key=?'
        self.assertEqual(tuple(self.db.execute(sql, (scope,)).fetchone()), (12_500, None, None))
        self.assertEqual(workbench_v2.quant_bot_receivable_dividend(self.db, bot_id, feed.trade_date), 0)

        workbench_v2.invalidate_v2_schema_cache(self.db.execute('PRAGMA database_list').fetchone()['file'])
        workbench_v2.ensure_v2_schema(self.db, feed=feed)
        self.assertEqual(tuple(self.db.execute(sql, (scope,)).fetchone()), (12_500, stamp, 25_000))
        self.assertEqual(workbench_v2.quant_bot_receivable_dividend(self.db, bot_id, feed.trade_date), 0)
        feed.advance()
        resumed = qa.sync_bot(self.db, bot_id, feed=feed)
        self.assertEqual(resumed['last_run_date'], feed.trade_date)
        self.assertEqual((resumed['cash'], resumed['settled_equity']), (paid['cash'], before['settled_equity']))

    def test_verified_etf_dividend_and_reverse_split_preserve_equity(self):
        """P0-02：权益入账先于收盘估值与吊灯，高点和成本都要换算。"""
        for shrink, adjusted in ((False, True), (True, True), (True, False), (False, 'proportional')):
            with self.subTest(shrink=shrink, adjusted=adjusted):
                feed, before = self._etf_ex_date(shrink=shrink, adjusted=adjusted)
                key = (before['id'], CSI300)
                sql = 'SELECT * FROM v2_quant_positions WHERE bot_id=? AND code=?'
                old = self.db.execute(sql, key).fetchone()
                self.assertEqual((old['quantity'], old['highest_price']), (25_000, 11.45))
                qty, high, credit = (12_500, 22.90, 0) if shrink else (25_000, 10.95, 12_500)
                ex_day = feed.trade_date
                for offset in range(2):
                    if offset:
                        feed.advance()
                    bot = qa.sync_bot(self.db, before['id'], feed=feed)
                    self.assertEqual(bot['last_run_date'], feed.trade_date)
                    self.assertEqual(bot['settled_equity'], before['settled_equity'])
                    self.assertEqual(bot['cash'], before['cash'] + credit)
                    self.assertEqual(bot['pending_signals'], [])
                    self.assertEqual(bot['orders'], before['orders'])
                    pos = self.db.execute(sql, key).fetchone()
                    self.assertEqual((pos['quantity'], pos['highest_price']), (qty, high))
                    self.assertAlmostEqual(pos['avg_cost'], (old['avg_cost'] * 25_000 - credit) / qty, places=8)
                    self.assertEqual(pos['stop_price'], 17.60 if shrink else 8.30)
                records = self.db.execute(
                    'SELECT ex_date, pre_qty, post_qty, cash_credited FROM v2_corp_actions_applied '
                    'WHERE scope_key=? AND code=?', (f"bot:{bot['id']}", CSI300),
                )
                self.assertEqual([tuple(r) for r in records], [(ex_day, 25_000, qty, credit)])

    def test_applied_actions_resume_without_source_on_proportional_and_raw_history(self):
        """B-01 / P1-R2-02：次日只有归档权益可用，比例前复权买价与真实买价须分别核验。"""
        for shrink, adjusted in ((False, 'proportional'), (True, False)):
            with self.subTest(shrink=shrink, adjusted=adjusted):
                feed, before = self._etf_ex_date(shrink=shrink, adjusted=adjusted)
                bot_id = before['id']
                ex_day = feed.trade_date
                applied = qa.sync_bot(self.db, bot_id, feed=feed)
                qty, high, credit = (12_500, 22.90, 0) if shrink else (25_000, 10.95, 12_500)
                buy = next(o for o in before['orders'] if o['code'] == CSI300)
                bar = next(b for b in feed.bars_by_code[CSI300] if b['date'] == buy['trade_date'])
                self.assertEqual((bar['price_basis'], bar['open']), ('raw', 10) if shrink else ('qfq', 9.563))
                self.assertEqual(applied['last_run_date'], ex_day)
                sql = 'SELECT ex_date, pre_qty, post_qty, cash_credited FROM v2_corp_actions_applied WHERE scope_key=?'
                self.assertEqual([tuple(r) for r in self.db.execute(sql, (f'bot:{bot_id}',))],
                                 [(ex_day, 25_000, qty, credit)])
                feed.advance()
                feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
                self.assertFalse(feed.stock_events(CSI300)['_bonus_ok'])
                resumed = qa.sync_bot(self.db, bot_id, feed=feed)
                self.assertEqual(resumed['last_run_date'], feed.trade_date)
                self.assertEqual((resumed['cash'], resumed['settled_equity']),
                                 (before['cash'] + credit, before['settled_equity']))
                self.assertEqual(resumed['orders'], before['orders'])
                self.assertEqual(resumed['pending_signals'], [])
                pos = qa._positions_locked(self.db, bot_id)[CSI300]
                self.assertEqual((pos['quantity'], pos['highest_price']), (qty, high))

    def test_offsetting_etf_gaps_outside_buy_window_cannot_use_aggregate_nav(self):
        """R3-P0-07：两只 ETF 均无窗口内买价，正负各一万元的断层不能相互抵销。"""
        feed = EtfScenarioFeed(GOLD, CSI300)
        feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000,
                                         params=dict(max_positions=2, single_cap_pct=50)), feed=feed)
        feed.advance({CSI300: 10}, opens={CSI300: 9.95})
        qa.sync_bot(self.db, bot['id'], feed=feed)
        feed.advance()
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        qty = {p['code']: p['quantity'] for p in bot['positions']}
        self.assertEqual(qty, {GOLD: 25_000, CSI300: 25_000})
        self.assertEqual(bot['settled_equity'] - bot['cash'], 500_000)

        previous = {GOLD: 10.40, CSI300: 9.60}
        feed.advance(previous=previous, at='09:35:00')
        for code in qa.CORE_ETF_NAMES:
            feed.bars_by_code[code] = feed.bars_by_code[code][-2:]
        for code, price in previous.items():
            feed.bars_by_code[code][0] = dict(feed._bar(bot['last_run_date'], price, price, price), price_basis='qfq')
        panel = qa._load_etf_panel(feed, limit=250)
        self.assertLess(max(o['trade_date'] for o in bot['orders']), panel.dates[0])
        self.assertEqual(sum(n * panel.series[c].close[0] for c, n in qty.items()), 500_000)
        saved = _bot_ledger(self.db, bot['id'])
        with self.assertRaisesRegex(market_feed.MarketDataError, r'缺少历史成交或市值依据.*未核实.*断层'):
            qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(_bot_ledger(self.db, bot['id']), saved)

    def test_small_bond_gap_is_not_hidden_by_large_holding_tolerance(self):
        """B-01：买入日已滚出窗口，100 份国债的 10 元断层不能借用万份大仓的容差。"""
        feed = EtfScenarioFeed(CSI300)
        for bar in feed.bars_by_code[CSI300]:
            for key in ('previous_close', 'open', 'close', 'high', 'low'):
                bar[key] = round(bar[key] / 10, 3)
        feed._quote(CSI300, feed.bars_by_code[CSI300][-1])
        feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=25_000,
                                         params=dict(max_positions=2, single_cap_pct=50)), feed=feed)
        for _ in range(2):
            feed.advance()
            bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual({p['code']: p['quantity'] for p in bot['positions']}, {BOND: 100, CSI300: 12_500})
        feed.advance(previous={BOND: 99.90}, at='09:35:00')
        for code in qa.CORE_ETF_NAMES:
            feed.bars_by_code[code] = feed.bars_by_code[code][-2:]
        feed.bars_by_code[BOND][0] = dict(feed._bar(bot['last_run_date'], 99.90, 99.90, 99.90), price_basis='qfq')
        saved = _bot_ledger(self.db, bot['id'])
        with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.511010.*市值.*断层'):
            qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(_bot_ledger(self.db, bot['id']), saved)

    def test_qfq_bond_chart_never_reapplies_split_or_dividend(self):
        """P0-R2-01 / B-02：国债除权前后经济价值不变，两种价格口径都只能扣一次建仓费。"""
        for price, action, qty, fee in ((200, dict(bonus_share_per_10=-5), 2_400, 120),
                                        (99, dict(cash_div_per_10=10), 5_000, 123.75)):
            for basis in ('qfq', 'raw'):
                with self.subTest(price=price, basis=basis):
                    feed = EtfScenarioFeed()
                    start = feed.trade_date
                    for _ in range(13):
                        feed.advance()
                    feed.advance(previous={BOND: price})
                    if basis == 'qfq':
                        for bar in feed.bars_by_code[BOND]:
                            bar.update(feed._bar(bar['date'], price, price, price), price_basis='qfq')
                    events = feed.stock_events
                    feed.stock_events = lambda code: (
                        dict(events(code), corporate_actions=[dict(action, ex_date=feed.trade_date)])
                        if code == BOND else events(code)
                    )
                    history = qa.run_portfolio_backtest(
                        self.db, 'etf_rotation', initial_cash=500_000, start_date=start, end_date=feed.trade_date,
                        slippage_bps=0, feed=feed,
                    )
                    self.assertFalse(history['incomplete_open_evidence'])
                    self.assertEqual(history['trade_count'], 1)
                    buy, = history['recent_trades']
                    self.assertEqual((buy['code'], buy['side']), (BOND, 'buy'))
                    if basis == 'qfq':
                        self.assertEqual(buy['open_evidence'], 'adjusted_chart')
                        self.assertEqual((buy['quantity'], buy['price'], buy['fee']), (qty, price, fee))
                        self.assertEqual(history['accounting_basis'], 'total_return_reinvested')
                        self.assertEqual(history['final_equity'], 500_000 - fee)
                    else:
                        self.assertEqual(buy['open_evidence'], 'raw')
                        self.assertEqual((buy['quantity'], buy['price'], buy['fee']), (4_900, 100, 122.50))
                        self.assertEqual(history['accounting_basis'], 'cash_and_share_ledger')
                        self.assertEqual(history['final_equity'], 499_877.50)

    def _write_etf_research(self, feed, *factor_changes):
        with closing(sqlite3.connect(self.research_path)) as db, db:
            research_history._setup(db)
            db.execute("INSERT INTO build_state VALUES (1, 0, 'ready', '', 'dividend')")
            for code, _, _ in qa.CORE_ETFS:
                for b in feed.bars_by_code[code]:
                    factor = math.prod(scale for day, scale in factor_changes if code == CSI300 and b['date'] >= day)
                    db.execute(research_history.INSERT_BAR, (
                        b['date'], code, b['open'], b['high'], b['low'], b['close'], b['previous_close'],
                        b['close'] * factor, factor, b['volume'] * b['close'], b['volume'], 1, None, None, 1, 0,
                    ))

    def test_stock_backtest_and_quant_overview_skip_410_stock_events(self):
        """混合研究面板上，个股回测和量化总览均不得预取普通股票的权益接口。"""
        feed = EtfScenarioFeed(CSI300)
        self._write_etf_research(feed)
        with closing(sqlite3.connect(self.research_path)) as db, db:
            db.executemany(research_history.INSERT_BAR, (
                (day, f'sh.{600000 + i}', 10, 10.1, 9.9, 10, 10, 10, 1, 10_000_000, 1_000_000, 1, 10, 1, 1, 0)
                for i in range(410) for day in feed.days
            ))
        with mock.patch.object(feed, 'stock_events', wraps=feed.stock_events) as events:
            history = qa.run_portfolio_backtest(self.db, 'adaptive_alpha', feed=feed, include_stress=True)
            self.assertEqual((history['data_source'], history['covered_symbol_count']), ('research_sqlite', 410))
            events.assert_not_called()
            qa.invalidate_quant_caches()
            overview = live_http.dispatch(self.db, 'GET', '/api/v2/quant/overview', {}, {}, feed=feed)
            cards = {card['id']: card for card in overview['strategies']}
            self.assertEqual(set(cards), set(qa.STRATEGY_BY_ID))
            for sid, card in cards.items():
                self.assertEqual(card['status'], 'ready', sid)
                self.assertEqual(card['metrics']['data_source'], 'research_sqlite', sid)
                self.assertEqual(card['metrics']['covered_symbol_count'], 6 if sid == 'etf_rotation' else 410, sid)
            self.assertLessEqual({call.args[0] for call in events.call_args_list}, set(qa.CORE_ETF_NAMES))

    def _assert_unchanged_etf_prefix(self, feed, bot, cutoff, *, same_basis=True):
        def replay(end):
            history = qa.run_portfolio_backtest(
                self.db, 'etf_rotation', params=bot['params'], initial_cash=bot['initial_cash'],
                start_date=bot['started_date'], end_date=end, slippage_bps=0, feed=feed,
            )
            self.assertEqual(history['data_source'], 'research_sqlite')
            self.assertEqual((history['period_start'], history['period_end']), (bot['started_date'], end))
            self.assertEqual(len(history['recent_trades']), history['trade_count'])
            self.assertGreater(history['trade_count'], 0)
            return history

        short = replay(cutoff)
        extended = replay(feed.trade_date)
        self.assertEqual([t for t in extended['recent_trades'] if t['trade_date'] <= cutoff], short['recent_trades'])
        self.assertEqual([p for p in extended['equity_curve'] if p['date'] <= cutoff], short['equity_curve'])
        if same_basis:
            self.assertEqual(extended['accounting_basis'], short['accounting_basis'])
        else:
            # 延长后在 cutoff 之后才出现未报分红跳变，整段诚实降级为复权口径，但不改写任何前缀成交与净值。
            self.assertEqual(short['accounting_basis'], 'cash_and_share_ledger')
            self.assertEqual(extended['accounting_basis'], 'total_return_reinvested')
        return short

    def test_future_qfq_bar_cannot_rewrite_raw_ex_date_sale(self):
        """N-01 / R3-P1-11：原价缩股卖出已经生效，未来前复权行情不能迫使历史改用再投资口径。"""
        feed, bot = self._double_exit()
        feed.advance(previous={CSI300: 20.80})
        ex_day = feed.trade_date
        self._events(feed, dict(ex_date=ex_day, bonus_share_per_10=-5, plan_text='10缩5'))
        settled = qa.sync_bot(self.db, bot['id'], feed=feed)
        feed.advance()
        feed.bars_by_code[CSI300][-1]['price_basis'] = 'qfq'

        def replay(end):
            return qa.run_portfolio_backtest(
                self.db, 'etf_rotation', params=bot['params'], initial_cash=bot['initial_cash'],
                start_date=bot['started_date'], end_date=end, slippage_bps=0, feed=feed,
            )

        prefix = replay(ex_day)
        self.assertEqual(prefix['accounting_basis'], 'cash_and_share_ledger')
        fills = self._assert_fill_parity(prefix, settled, ex_day)
        self.assertEqual([(t['open_evidence'], t['quantity'], t['price']) for t in fills
                          if t['code'] == CSI300 and t['trade_date'] == ex_day and t['side'] == 'sell'],
                         [('raw', 12_400, 20.80)])
        with self.assertRaisesRegex(market_feed.MarketDataError,
                                    rf'sh\.510300.*{feed.trade_date}.*行情不再是原始价格.*已核实的份额账本'):
            replay(feed.trade_date)

    def test_first_future_event_or_missing_event_cannot_switch_prefix_basis(self):
        """N-01：同一组原始日线和研究因子，只延长一天，跨过首笔分红的生效日。"""
        feed, bot = self._etf_portfolio(CSI300)
        feed.advance()
        cutoff = feed.trade_date
        feed.advance(previous={CSI300: 10.95})
        self._write_etf_research(feed, (feed.trade_date, 11.45 / 10.95))
        for reported in (False, True):
            with self.subTest(reported=reported):
                actions = [dict(ex_date=feed.trade_date, cash_div_per_10=5)] if reported else []
                self._events(feed, *actions)
                short = self._assert_unchanged_etf_prefix(feed, bot, cutoff, same_basis=reported)
                self.assertEqual(short['final_equity'], 536_127.50)

    def test_later_dividend_cannot_rewrite_chandelier_sale_with_missing_earlier_event(self):
        """N-01：研究因子包含两次派现，事件源仅覆盖第二次时也不得改写首次退出。"""
        feed, bot = self._etf_ex_date(adjusted=False)
        first = feed.trade_date
        feed.advance({CSI300: 10})
        feed.advance()
        cutoff = feed.trade_date
        feed.advance(previous={CSI300: 9.50})
        self._write_etf_research(feed, (first, 11.45 / 10.95), (feed.trade_date, 10 / 9.50))
        for complete in (False, True):
            with self.subTest(complete=complete):
                dates = [first, feed.trade_date] if complete else [feed.trade_date]
                self._events(feed, *(dict(ex_date=d, cash_div_per_10=5) for d in dates))
                short = self._assert_unchanged_etf_prefix(feed, bot, cutoff)
                fills = [t for t in reversed(short['recent_trades']) if t['trade_date'] == cutoff]
                self.assertEqual([(t['code'], t['side']) for t in fills], [(CSI300, 'sell'), (BOND, 'buy')])
                self.assertIn('吊灯', fills[0]['reason'])
                self.assertEqual(fills[0]['quantity'], 25_000 if complete else 26_142)
                self.assertEqual(short['accounting_basis'],
                                 'cash_and_share_ledger' if complete else 'total_return_reinvested')

    def test_dividend_then_chandelier_sale_matches_research_to_the_cent(self):
        """B-02：研究库复权只供指标使用，现金分红不能变成再投资份额。"""
        feed, before = self._etf_ex_date(adjusted=False)
        ex_day = feed.trade_date
        bot = qa.sync_bot(self.db, before['id'], feed=feed)
        self.assertEqual(bot['cash'], before['cash'] + 12_500)
        feed.advance({CSI300: 10})
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        sells = [s for s in bot['pending_signals'] if s['side'] == 'sell']
        self.assertEqual([s['code'] for s in sells], [CSI300])
        self.assertIn('吊灯', sells[0]['reason'])
        feed.advance()
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self._write_etf_research(feed, (ex_day, 11.45 / 10.95))
        history = self._etf_replay(feed, bot, credits_fen={ex_day: 1_250_000})
        self.assertEqual(history['data_source'], 'research_sqlite')
        self.assertEqual(history['accounting_basis'], 'cash_and_share_ledger')
        trades = [t for t in reversed(history['recent_trades']) if t['code'] == CSI300]
        self.assertEqual([(t['side'], t['quantity'], t['price'], t['amount'], t['fee']) for t in trades],
                         [('buy', 25_000, 10, 250_000, 62.50), ('sell', 25_000, 10, 250_000, 62.50)])
        self.assertEqual(trades[-1]['pnl'], 12_375)
        self.assertEqual(history['recent_trades'][0]['cash_after_fen'], 224_750)
        self.assertEqual((bot['cash'], bot['settled_equity']), (2_247.50, 512_247.50))
        self.assertEqual(history['final_equity'], bot['settled_equity'])

    def test_bond_top_up_at_higher_open_is_not_a_basis_gap(self):
        feed, bot = self._etf_portfolio(CSI300)
        feed.advance({CSI300: 10.40})
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual([(s['code'], s['side']) for s in bot['pending_signals']], [(CSI300, 'sell'), (BOND, 'buy')])
        feed.advance(opens={BOND: 100.05}, closes={BOND: 100})
        feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
        # 日线尚未包含补仓高点，开盘报价可独立证明成交价。
        feed.bars_by_code[BOND][-1].update(open=100, high=100.005)
        settled = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(settled['last_run_date'], feed.trade_date)
        self.assertEqual([(o['code'], o['exec_price']) for o in settled['orders']
                          if o['trade_date'] == feed.trade_date and o['side'] == 'buy'], [(BOND, 100.05)])
        self.assertEqual(settled['settled_equity'], settled['cash'] + 100 * settled['positions'][0]['quantity'])

    def test_bond_resume_skipped_sessions_and_high_outside_chart_window(self):
        """B-01：按归档日核对市值，滚动窗口外的历史高点不应阻止日结。"""
        for skipped in (1, 2, 251):
            with self.subTest(skipped=skipped):
                feed = EtfScenarioFeed(start='2025-06-02' if skipped > 250 else '2026-06-01')
                feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
                bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000), feed=feed)
                feed.advance({BOND: 101 if skipped > 250 else 100})
                opened = qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual([(o['code'], o['quantity']) for o in opened['orders']], [(BOND, 4_900)])
                for i in range(1, skipped + 2):
                    price = 100 if skipped > 250 else round(100 + i / 10, 2)
                    feed.advance({BOND: price})
                if skipped > 250:
                    panel = qa._load_etf_panel(feed, limit=250)
                    self.assertLess(opened['orders'][0]['trade_date'], panel.dates[0])
                    self.assertLess(max(panel.series[BOND].high), 101)
                settled = qa.sync_bot(self.db, bot['id'], feed=feed)
                self.assertEqual(settled['last_run_date'], feed.trade_date)
                self.assertEqual(settled['orders'], opened['orders'])
                self.assertEqual(settled['settled_equity'], 9_877.50 + 4_900 * price)

    def test_unverified_etf_basis_gap_stops_settlement_without_writes(self):
        """P0-02：未核实的原始昨收断点和前复权高点断层均不得变成真实亏损。"""
        for adjusted in (False, True, 'lagging', 'lagging_without_bar'):
            with self.subTest(adjusted=adjusted):
                feed, before = self._etf_ex_date(verified=False, adjusted=adjusted is True)
                bot_id = before['id']
                self.assertEqual({p['code'] for p in before['positions']}, {CSI300, BOND})
                reason = r'sh\.510300.*未核实.*断层'
                if adjusted in ('lagging', 'lagging_without_bar'):
                    for bar in feed.bars_by_code[CSI300]:
                        bar['price_basis'] = 'qfq'
                    if adjusted == 'lagging_without_bar':
                        feed.bars_by_code[CSI300].pop()
                        reason = r'sh\.510300.*昨收报价与历史日线.*未核实.*断层'
                saved = _bot_ledger(self.db, bot_id)
                with self.assertRaisesRegex(market_feed.MarketDataError, reason):
                    qa.sync_bot(self.db, bot_id, feed=feed)
                self.assertEqual(_bot_ledger(self.db, bot_id), saved)
                state = self.db.execute('SELECT cash, last_run_date FROM v2_quant_bots WHERE id=?', (bot_id,)).fetchone()
                self.assertEqual(tuple(state), (before['cash'], before['last_run_date']))
                self.assertIsNone(self.db.execute('SELECT 1 FROM v2_corp_actions_applied WHERE scope_key=?',
                                                  (f'bot:{bot_id}',)).fetchone())

    def test_unheld_core_etf_dividend_parity_on_create_and_sync(self):
        """Fix-3 P1-1：未持仓核心 ETF 除权/分红后，create_bot 与 sync_bot 的选股均与回测 100% 一致且不误记账。"""
        # 1) create_bot 路径：CSI500 在创建日发生 10 送 10 原价折半，但复权动量排第一。
        feed = EtfScenarioFeed(GOLD, CSI300)
        bars_500 = feed.bars_by_code[CSI500]
        n = len(bars_500)
        for i, b in enumerate(bars_500[:-1]):
            close = round(7.0 + 0.025 * i, 3)
            prev = round(7.0 + 0.025 * (i - 1), 3) if i else close
            b.update(feed._bar(b['date'], prev, prev, close))
        ex_day = feed.trade_date
        prior_500 = bars_500[-2]['close']
        ex_ref = workbench_v2._ex_right_price(prior_500, 10.0, 0.0, 3)
        bars_500[-1].update(feed._bar(ex_day, ex_ref, ex_ref, round(ex_ref + 0.05, 3)))
        feed._quote(CSI500, bars_500[-1])
        self._events(feed, dict(ex_date=ex_day, bonus_share_per_10=10.0, cash_div_per_10=0.0), target=CSI500)

        params = dict(max_positions=2, rebalance_days=5, single_cap_pct=50, stop_loss_pct=12)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000, params=params), feed=feed)
        bt = qa.run_portfolio_backtest(
            self.db, 'etf_rotation', params=bot['params'], initial_cash=500_000,
            start_date=feed.days[-30], end_date=ex_day, slippage_bps=0, feed=feed,
        )
        bot_buys = [s['code'] for s in bot['pending_signals'] if s['side'] == 'buy']
        bt_buys = [s['code'] for s in bt['current_signals']]
        self.assertIn(CSI500, bot_buys)
        self.assertEqual(bot_buys, bt_buys)
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM v2_corp_actions_applied WHERE scope_key=?", (f"bot:{bot['id']}",)).fetchone()[0],
            0,
        )

        # 2) sync_bot 路径：持仓为 GOLD+CSI300，调仓日收盘时未持仓的 CSI500 发生 10 派 10 除息但复权动量最强。
        feed2 = EtfScenarioFeed(GOLD, CSI300)
        bot2 = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000, params=params), feed=feed2)
        self.assertEqual({s['code'] for s in bot2['pending_signals']}, {GOLD, CSI300})
        feed2.advance()
        bot2 = qa.sync_bot(self.db, bot2['id'], feed=feed2)
        self.assertEqual({p['code'] for p in bot2['positions']}, {GOLD, CSI300})
        for step in range(1, 4):
            feed2.advance({
                CSI500: round(5.0 + 0.05 * step, 3),
                CSI300: round(10.0 - 0.15 * step, 3),
            })
            bot2 = qa.sync_bot(self.db, bot2['id'], feed=feed2)
        # 第 5 个交易日到达调仓周期，CSI300 跌破动量转负出局，未持仓的 CSI500 除息 10 派 10（每股派 1.00 元），
        # 原价跳低 18% 但复权后稳步上涨排第二，若未预取全 6 只核心 ETF 除权事件则会被误判为负动量落选。
        prior_close = feed2.bars_by_code[CSI500][-1]['close']
        ex_px = workbench_v2._ex_right_price(prior_close, 0.0, 10.0, 3)
        feed2.advance(
            {CSI500: round(ex_px + 0.05, 3), CSI300: 9.40},
            previous={CSI500: ex_px},
        )
        ex_day2 = feed2.trade_date
        self._events(feed2, dict(ex_date=ex_day2, bonus_share_per_10=0.0, cash_div_per_10=10.0), target=CSI500)
        bot2 = qa.sync_bot(self.db, bot2['id'], feed=feed2)
        bt2 = qa.run_portfolio_backtest(
            self.db, 'etf_rotation', params=bot2['params'], initial_cash=500_000,
            start_date=feed2.days[-30], end_date=ex_day2, slippage_bps=0, feed=feed2,
        )
        pending_buys2 = [s['code'] for s in bot2['pending_signals'] if s['side'] == 'buy']
        bt_target_codes2 = [s['code'] for s in bt2['current_signals']]
        self.assertIn(CSI500, pending_buys2)
        self.assertIn(CSI500, bt_target_codes2)
        # 未持仓 ETF 绝不能被误记入 v2_corp_actions_applied。
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM v2_corp_actions_applied WHERE scope_key=? AND code=?",
                (f"bot:{bot2['id']}", CSI500),
            ).fetchone()[0],
            0,
        )

    def test_two_held_etfs_over_250_and_640_sessions_do_not_stall(self):
        """Fix-3 P1-2：连续持有 2 只 ETF 超过 250 及 640 个交易日不再卡死，且未核实价格断层仍严格拦截。"""
        # Subtest A：连续持有 2 只 ETF 超过 250 个交易日（自动升级至 limit=640 覆盖建仓日）。
        feed = EtfScenarioFeed(GOLD, CSI300, start='2025-05-01')
        feed.stock_events = market_feed.MarketFeed.stock_events.__get__(feed)
        params = dict(max_positions=2, rebalance_days=60, single_cap_pct=50, stop_loss_pct=20)
        bot = qa.create_bot(self.db, dict(strategy_id='etf_rotation', initial_cash=500_000, params=params), feed=feed)
        feed.advance()
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual({p['code'] for p in bot['positions']}, {GOLD, CSI300})
        opened_day = bot['positions'][0]['opened_date']

        for i in range(1, 259):
            feed.advance({GOLD: round(10.0 + i * 0.002, 3), CSI300: round(10.0 + i * 0.002, 3)})
        bot = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(bot['last_run_date'], feed.trade_date)
        self.assertEqual({p['code'] for p in bot['positions']}, {GOLD, CSI300})
        panel_250 = qa._load_etf_panel(feed, limit=250)
        panel_640 = qa._load_etf_panel(feed, limit=640)
        self.assertLess(opened_day, panel_250.dates[0])
        self.assertGreaterEqual(opened_day, panel_640.dates[0])

        # 第 260 日正常推进：last_run_date 虽在 250 窗口内，但 opened_date 在外；sync_bot 自动升级 640 不卡死。
        feed.advance({GOLD: round(10.0 + 259 * 0.002, 3), CSI300: round(10.0 + 259 * 0.002, 3)})
        settled_260 = qa.sync_bot(self.db, bot['id'], feed=feed)
        self.assertEqual(settled_260['last_run_date'], feed.trade_date)
        self.assertEqual({p['code'] for p in settled_260['positions']}, {GOLD, CSI300})

        # Subtest B：连续持有 2 只 ETF 超过最大 640 日窗口，由昨日正式净值与连续日K锚定；制造未核实断层仍拦截。
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO trading_calendar(day, is_open, source, updated_at) "
                "VALUES (?, 1, 'test', '2026-01-01 00:00:00')",
                ((d,) for d in _weekdays('2023-06-01', 900)),
            )
        feed_long = EtfScenarioFeed(GOLD, CSI300, start='2023-06-01')
        feed_long.stock_events = market_feed.MarketFeed.stock_events.__get__(feed_long)
        bot_long = qa.create_bot(
            self.db, dict(strategy_id='etf_rotation', initial_cash=500_000, params=params), feed=feed_long
        )
        feed_long.advance()
        bot_long = qa.sync_bot(self.db, bot_long['id'], feed=feed_long)
        self.assertEqual({p['code'] for p in bot_long['positions']}, {GOLD, CSI300})
        opened_long = bot_long['positions'][0]['opened_date']

        # 快速推进至第 638 个交易日（仍在 640 窗口内），同步建立正式净值，再跨过 640 窗口逐日同步至第 645 天。
        for i in range(1, 638):
            feed_long.advance({GOLD: round(10.0 + i * 0.002, 3), CSI300: round(10.0 + i * 0.002, 3)})
        bot_long = qa.sync_bot(self.db, bot_long['id'], feed=feed_long)
        self.assertEqual(bot_long['last_run_date'], feed_long.trade_date)
        for i in range(638, 645):
            feed_long.advance({GOLD: round(10.0 + i * 0.002, 3), CSI300: round(10.0 + i * 0.002, 3)})
            bot_long = qa.sync_bot(self.db, bot_long['id'], feed=feed_long)
            self.assertEqual(bot_long['last_run_date'], feed_long.trade_date)
        panel_max = qa._load_etf_panel(feed_long, limit=640)
        self.assertLess(opened_long, panel_max.dates[0])
        self.assertEqual(len(panel_max.dates), 640)
        self.assertEqual({p['code'] for p in bot_long['positions']}, {GOLD, CSI300})

        # 负例：超最大窗口后若出现未核实的昨收断层，仍须严格拦截且账本 0 写入。
        feed_long.advance(previous={CSI300: 9.00})
        saved = _bot_ledger(self.db, bot_long['id'])
        with self.assertRaisesRegex(market_feed.MarketDataError, r'sh\.510300.*未核实.*断层'):
            qa.sync_bot(self.db, bot_long['id'], feed=feed_long)
        self.assertEqual(_bot_ledger(self.db, bot_long['id']), saved)

    def test_drawdown_brake_full_position_trim_deferral_and_idempotency_parity(self):
        """03: 满仓无空位触及 15% 组合回撤保护时，非调仓日减半续持、跌停顺延次日补减、连续触线幂等，且 open-v2 与零滑点回测逐笔按分一致。"""
        base = QuantFakeFeed()
        days = _weekdays(base.trade_date, 45)
        params = {
            'market_filter': False,
            'max_positions': 2,
            'single_cap_pct': 50.0,
            'rebalance_days': 20,
            'stop_loss_pct': 35.0,
            'max_drawdown_stop_pct': 15.0,
        }

        def _clone_feed_at(day_str: str, hms: str, bars_map: dict[str, list[dict]]) -> QuantFakeFeed:
            f = QuantFakeFeed()
            f.days = [b['date'] for b in bars_map[qa.BENCHMARK_CODE]]
            f.trade_date = day_str
            f.now_dt = datetime.fromisoformat(f'{day_str}T{hms}+08:00')
            f.bars_by_code = {c: [dict(b) for b in bs] for c, bs in bars_map.items()}
            for code, bs in f.bars_by_code.items():
                last = bs[-1]
                prev = bs[-2]
                lo, hi = market_feed.calc_price_limits(code, prev['close'], day=day_str)
                f.quotes[code].update(
                    trade_date=day_str,
                    quote_at=f'{day_str} {hms}',
                    open=last['open'],
                    high=last['high'],
                    low=last['low'],
                    price=last['close'],
                    prev_close=prev['close'],
                    limit_down=lo,
                    limit_up=hi,
                    volume_lots=last['volume'],
                    turnover_rate=last['turnover_rate'],
                    tradable=True,
                )
            return f

        bars_t0 = {c: [dict(b) for b in bs] for c, bs in base.bars_by_code.items()}
        for c, bs in bars_t0.items():
            q0 = base.quotes[c]
            bs[-1].update(pe_ttm=q0['pe_dynamic'], pb=q0['pb'], roe=q0['roe'])

        feed_t0 = _clone_feed_at(base.trade_date, '20:30:00', bars_t0)
        bot = qa.create_bot(self.db, dict(strategy_id='low_vol_value', params=params, initial_cash=500_000), feed=feed_t0)
        held_codes = [s['code'] for s in bot['pending_signals'] if s['side'] == 'buy']
        self.assertEqual(len(held_codes), 2)
        lock_code, free_code = held_codes[0], held_codes[1]

        bars_seq = {c: [dict(b) for b in bs] for c, bs in bars_t0.items()}

        def _append_day(day_str: str, close_scale: float, *, lock_limit_down_open: bool = False):
            for c, bs in bars_seq.items():
                prev_c = bs[-1]['close']
                digits = 3 if market_feed.is_etf_code(c) else 2
                lo, _hi = market_feed.calc_price_limits(c, prev_c, day=day_str)
                is_held = c in held_codes
                if lock_limit_down_open and c == lock_code:
                    op = lo
                    cl = lo
                    hi_p = lo
                    lo_p = lo
                else:
                    sc = close_scale if is_held else 1.0
                    op = round(prev_c, digits)
                    cl = round(prev_c * sc, digits)
                    hi_p = round(max(op, cl), digits)
                    lo_p = round(min(op, cl), digits)
                bs.append(dict(
                    date=day_str, open=op, high=hi_p, low=lo_p, close=cl,
                    previous_close=prev_c, volume=150_000.0, amount=cl * 150_000.0 * 100.0,
                    turnover_rate=1.4, tradable=True, price_basis='raw',
                    pe_ttm=base.quotes[c]['pe_dynamic'], pb=base.quotes[c]['pb'], roe=base.quotes[c]['roe'],
                ))

        day1, day2, day3, day4, day5 = days[1], days[2], days[3], days[4], days[5]
        # day1: 开盘满仓买入 2 只，收盘跌 9%（回撤 ~9% < 15%，不刹车）
        _append_day(day1, 0.91)
        b1 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day1, '15:30:00', bars_seq))
        self.assertEqual(len(b1['orders']), 2)
        self.assertEqual(b1['pending_signals'], [])

        # day2: 非定期调仓日再跌 9%（累计回撤 ~17.2% >= 15%）-> 收盘自动冻结 2 条目标权重 25% 的减仓信号
        _append_day(day2, 0.91)
        b2 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day2, '15:30:00', bars_seq))
        self.assertEqual(len(b2['pending_signals']), 2)
        self.assertTrue(all(s['side'] == 'sell' and abs(s['weight'] - 0.25) < 1e-9 for s in b2['pending_signals']))

        # day3: lock_code 一字跌停无法卖出，仅 free_code 成功减半；收盘仅对未减成的 lock_code 重新挂次日 25% 减仓，free_code 严格幂等不重复减
        _append_day(day3, 1.00, lock_limit_down_open=True)
        b3 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day3, '15:30:00', bars_seq))
        self.assertEqual(len(b3['orders']), 3)
        self.assertEqual([s['code'] for s in b3['pending_signals']], [lock_code])

        # day4: lock_code 开板正常完成减半；收盘回撤仍 >15%，但两只均已降至 ~25%，0 条新减仓信号
        _append_day(day4, 1.00)
        b4 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day4, '15:30:00', bars_seq))
        self.assertEqual(len(b4['orders']), 4)
        self.assertEqual(b4['pending_signals'], [])

        # day5: 连续触线观察日，严格 0 新成交
        _append_day(day5, 1.00)
        b5 = qa.sync_bot(self.db, bot['id'], feed=_clone_feed_at(day5, '15:30:00', bars_seq))
        self.assertEqual(len(b5['orders']), 4)

        # 追加尾随观察日供 lookback_days=40 回测对齐起点 base.trade_date，逐笔按分核对回测与 open-v2 完全一致
        replay_bars = {c: [dict(b) for b in bs] for c, bs in bars_seq.items()}
        for tail_d in days[6:40]:
            for c, bs in replay_bars.items():
                last_c = bs[-1]['close']
                bs.append(dict(bs[-1], date=tail_d, open=last_c, high=last_c, low=last_c, close=last_c, previous_close=last_c))
        replay_feed = _clone_feed_at(days[39], '16:00:00', replay_bars)
        qa.invalidate_quant_caches()
        history = qa.run_portfolio_backtest(
            self.db, 'low_vol_value', params=b5['params'], initial_cash=500_000,
            lookback_days=40, slippage_bps=0, feed=replay_feed,
        )
        self.assertEqual(history['period_start'], base.trade_date)
        self._assert_fill_parity(history, b5, day5)
