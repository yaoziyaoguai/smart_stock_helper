"""P02：开盘能看到的事实与收盘后才知道的资料分开。"""
from contextlib import closing
from datetime import datetime
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import guanshi
import market_feed
import quant_auto as qa
from test_quant_auto import QuantFakeFeed, _weekdays


class OpeningParity(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(guanshi.connect(root / 'parity.db')))
        qa.invalidate_quant_caches()
        self.addCleanup(qa.invalidate_quant_caches)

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
        same_day = [o for o in reversed(history['recent_trades']) if o['trade_date'] == opening.trade_date]
        self.assertEqual(len(same_day), len(result['orders']))
        remaining = initial * 100
        fields = ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee')
        for trade, order in zip(same_day, reversed(result['orders']), strict=True):
            self.assertEqual([trade[k] for k in fields], [order[k] for k in fields])
            self.assertEqual(trade['open_evidence'], 'raw')
            self.assertEqual(trade['open_price'], opening.quotes[order['code']]['open'])
            self.assertEqual(trade['price'], order['exec_price'])
            self.assertEqual(trade['pnl'], order['realized_pnl'])
            sig = next(s for s in result['signals'] if s['order_id'] == order['id'])
            self.assertEqual(trade['budget_fen'], sig['budget_fen'])
            remaining -= round(order['amount'] * 100) + round(order['fee'] * 100)
            self.assertEqual(trade['cash_after_fen'], remaining)
        self.assertEqual(round(result['cash'] * 100), remaining)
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
        for key in ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee'):
            self.assertEqual(bt_sells[0][key], bot_sells[0][key])
        self.assertEqual(bt_sells[0]['price'], bot_sells[0]['exec_price'])
        self.assertEqual(bt_sells[0]['cash_after_fen'], round(after_t6['cash'] * 100))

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
            same_day = [t for t in reversed(bt['recent_trades']) if t['trade_date'] == future_days[0]]
            self.assertEqual(len(same_day), len(res['orders']))
            fields = ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee')
            for trade, order in zip(same_day, reversed(res['orders']), strict=True):
                self.assertEqual([trade[k] for k in fields], [order[k] for k in fields])
                self.assertEqual(trade['price'], order['exec_price'])
                sig = next(s for s in res['signals'] if s['order_id'] == order['id'])
                self.assertEqual(trade['budget_fen'], sig['budget_fen'])
            if same_day:
                self.assertEqual(same_day[-1]['cash_after_fen'], round(res['cash'] * 100))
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
                        for key in ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee'):
                            self.assertEqual(bt_sells[0][key], bot_sells[0][key])
                        self.assertEqual(bt_sells[0]['price'], bot_sells[0]['exec_price'])
                        self.assertEqual(bt_sells[0]['pnl'], bot_sells[0]['realized_pnl'])
                        self.assertEqual(bt_sells[0]['cash_after_fen'], round(after_d5['cash'] * 100))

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
                self.assertEqual(len(fills), len(trades))
                for fill, order in zip(fills, trades, strict=True):
                    for key in ('trade_date', 'signal_date', 'side', 'code', 'quantity', 'fee', 'amount'):
                        self.assertEqual(fill[key], order[key])
                    self.assertEqual(fill['price'], order['exec_price'])
                    self.assertEqual(fill['pnl'], order['realized_pnl'])
                    sig = next(s for s in observed['signals'] if s['order_id'] == order['id'])
                    self.assertEqual(fill['budget_fen'], sig['budget_fen'])
                if fills:
                    self.assertEqual(fills[-1]['cash_after_fen'], round(observed['cash'] * 100))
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
        for fill, order in zip(fills, orders, strict=True):
            for key in ('signal_date', 'trade_date', 'code', 'side', 'quantity', 'amount', 'fee'):
                self.assertEqual(fill[key], order[key])
            self.assertEqual(fill['price'], order['exec_price'])
            sig = next(s for s in synced['signals'] if s['order_id'] == order['id'])
            self.assertEqual(fill['budget_fen'], sig['budget_fen'])
        self.assertEqual(fills[-1]['cash_after_fen'], round(synced['cash'] * 100))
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
        self.assertEqual(bt_fills[-1]['cash_after_fen'], round(bot_d2['cash'] * 100))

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
        self.assertEqual(bt_fills[-1]['cash_after_fen'], round(bot_d1['cash'] * 100))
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
