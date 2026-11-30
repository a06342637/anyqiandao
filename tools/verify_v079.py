"""Manual legacy and New API credential import, using synthetic accounts only."""
import unittest

from app.schemas import CredentialPair
from pydantic import ValidationError
from tools import verify_v3 as base
from tools.verify_v078 import credential


class SchemaTests(unittest.TestCase):
    def test_legacy_shape_and_new_cookie_prefix(self):
        self.assertEqual(CredentialPair(session='session=synthetic; Path=/', api_user=42).model_dump(exclude_none=True),
                         {'session': 'synthetic', 'api_user': '42'})
        value = credential() | {'session': 'new_api_refresh=synthetic-cookie-1; Path=/api/user/auth'}
        self.assertEqual(CredentialPair(**value).model_dump(exclude_none=True), credential())

    def test_incomplete_or_ambiguous_new_credentials_rejected(self):
        for value in (credential() | {'session_id': None}, credential() | {'session_kind': None},
                      credential() | {'session_id': 'bad/sid'}, credential() | {'session_id': 'a' * 129},
                      credential() | {'session_kind': 'unsupported'},
                      {'session': 'new_api_refresh=synthetic', 'api_user': '42'}):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                CredentialPair(**value)


class ImportTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.ApiTests.asyncSetUp
    asyncTearDown = base.ApiTests.asyncTearDown

    async def test_new_import_is_encrypted_and_never_logs_in(self):
        response = await self.client.post('/api/v1/accounts/import-credentials', json={'accounts': [credential()]})
        self.assertEqual(response.status_code, 200, response.text)
        identifier = response.json()['account_ids'][0]
        current = self.store.account(identifier)
        self.assertEqual(current['result'], credential())
        self.assertIsNone(current['login']['password'])
        public = self.store.public_account(current)
        self.assertEqual(public['credential_source'], 'session')
        self.assertFalse(public['has_legacy_credentials'])
        self.assertNotIn('synthetic-cookie-1', self.store.one('SELECT result_enc FROM accounts WHERE id=?', (identifier,))['result_enc'])
        self.assertEqual(self.service.extracts, 0)
        self.assertEqual(response.json()['job_ids'], [])
        self.assertEqual((await self.client.get(f'/api/v1/accounts/{identifier}/credentials')).status_code, 409)

    async def test_old_account_upgrades_and_rotation_stays_durable(self):
        identifier = base.account(self.store, password=None)
        response = await self.client.put(f'/api/v1/accounts/{identifier}/credentials', json=credential())
        self.assertEqual(response.status_code, 200, response.text)
        current = self.store.account(identifier)
        self.engine.prepare_credential_rotation(current)
        current['result']['_persist_rotated_session']('synthetic-cookie-2')
        self.assertEqual(self.store.account(identifier)['result'], credential('synthetic-cookie-2'))
        self.assertEqual(self.service.extracts, 0)
        mismatch = await self.client.put(f'/api/v1/accounts/{identifier}/credentials', json=credential() | {'api_user': '99'})
        self.assertEqual(mismatch.status_code, 400)
        self.assertEqual(self.store.account(identifier)['result'], credential('synthetic-cookie-2'))

    async def test_import_queues_only_checkin_with_new_fields(self):
        self.store.set_meta('settings', self.store.settings().model_copy(update={'auto_checkin': True}).model_dump_json())
        response = await self.client.post('/api/v1/accounts/import-credentials', json={'accounts': [credential()]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()['job_ids']), 1)
        job = self.store.one('SELECT * FROM jobs WHERE id=?', (response.json()['job_ids'][0],))
        self.assertEqual(job['kind'], 'checkin')
        self.assertEqual(self.store.account(job['account_id'])['result'], credential())
        self.assertEqual(self.service.extracts, 0)


if __name__ == '__main__':
    unittest.main()
