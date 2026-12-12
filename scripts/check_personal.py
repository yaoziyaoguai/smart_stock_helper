"""合成交割单、前导零与双端个人记录；保护两个模拟账本。"""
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


PROTECTED = ('v2_account', 'v2_positions', 'v2_position_events', 'v2_orders', 'v2_conditional_orders',
             'v2_corp_actions_applied', 'v2_equity_curve', 'v2_trade_plans', 'v2_candidate_snapshots',
             'v2_candidate_runs', 'v2_quant_bots', 'v2_quant_positions', 'v2_quant_orders', 'v2_quant_nav',
             'v2_quant_signals')


def snapshot(db):
    return {table: hashlib.sha256(repr(sorted((tuple(row) for row in db.execute(f'SELECT * FROM {table}')),
                                                key=repr)).encode()).hexdigest() for table in PROTECTED}


def run(view, root, output):
    import action_center
    import auth_service
    import db_backend
    import guanshi
    import market_feed
    import workbench_v2 as w
    from test_postgres_auth import _start_test_server
    from test_upgrade_guard import make_legacy
    from test_workbench_v2 import FakeMarketFeed

    filepath = root / f'{view}.db'
    password = secrets.token_hex(20)
    feed = FakeMarketFeed(datetime.fromisoformat('2026-12-09T10:01:00+08:00'), '2026-12-09')
    guanshi.initialize(filepath)
    with closing(guanshi.connect(filepath)) as db:
        auth_service.ensure_admin_user(db, email='one@example.com', display_name='模拟甲', password=password)
        auth_service.register_user(db, email='two@example.com', display_name='模拟乙', password=password,
                                   invite_code=auth_service.get_auth_settings(db)['invite_code'])
        make_legacy(db)
        w.ensure_v2_schema(db, feed=feed)
        symbol = 'sh.600036'
        quote = feed.quotes[symbol]
        order = w.submit_order(db, dict(code=symbol, side='buy', quantity=100, order_type='limit',
                                        limit_price=quote['price']), feed=feed)['order']
        assert order['status'] == 'filled'
        assert db.execute('SELECT quantity FROM v2_quant_positions WHERE code=?', (symbol,)).fetchone()[0] == 100
        with db_backend.transaction(db):
            event_id = action_center.emit(db, 'price', '1', '1', observed_at='2026-12-09 10:01:00',
                                          source_at='2026-12-09 10:00:52', reason='观察价格 35 元，先核对公告',
                                          code=symbol, valid_until='2026-12-09 15:00:00', evidence_ref='plan:1:1')
        before = snapshot(db)
        with patch.object(market_feed, 'default_feed', return_value=feed):
            port, stop = _start_test_server(filepath)
            try:
                for phase, stamp in [('entry', '2026-12-09T10:01:00'), ('record', '2026-12-11T10:00:00'),
                                     ('correct', '2026-12-11T10:05:00')]:
                    feed.advance_clock(datetime.fromisoformat(stamp + '+08:00'), stamp[:10])
                    subprocess.run(['node', ROOT / 'scripts/check_personal.cjs', f'http://127.0.0.1:{port}', view,
                                    str(output), phase, event_id], cwd=root, env=dict(os.environ, UI_TEST_PASSWORD=password),
                                   check=True, timeout=140)
                    after = snapshot(db)
                    (output/f'{view}-{phase}-protected.json').write_text(json.dumps(dict(before=before,after=after),indent=2))
                    assert before == after, [name for name in before if before[name] != after[name]]
            finally:
                stop()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evidence-dir', type=Path, required=True)
    output = parser.parse_args().evidence_dir.resolve()
    output.mkdir(parents=True)
    env = {k: os.environ[k] for k in ('PATH', 'GUANSHI_AUDIT_PLAYWRIGHT', 'GUANSHI_AUDIT_CHROME')}
    sys.addaudithook(loopback_only)
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, dict(env, HOME=tmp, TMPDIR=tmp,
                                                                          LANG='en_US.UTF-8', TZ='Asia/Shanghai'), clear=True):
        root = Path(tmp)
        statement = '日期,时间,方向,市场,证券代码,委托编号,成交编号,股数,成交价,成交额,佣金,过户费,印花税,其他费用,费用合计,净发生额\n'
        statement += '2026-12-09,10:01:00,买入,深A,000001,A1,F1,100,10.01,1001.00,,,,,5.01,-1006.01\n'
        for encoding in ('utf-8-sig', 'gb18030'):
            (root / f'{encoding}.csv').write_bytes(statement.encode(encoding))
        for view in ('desktop', 'mobile'):
            run(view, root, output)


if __name__ == '__main__':
    main()
