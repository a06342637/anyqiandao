"""AnyRouter access-token import and check-in with synthetic upstream responses."""
import json
import time
import unittest
from unittest.mock import AsyncMock

from app.checkin_state import beijing_day
from app.crypto import Vault
from app.db import Store
from app.router_service import NEW_CHECKIN_PATH, RouterService
from tools import verify_v3 as base, verify_v078 as browser_tests
from tools.backup_fixture import export_document


class AccessTokenTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.ApiTests.asyncSetUp
    asyncTearDown = base.ApiTests.asyncTearDown

    async def submit(self, token, account_id=None):
        self.browser, _ = browser_tests.RouterTests.browser(self)
        self.engine.service = RouterService()
        response = await self.client.post('/api/v1/accounts/access-token',
                                          json={'access_token': token, 'account_id': account_id})
        self.assertEqual(response.status_code, 200, response.text)
        identifier = response.json()['job_id']
        pending = self.store.one('SELECT * FROM jobs WHERE id=?', (identifier,))
        self.assertNotIn(token, pending['payload_enc'])
        self.assertNotIn(token, (await self.client.get('/api/v1/jobs')).text)
        return identifier

    def mock_site(self, token, *, user=42, already_signed=False, missing_scope=None):
        calls = []
        checkin_day = beijing_day(time.time())

        async def evaluate(_script, payload):
            path, method = payload['path'], payload['method']
            calls.append((path, method))
            self.assertEqual(payload['headers']['Authorization'], 'Bearer ' + token)
            self.assertEqual(payload['redirect'], 'manual')
            if (path, method) == missing_scope:
                return {'status': 403, 'text': json.dumps({'code': 'ACCESS_TOKEN_SCOPE_DENIED', 'message': token})}
            if path == '/api/user/self':
                added = 1500000 if (NEW_CHECKIN_PATH, 'POST') in calls else 0
                status, text = browser_tests.reply({'id': user, 'username': 'synthetic-token-user', 'quota': 50000000 + added, 'used_quota': 0})
            elif path == NEW_CHECKIN_PATH and method == 'GET':
                status, text = browser_tests.reply({'stats': {'checked_in_today': already_signed}})
            else:
                self.assertEqual((path, method), (NEW_CHECKIN_PATH, 'POST'))
                status, text = browser_tests.reply({'quota_awarded': 1500000, 'checkin_date': checkin_day})
            return {'status': status, 'text': text}

        self.browser.page.evaluate = AsyncMock(side_effect=evaluate)
        return calls

    async def run_next(self, expected=None):
        job = self.engine.claim()
        self.assertIsNotNone(job)
        if expected:
            self.assertEqual(job['id'], expected)
        with browser_tests.RouterTests.patch_browser(self, self.browser):
            await self.engine.process(job)
        self.browser.context.add_cookies.assert_not_awaited()
        return self.store.one('SELECT * FROM jobs WHERE id=?', (job['id'],))

    async def test_import_signs_once_and_survives_backup_restore(self):
        token = 'nap_' + 'SyntheticTokenForLocalVerification'
        job_id = await self.submit(token)
        calls = self.mock_site(token)
        imported = await self.run_next(job_id)
        self.assertEqual(imported['status'], 'success', imported['message'])
        self.assertIsNone(imported['payload_enc'])
        self.assertEqual(calls, [('/api/user/self', 'GET'), (NEW_CHECKIN_PATH, 'GET')])
        identifier = imported['account_id']
        signed = await self.run_next()
        self.assertEqual(signed['status'], 'signed', signed['message'])
        self.assertEqual(calls.count((NEW_CHECKIN_PATH, 'POST')), 1)
        self.assertEqual(self.store.checkin_balance(account_id=identifier)['earned'], 3)
        public = await self.client.get('/api/v1/accounts')
        self.assertEqual(public.json()['items'][0]['credential_source'], 'access_token')
        self.assertNotIn(token, public.text)
        self.assertNotIn(token, (await self.client.get('/api/v1/logs')).text)
        self.assertEqual((await self.client.get(f'/api/v1/accounts/{identifier}/credentials')).status_code, 409)
        export = await self.client.post('/api/v1/accounts/export', json={'ids': [identifier]})
        self.assertEqual(export.status_code, 400)
        backup = await export_document(self.client)
        self.store.execute('DELETE FROM accounts WHERE id=?', (identifier,))
        restored = await self.client.post('/api/v1/backup/restore', json=backup)
        self.assertEqual(restored.status_code, 200, restored.text)
        restored_id = self.store.one('SELECT id FROM accounts')['id']
        reopened = Store(self.config.data_dir, Vault(self.config.key))
        self.assertEqual(reopened.account(restored_id)['result'], {'access_token': token, 'api_user': '42'})
        self.assertEqual(reopened.checkin_balance(account_id=restored_id)['earned'], 3)

    async def test_already_signed_updates_no_reward_and_token_update_checks_identity(self):
        token = 'nap_' + 'SyntheticOriginal'
        job_id = await self.submit(token)
        calls = self.mock_site(token, already_signed=True)
        imported = await self.run_next(job_id)
        identifier = imported['account_id']
        self.assertEqual((await self.run_next())['status'], 'already_signed')
        self.assertNotIn((NEW_CHECKIN_PATH, 'POST'), calls)
        self.assertIsNone(self.store.checkin_balance(account_id=identifier)['earned'])
        updated = 'nap_' + 'SyntheticReplacement'
        job_id = await self.submit(updated, identifier)
        self.mock_site(updated, user=43)
        self.assertEqual((await self.run_next(job_id))['status'], 'invalid')
        self.assertEqual(self.store.account(identifier)['result']['access_token'], token)
        job_id = await self.submit(updated, identifier)
        self.mock_site(updated)
        self.assertEqual((await self.run_next(job_id))['status'], 'success')
        self.assertEqual(self.store.account(identifier)['result']['access_token'], updated)
        self.assertIsNone(self.engine.claim())

    async def test_scope_failures_are_specific_and_clear_definitely_rejected_post(self):
        token = 'nap_' + 'SyntheticLimited'
        for path, permission in (('/api/user/self', '个人资料 → 查看'), (NEW_CHECKIN_PATH, '钱包 → 查看')):
            job_id = await self.submit(token)
            calls = self.mock_site(token, missing_scope=(path, 'GET'))
            rejected = await self.run_next(job_id)
            self.assertEqual(rejected['status'], 'permission_denied', rejected['message'])
            self.assertIn(permission, rejected['message'])
            self.assertNotIn((NEW_CHECKIN_PATH, 'POST'), calls)
            self.assertIsNone(self.store.one('SELECT id FROM accounts'))
        job_id = await self.submit(token)
        calls = self.mock_site(token, missing_scope=(NEW_CHECKIN_PATH, 'POST'))
        imported = await self.run_next(job_id)
        rejected = await self.run_next()
        self.assertEqual(rejected['status'], 'permission_denied', rejected['message'])
        self.assertIn('钱包 → 编辑', rejected['message'])
        self.assertEqual(calls.count((NEW_CHECKIN_PATH, 'POST')), 1)
        state = self.store.daily_state(self.store.account(imported['account_id']))
        self.assertIsNone(state.submitted_at)
        self.assertNotIn(token, (await self.client.get('/api/v1/logs')).text)


if __name__ == '__main__':
    unittest.main()
