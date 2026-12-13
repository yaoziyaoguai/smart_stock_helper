"""上手进度仅属于当前登录账户，跨设备提交不能互相覆盖。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import secrets
import tempfile
import unittest

import auth_service as auth
import guanshi
from test_postgres_auth import _http, _start_test_server


class OnboardingCases:
    def setUp(self):
        self.target = self.database()
        guanshi.initialize(self.target)
        self.db = self.enterContext(closing(guanshi.connect(self.target)))
        password = secrets.token_hex(18)
        self.owner = auth.ensure_admin_user(self.db, email='guide-'+secrets.token_hex(8)+'@example.org', password=password)['id']
        self.new = auth.register_user(
            self.db, email=secrets.token_hex(8)+'@example.org', display_name='初次使用', password=password,
            invite_code=auth.get_auth_settings(self.db)['invite_code'])['id']

    def test_old_account_opts_in_and_new_account_starts_empty(self):
        self.assertIsNone(auth.onboarding_progress(self.db, self.owner))
        self.assertEqual(auth.onboarding_progress(self.db, self.new), {})
        auth.update_onboarding(self.db, self.owner, {'goal': 'risk'})
        auth.update_onboarding(self.db, self.owner, {'done': 'pick'})
        auth.ensure_auth_schema(self.db)
        self.assertEqual(auth.onboarding_progress(self.db, self.owner),
                         dict(goal='risk', hidden=False, done=['pick']))
        self.assertEqual(auth.onboarding_progress(self.db, self.new), {})

    def test_first_collapse_does_not_dismiss_old_account_and_replay_does_not_reset_it(self):
        self.assertIsNone(auth.onboarding_progress(self.db, self.owner))
        auth.update_onboarding(self.db, self.owner, {"mute": "watch"})
        auth.update_onboarding(self.db, self.owner, {"done": "pick"})
        with closing(guanshi.connect(self.target)) as second:
            self.assertEqual(auth.onboarding_progress(second, self.owner), {"mute": ["watch"], "done": ["pick"]})
            auth.update_onboarding(second, self.owner, {"hide": "yes"})
        state = auth.update_onboarding(self.db, self.owner, {"mute": "selection"})
        self.assertTrue(state["hidden"])
        self.assertEqual(state["mute"], ["selection", "watch"])
        self.assertEqual(auth.onboarding_progress(self.db, self.new), {})

    def test_two_devices_merge_and_dismissal_survives_late_updates(self):
        auth.update_onboarding(self.db, self.new, {'goal': 'plan'})

        def change(event):
            with closing(guanshi.connect(self.target)) as db:
                auth.update_onboarding(db, self.new, event)

        with ThreadPoolExecutor(max_workers=3) as pool:
            list(pool.map(change, [{'done': 'pick'}, {'done': 'analysis'}, {'hide': 'yes'}, {'mute': 'review'}]))
        change({'done': 'pick'})
        self.assertEqual(auth.onboarding_progress(self.db, self.new),
                         dict(goal='plan', done=['analysis', 'pick'], mute=['review'], hidden=True))
        change({'goal': 'discover'})
        state = auth.onboarding_progress(self.db, self.new)
        self.assertFalse(state['hidden'])
        self.assertEqual(state['done'], ['analysis', 'pick'])

    def test_http_rejects_bad_or_cross_account_writes(self):
        port, stop = _start_test_server(self.target)
        self.addCleanup(stop)
        endpoint = '/api/auth/onboarding'
        item = {'goal': 'simulate'}
        self.assertEqual(_http(port, 'POST', endpoint, body=item)[0], 401)
        token, meta = auth.create_session(self.db, self.new)
        headers = {'Cookie': auth.SESSION_COOKIE + '=' + token}
        self.assertEqual(_http(port, 'POST', endpoint, headers=headers, body=item)[0], 403)
        headers['X-CSRF-Token'] = meta['csrf_token']
        for bad in ({}, {'goal': []}, {'goal': 'other'}, {'user_id': self.owner, **item},
                    {'hide': True}, {'done': 'trade'}, {'mute': 'all'}):
            self.assertEqual(_http(port, 'POST', endpoint, headers=headers, body=bad)[0], 400)
        self.assertEqual(auth.onboarding_progress(self.db, self.new), {})
        self.assertEqual(_http(port, 'POST', endpoint, headers=headers, body=item)[0], 200)
        token, _ = auth.create_session(self.db, self.new)
        other = {'Cookie': auth.SESSION_COOKIE + '=' + token}
        result = _http(port, 'GET', '/api/auth/session', headers=other)[3]
        self.assertEqual(result['onboarding'], dict(goal='simulate', hidden=False))
        self.assertIsNone(auth.onboarding_progress(self.db, self.owner))


class SQLiteOnboarding(OnboardingCases, unittest.TestCase):
    def database(self):
        return Path(self.enterContext(tempfile.TemporaryDirectory())) / 'onboarding.db'


@unittest.skipUnless(os.environ.get('TEST_DATABASE_URL'), '需要独立 PostgreSQL 测试库')
class PostgresOnboarding(OnboardingCases, unittest.TestCase):
    def database(self):
        return os.environ['TEST_DATABASE_URL']
