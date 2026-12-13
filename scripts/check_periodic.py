"""仅回环浏览器：四步复盘、原始凭证、同信号开盘实验、三类账本零写入。"""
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
from check_personal import snapshot


def fingerprint(db):
    import action_center
    import personal_records
    import plan_reminders
    extra = (*personal_records.TABLES, *action_center.TABLES, *plan_reminders.TABLES, 'v2_ai_cache', 'v2_alert_logs')
    checks = snapshot(db)
    for table in extra:
        rows = sorted((tuple(row) for row in db.execute(f'SELECT * FROM {table}')), key=repr)
        checks[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return checks


def run(view, root, output):
    import auth_service
    import guanshi
    import market_feed
    from test_postgres_auth import _start_test_server
    from test_workbench_v2 import FakeMarketFeed
    import workbench_v2 as w

    path = root / (view + '.db')
    feed = FakeMarketFeed(datetime.fromisoformat('2026-12-11T20:30:00+08:00'), '2026-12-11')
    password = secrets.token_hex(20)
    guanshi.initialize(path)
    with closing(guanshi.connect(path)) as db:
        auth_service.ensure_admin_user(db, email='one@example.com', display_name='模拟甲', password=password)
        auth_service.register_user(db, email='two@example.com', display_name='模拟乙', password=password,
                                   invite_code=auth_service.get_auth_settings(db)['invite_code'])
        w.ensure_v2_schema(db, feed=feed)
        with patch.object(market_feed, 'default_feed', return_value=feed):
            port, stop = _start_test_server(path)
            try:
                def browse(phase):
                    subprocess.run(['node', ROOT / 'scripts/check_periodic.cjs', f'http://127.0.0.1:{port}', view,
                                    str(output), phase], cwd=root, env=dict(os.environ, UI_TEST_PASSWORD=password),
                                   check=True, timeout=150)

                browse('empty')
                from test_workday_experiment import seed_sample
                from test_periodic_review import HEADER, _import, seed_case
                seed_sample(db)
                aid = seed_case(db, feed)
                _import(db, feed, aid, HEADER + "\n2026-12-09,09:52:00,分红,600036,M8,,,20,0,20")
                before = fingerprint(db)
                with patch.object(w, '_active_llm_adapter', side_effect=AssertionError('复盘严禁调用模型')) as ai:
                    browse('evidence')
                    ai.assert_not_called()
                after = fingerprint(db)
                (output/f'{view}-protected.json').write_text(json.dumps(dict(before=before, after=after,
                    external_model_calls=ai.call_count), indent=2))
                assert before == after, [k for k in before if before[k] != after[k]]
                # 独立模拟成交与实盘凭证故意同代码，防止两个来源的利润被相加。
                for day, side, amount, fee, profit in (
                    ('2026-12-01', 'sell', 920, 5, -85),
                    ('2026-12-07', 'buy', 1234.56, 5.01, None),
                    ('2026-12-08', 'sell', 1350.32, 6.08, 104.67),
                ):
                    stamp = day + ' 10:00:00'
                    db.execute("""INSERT INTO v2_orders(code,name,side,order_type,quantity,status,filled_amount,
                               fee,realized_pnl,submitted_at,submitted_trade_date,filled_trade_date,settled_at)
                               VALUES('sh.600036','模拟测试',?,'market',100,'filled',?,?,?,?,?,?,?)""",
                               (side, amount, fee, profit, stamp, day, day, stamp))
                before = fingerprint(db)
                browse('simulation')
                assert before == fingerprint(db), '周月查看不得触发模拟交易或改变任何凭证'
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
