"""行动中心：隔离的本地 HTTP、合成账户与桌面/触控重复操作。"""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'scripts')]
from check_ui import loopback_only


def run(view, root, output):
    import auth_service
    import db_backend
    import guanshi
    import market_feed
    from test_postgres_auth import _start_test_server
    from test_workbench_v2 import FakeMarketFeed
    import workbench_v2 as w

    path = root / f'{view}.db'
    password = secrets.token_hex(20)
    feed = FakeMarketFeed(datetime.fromisoformat('2026-12-09T10:01:00+08:00'), '2026-12-09')
    guanshi.initialize(path)
    with closing(guanshi.connect(path)) as db:
        auth_service.ensure_admin_user(db, email='one@example.com', display_name='模拟甲', password=password)
        auth_service.register_user(db, email='two@example.com', display_name='模拟乙', password=password,
                                   invite_code=auth_service.get_auth_settings(db)['invite_code'])
        w.ensure_v2_schema(db, feed=feed)

        def ledger():
            tables = ('v2_account', 'v2_positions', 'v2_orders', 'v2_position_events', 'v2_conditional_orders',
                      'v2_corp_actions_applied', 'v2_quant_bots', 'v2_quant_positions', 'v2_quant_orders',
                      'v2_quant_signals', 'v2_quant_nav')
            return {tbl: hashlib.sha256(repr([tuple(r) for r in db.execute(f'SELECT * FROM {tbl}')]).encode()).hexdigest()
                    for tbl in tables}

        def browse(phase, *args):
            subprocess.run(['node', ROOT / 'scripts/check_actions.cjs', f'http://127.0.0.1:{port}', view,
                            str(output), phase, *args], cwd=root, env=dict(os.environ, UI_TEST_PASSWORD=password),
                           check=True, timeout=120)

        with patch.object(market_feed, 'default_feed', return_value=feed):
            port, stop = _start_test_server(path)
            try:
                before = ledger()
                browse('entry')
                assert before == ledger()
                import action_center
                with db_backend.transaction(db):
                    alert_id = action_center.emit(db, 'price', 'fixture-hit', '1', observed_at='2026-12-09 10:01:00',
                                                  source_at='2026-12-09 10:00:50', reason='现价 1561 元，触及观察价 1560 元',
                                                  code='sh.600519', valid_until='2026-12-10 15:00:00',
                                                  evidence_ref='fixture:quote', priority=2)
                    for i, kind in enumerate(('holding_risk', 'pending', 'change', 'reconcile', 'plan', 'summary')):
                        action_center.emit(db, kind, f'fixture-{i}', '1', observed_at='2026-12-09 09:45:00',
                                           source_at='2026-12-08', code='sz.000001',
                                           reason=f'待核验事项 {i}，请手动确认来源。' if i < 2 else f'样例事项 {i}',
                                           quality='pending' if i == 1 else 'verified', priority=1 if i < 2 else 3)
                    action_center.emit(db, 'change', 'prior', '1', observed_at='2026-12-08 20:30:00',
                                       reason='昨晚的摘要，今日已失效', valid_until='2026-12-08 23:00:00')
                browse('actions', alert_id)
                assert before == ledger()
                assert db.execute('SELECT count(*) FROM v2_trade_plans').fetchone()[0] == 1
                feed.advance_clock(datetime.fromisoformat('2026-12-09T20:30:00+08:00'), '2026-12-09')
                browse('quick')
                with db_backend.transaction(db):
                    action_center.emit(db, 'risk', 'overnight', 1, code='sh.600519',
                                       source_at='2026-12-09 22:37:00', observed_at='2026-12-10 08:45:00',
                                       reason='晨间新增公告，详情待人工复核')
                feed.advance_clock(datetime.fromisoformat('2026-12-10T10:01:00+08:00'), '2026-12-10')
                feed.quotes['sh.600519'].update(price=1561, high=1572, quote_at='2026-12-10 10:00:55')
                for _ in range(2):
                    stats = w.run_scheduled_patrol_all_users(path, feed=feed)
                    assert stats['failed'] == 0
                event, = db.execute("SELECT * FROM v2_action_events WHERE kind='price' AND evidence_ref LIKE 'plan:%'")
                assert event['source_at'] == '2026-12-10 10:00:55' and event['observed_at'] == '2026-12-10 10:01:00'
                browse('hit', event['id'])
                choice, = db.execute('SELECT * FROM v2_action_decisions WHERE event_id=?', (event['id'],))
                assert choice['action'] == 'pending_reconcile'
                assert before == ledger()
                (output / f'{view}-ledger.json').write_text(json.dumps(dict(
                    before=before, after=ledger(), hit=dict(event), decision=dict(choice)), ensure_ascii=False, indent=2))
            finally:
                stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-dir', type=Path, required=True)
    out = parser.parse_args().evidence_dir.resolve()
    out.mkdir(parents=True)
    env = {k: os.environ[k] for k in ('PATH', 'GUANSHI_AUDIT_PLAYWRIGHT', 'GUANSHI_AUDIT_CHROME')}
    sys.addaudithook(loopback_only)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, dict(env, HOME=tmp, TMPDIR=tmp,
                                                                          LANG='en_US.UTF-8', TZ='Asia/Shanghai'), clear=True):
        for view in ('desktop', 'mobile'):
            run(view, Path(tmp), out)


if __name__ == '__main__':
    main()
