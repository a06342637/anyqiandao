"""AnyRouter New API login sessions and check-in with synthetic browser responses."""
import json
import time
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from app.checkin_state import beijing_day
from app.errors import TaskError
from app.providers import NEW_API_SESSION
from app.router_service import (BrowserError, BrowserSession, NEW_CHECKIN_PATH, REFRESH_COOKIE, REFRESH_PATH,
                                REQUEST_MARKER, RouterService)
from app.schemas import RuntimeSettings
from tools.backup_fixture import export_document
from tools import verify_v3 as base


def credential(value="synthetic-cookie-1"):
    return {"session": value, "api_user": "42", "session_id": "synthetic-sid", "session_kind": NEW_API_SESSION}


def reply(data):
    return 200, json.dumps({"success": True, "data": data})


def bundle(user_id=42):
    return reply({"access_token": "synthetic-access-token", "user": {"id": user_id}, "session": {"sid": "synthetic-sid"}})


def profile(quota, used=0):
    return reply({"id": 42, "quota": quota, "used_quota": used})


class RouterTests(unittest.IsolatedAsyncioTestCase):
    def browser(self, response=None):
        browser = BrowserSession(None, RuntimeSettings())
        form = {}
        for selector in ('form input[name="username"]', 'form input[name="password"][type="password"]', 'form button[type="submit"]'):
            form[selector] = SimpleNamespace(is_visible=AsyncMock(return_value=True), fill=AsyncMock(), click=AsyncMock())
        response_object = SimpleNamespace(url="https://anyrouter.top/api/user/login?turnstile=", request=SimpleNamespace(method="POST"),
                                          status=response[0], text=AsyncMock(return_value=response[1])) if response else None

        @asynccontextmanager
        async def response_wait(check, **kwargs):
            self.assertTrue(check(response_object))
            self.assertFalse(check(SimpleNamespace(url="https://anyrouter.top/api/user/auth/refresh", request=response_object.request)))
            self.assertFalse(check(SimpleNamespace(url="http://anyrouter.top/api/user/login", request=response_object.request)))
            async def result():
                return response_object
            yield SimpleNamespace(value=result())

        browser.page = SimpleNamespace(url="https://anyrouter.top/sign-in", locator=form.__getitem__, expect_response=response_wait,
                                       evaluate=AsyncMock())
        browser.open = AsyncMock()
        browser.challenge_visible = AsyncMock(return_value=False)
        browser.dismiss_dialogs = AsyncMock(return_value=False)
        browser.cookies = AsyncMock(return_value={REFRESH_COOKIE: "synthetic-cookie-2"})
        browser.context = SimpleNamespace(add_cookies=AsyncMock())
        return browser, form

    def patch_browser(self, browser):
        @asynccontextmanager
        async def context(*args):
            yield browser
        return patch("app.router_service.BrowserSession", side_effect=context)

    async def test_new_form_extracts_refresh_cookie_and_validates_with_bearer(self):
        browser, form = self.browser(bundle())
        status, text = profile(1000000)
        browser.page.evaluate.return_value = {"status": status, "text": text}
        with self.patch_browser(browser):
            result = await RouterService().extract("synthetic-user", "synthetic-password", None, RuntimeSettings())
        self.assertEqual(result, credential("synthetic-cookie-2") | {"quota": 2.0, "user_agent": ""})
        form['form input[name="username"]'].fill.assert_awaited_once()
        form['form input[name="password"][type="password"]'].fill.assert_awaited_once()
        form['form button[type="submit"]'].click.assert_awaited_once()
        browser.cookies.assert_awaited_once_with(REFRESH_PATH)
        call = browser.page.evaluate.await_args.args[1]
        self.assertEqual(call['headers']['Authorization'], 'Bearer synthetic-access-token')
        self.assertEqual(call['redirect'], 'manual')

    async def test_new_form_stops_at_2fa(self):
        browser, _ = self.browser(reply({"require_verification": True, "flow_token": "synthetic"}))
        with self.patch_browser(browser), self.assertRaises(TaskError) as error:
            await RouterService().extract("synthetic-user", "synthetic-password", None, RuntimeSettings())
        self.assertEqual(error.exception.code, 'needs_manual')
        browser.page.evaluate.assert_not_awaited()

    async def test_old_credentials_still_report_expired_on_upstream_401(self):
        browser, _ = self.browser()
        browser.page.evaluate.return_value = {"status": 401, "text": '{}'}
        with self.patch_browser(browser), self.assertRaises(TaskError) as error:
            await RouterService().validate({'session': 'old-synthetic', 'api_user': '42'}, None, RuntimeSettings())
        self.assertEqual(error.exception.code, 'invalid')
        self.assertEqual(browser.context.add_cookies.await_args.args[0][0]['name'], 'session')

    async def test_refresh_rotates_before_first_followup_request(self):
        browser, _ = self.browser()
        creds = credential()
        calls = []

        async def evaluate(_script, payload):
            path = payload['path']
            calls.append(path)
            if path == REFRESH_PATH:
                self.assertEqual(payload['method'], 'POST')
                self.assertEqual(payload['headers']['X-Auth-Session'], 'synthetic-sid')
                self.assertNotIn('Authorization', payload['headers'])
                status, text = bundle()
            else:
                self.assertEqual(creds['session'], 'synthetic-cookie-2')
                self.assertEqual(payload['headers']['Authorization'], 'Bearer synthetic-access-token')
                status, text = profile(500000)
            return {'status': status, 'text': text}

        browser.page.evaluate.side_effect = evaluate
        with self.patch_browser(browser):
            result = await RouterService().validate(creds, None, RuntimeSettings())
        self.assertEqual(result['quota'], 1)
        self.assertEqual(calls, [REFRESH_PATH, '/api/user/self'])
        cookie = browser.context.add_cookies.await_args.args[0][0]
        self.assertEqual((cookie['name'], cookie['path']), (REFRESH_COOKIE, '/api/user/auth'))

    async def test_refresh_does_not_overwrite_mismatched_user(self):
        browser, _ = self.browser()
        status, text = bundle(15)
        browser.page.evaluate.return_value = {'status': status, 'text': text}
        persist = Mock()
        creds = credential() | {'_persist_rotated_session': persist}
        with self.patch_browser(browser), self.assertRaises(TaskError) as error:
            await RouterService().validate(creds, None, RuntimeSettings())
        self.assertEqual(error.exception.code, 'invalid')
        persist.assert_not_called()
        self.assertEqual(browser.page.evaluate.await_count, 1)

    async def test_refresh_and_checkin_posts_require_private_marker(self):
        session = BrowserSession(None, RuntimeSettings())
        for path in (REFRESH_PATH, NEW_CHECKIN_PATH):
            route = SimpleNamespace(request=SimpleNamespace(url=session.origin + path, method='POST', headers={}),
                                    abort=AsyncMock(), continue_=AsyncMock())
            await session.protect_destination(route)
            route.abort.assert_awaited_once()
            route.request.headers = {REQUEST_MARKER: session.request_marker, 'accept': 'application/json'}
            await session.protect_destination(route)
            route.continue_.assert_awaited_once_with(headers={'accept': 'application/json'})

    async def checkin(self, after, receipt, expected, post_error=None):
        calls = []
        callback = Mock()
        browser, _ = self.browser()
        browser.api = AsyncMock()

        async def api(path, method='GET', **kwargs):
            calls.append((path, method))
            if path == NEW_CHECKIN_PATH:
                self.assertEqual(method, 'POST')
                callback.assert_called_once()
                if post_error:
                    raise post_error
                return receipt
            return profile(50000000, 0) if len(calls) == 1 else after

        browser.api.side_effect = api
        service = RouterService()

        @asynccontextmanager
        async def signed_in(*args):
            yield browser

        with patch.object(service, 'signed_in', signed_in), patch('app.router_service.asyncio.sleep', new=AsyncMock()):
            if post_error:
                with self.assertRaises(TaskError) as error:
                    await service.checkin(credential(), None, RuntimeSettings(), on_submit=callback)
                self.assertEqual(error.exception.code, expected)
                result = None
            else:
                result = await service.checkin(credential(), None, RuntimeSettings(), on_submit=callback)
                self.assertEqual(result['code'], expected)
        self.assertEqual(calls.count((NEW_CHECKIN_PATH, 'POST')), 1)
        self.assertEqual(calls[0], ('/api/user/self', 'GET'))
        return result

    async def test_variable_reward_requires_same_day_receipt_and_real_gain(self):
        day = beijing_day(time.time())
        result = await self.checkin(profile(51450000, 50000), reply({'quota_awarded': 1500000, 'checkin_date': day}), 'signed')
        self.assertEqual(result['reward_amount'], 3)
        for receipt in ({'quota_awarded': 2000000, 'checkin_date': day}, {'quota_awarded': 1500000, 'checkin_date': '2020-01-01'}):
            result = await self.checkin(profile(51500000), reply(receipt), 'uncertain')
            self.assertIsNone(result['reward_amount'])

    async def test_already_signed_does_not_claim_new_credit(self):
        result = await self.checkin(None, (200, '{"success":false,"message":"Already checked in today"}'), 'already_signed')
        self.assertNotIn('reward_amount', result)

    async def test_post_timeout_not_resent(self):
        await self.checkin(None, None, 'uncertain', post_error=TaskError('uncertain', 'synthetic lost response'))

    async def test_refresh_timeout_not_retried(self):
        browser, _ = self.browser()
        browser.page.evaluate.side_effect = BrowserError('Execution context was destroyed')
        with self.assertRaises(TaskError) as error:
            await browser.api(REFRESH_PATH, method='POST')
        self.assertEqual(error.exception.code, 'upstream_error')
        self.assertFalse(error.exception.retry_proxy)
        self.assertEqual(browser.page.evaluate.await_count, 1)


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = base.ApiTests.asyncSetUp
    asyncTearDown = base.ApiTests.asyncTearDown

    def install(self, identifier, credentials):
        self.store.execute('UPDATE accounts SET result_enc=? WHERE id=?',
                           (self.store.vault.seal(credentials, f'result:{identifier}'), identifier))

    async def test_rotation_is_durable_and_conflict_never_overwrites(self):
        identifier = base.account(self.store)
        self.install(identifier, credential())
        current = self.store.account(identifier)
        self.engine.prepare_credential_rotation(current)
        persist = current['result']['_persist_rotated_session']
        persist('synthetic-cookie-2')
        self.assertEqual(self.store.account(identifier)['result'], credential('synthetic-cookie-2'))
        persist('synthetic-cookie-3')
        self.assertEqual(current['result']['session'], 'synthetic-cookie-3')
        self.install(identifier, credential('synthetic-newer'))
        with self.assertRaises(TaskError):
            persist('synthetic-stale')
        self.assertEqual(self.store.account(identifier)['result'], credential('synthetic-newer'))

    async def test_auto_repair_prepares_new_credentials_and_verifies_variable_reward(self):
        identifier = base.account(self.store, validity='invalid')
        self.store.set_meta('settings', self.store.settings().model_copy(update={'auto_reextract': True}).model_dump_json())
        self.service.extract = AsyncMock(return_value=credential() | {'quota': 10})

        async def checkin(creds, route, settings, *, before_submit, on_submit):
            creds['_persist_rotated_session']('synthetic-cookie-2')
            self.assertEqual(self.store.account(identifier)['result']['session'], 'synthetic-cookie-2')
            now = time.time()
            before_submit({'quota': 5000000, 'used_quota': 0}, now)
            on_submit()
            return {'code': 'signed', 'message': 'synthetic', 'quota': 13, 'quota_before': 10, 'quota_after': 13,
                    'used_before': 0, 'used_after': 0, 'receipt_code': 'accepted', 'receipt_reward': 3,
                    'observed_before': now, 'observed_after': time.time(), 'claimed_at': now}

        self.service.checkin = AsyncMock(side_effect=checkin)
        job_id, _ = self.store.enqueue('checkin', identifier, source='test')
        await self.engine.run_job(self.engine.claim())
        job = self.store.one('SELECT * FROM jobs WHERE id=?', (job_id,))
        self.assertEqual(job['status'], 'signed', job['message'])
        self.assertEqual(self.store.checkin_balance(account_id=identifier)['earned'], 3)
        self.service.checkin.assert_awaited_once()

    async def test_new_session_is_not_exposed_as_legacy_but_backed_up(self):
        modern = base.account(self.store, 'modern-synthetic')
        legacy = base.account(self.store, 'legacy-synthetic')
        self.install(modern, credential())
        current = self.store.account(modern)
        self.assertFalse(self.store.public_account(current)['has_legacy_credentials'])
        self.assertEqual((await self.client.get(f'/api/v1/accounts/{modern}/credentials')).status_code, 409)
        exported = await self.client.post('/api/v1/accounts/export', json={'ids': [modern, legacy]})
        self.assertEqual(exported.json(), [{'cookies': {'session': 'valid'}, 'api_user': '42'}])
        document = await export_document(self.client)
        self.assertEqual(next(item['result'] for item in document['accounts'] if item['username'] == 'modern-synthetic'), credential())


if __name__ == '__main__':
    unittest.main()
