"""Browser-side adapter for anyrouter.top.

Every request to the site — login, profile check and the sign-in call made by the vendored
script — is issued from inside a real Chromium page with `fetch`, so it shares the page's
connection, cookies and exit IP. The site sits behind a WAF whose JS challenge cookie is bound
to the client IP; requests made from a separate HTTP client (or through a rotating proxy) would
be challenged again, which is exactly what the in-page approach avoids.
"""
import asyncio
import json
import math
import secrets
import sys
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

from playwright.async_api import Error as BrowserError
from playwright.async_api import TimeoutError as BrowserTimeout
from playwright.async_api import async_playwright

from app.config import TARGET_ORIGIN
from app.providers import NEW_API_SESSION, ORIGINS, origin_for, uses_access_token, uses_new_api, uses_new_checkin, verified_reward
from app.checkin_state import balance_credit, beijing_day, finite_amount, fixed_reward
from app.console_data import read_console
from app.errors import TaskError
from app.proxy import allowed_destination
from app.responses import checkin_result, is_waf_challenge, profile_result, parse_response
from app.vendor import anyrouter_checkin

anyrouter_checkin.print = lambda *args, **kwargs: None
DEBUG = bool(__import__('os').environ.get('ANY_BROWSER_DEBUG'))
CHECKIN_PATH = '/api/user/sign_in'
NEW_CHECKIN_PATH = '/api/user/checkin'
REFRESH_PATH = '/api/user/auth/refresh'
REFRESH_COOKIE = 'new_api_refresh'
REFRESH_COOKIE_PATH = '/api/user/auth'
LOGIN_PATH = '/api/user/login'
MAX_RESPONSE_BYTES = 1048576
REQUEST_MARKER = 'x-any-assistant-checkin'

FETCH = '''async ({path, method, headers, body, timeout, redirect}) => {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(path, {mode: 'same-origin', method, headers, body: body ?? undefined, credentials: 'include', cache: 'no-store', redirect, signal: controller.signal});
    const text = await response.text();
    return {status: response.status, type: response.type, text: text.slice(0, 1048576)};
  } finally {
    clearTimeout(timer);
  }
}'''


def quota_of(profile, field='quota'):
    quota = profile.get(field)
    if not isinstance(quota, (int, float)) or isinstance(quota, bool):
        return None
    try:
        amount = quota / 500000
        return amount if math.isfinite(amount) else None
    except OverflowError:
        return None


def api_headers(credentials):
    headers = {'Accept': 'application/json', 'Cache-Control': 'no-store'}
    if 'api_user' in credentials:
        headers['New-Api-User'] = str(credentials['api_user'])
    return headers


def check_access_token_response(status, text, permission):
    if status == 401:
        raise TaskError('invalid', 'AnyRouter 访问令牌无效、已过期或已撤销，请在账号列表更新令牌')
    if status != 403:
        return
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return
    if isinstance(payload, dict) and payload.get('code') == 'ACCESS_TOKEN_SCOPE_DENIED':
        raise TaskError('permission_denied', f'AnyRouter 访问令牌缺少「{permission}」权限，请在 AnyRouter 中勾选后重试')


def checkin_gain(before, after):
    return balance_credit({'quota': quota_of(before), 'used_quota': quota_of(before, 'used_quota')},
                          {'quota': quota_of(after), 'used_quota': quota_of(after, 'used_quota')})


def same_origin(url, origin):
    try:
        address = urlsplit(url)
        return address.scheme == 'https' and address.netloc.lower() in (urlsplit(origin).netloc, urlsplit(origin).netloc + ':443')
    except ValueError:
        return False


def auth_bundle(status, text, expected_id=None, expected_sid=None):
    payload = parse_response(status, text)
    data = payload.get('data')
    if payload.get('success') is not True or not isinstance(data, dict):
        raise TaskError('upstream_error', 'AnyRouter 未返回有效的新版登录会话')
    if data.get('require_verification') or data.get('flow_token') or data.get('require_2fa') or data.get('requires_2fa'):
        raise TaskError('needs_manual', 'AnyRouter 登录需要二次验证，已停止自动登录')
    profile = profile_result(200, json.dumps({'success': True, 'data': data.get('user')}), expected_id)
    access_token = data.get('access_token')
    session = data.get('session')
    sid = session.get('sid') if isinstance(session, dict) else None
    if (not isinstance(access_token, str) or not access_token.isascii() or not access_token.isprintable()
            or not 1 <= len(access_token) <= 16384 or any(c.isspace() for c in access_token)
            or not isinstance(sid, str) or not sid.isascii() or not all(c.isalnum() or c in '_-' for c in sid)
            or not 1 <= len(sid) <= 128):
        raise TaskError('missing_session', 'AnyRouter 登录没有返回完整访问令牌或会话 ID')
    if expected_sid is not None and sid != expected_sid:
        raise TaskError('invalid', 'AnyRouter 返回的会话与保存的会话不符，未更新凭证')
    return access_token, sid, str(profile['id'])


def reported_reward(payload, day):
    data = payload.get('data')
    if not isinstance(data, dict) or data.get('checkin_date') != day:
        return None
    raw = data.get('quota_awarded')
    return raw / 500000 if type(raw) is int and 0 < raw <= 2**53 else None


def matches_reported_reward(gain, reward):
    return finite_amount(gain) and finite_amount(reward) and reward > 0 and abs(gain - reward) < 0.000001


def navigation_error(error):
    text = str(error)
    return any(marker in text for marker in ('Execution context was destroyed', 'Cannot find context', 'navigating', 'detached', 'Frame was detached'))


def translate(error, stage=''):
    text = str(error)
    if DEBUG:
        print(f'[browser error during {stage}: {type(error).__name__}]', flush=True)
    if 'Executable doesn' in text or 'playwright install' in text:
        return TaskError('browser_missing', '浏览器运行环境未安装，请运行 python -m playwright install chromium')
    if any(marker in text for marker in ('net::ERR_', 'ECONNRESET', 'ECONNREFUSED', 'ETIMEDOUT', 'Failed to fetch', 'NetworkError', 'AbortError')):
        return TaskError('network_error', '浏览器网络连接中断，可更换代理', retry_proxy=True)
    return TaskError('login_error', '登录页面发生变化或浏览器操作失败，请检查网站')


class BrowserSession:
    def __init__(self, route, settings, provider='anyrouter'):
        self.provider = provider
        self.origin = origin_for(provider)
        self.route = route
        self.settings = settings
        self.manager = None
        self.browser = None
        self.context = None
        self.page = None
        self.user_agent = ''
        self.request_marker = secrets.token_urlsafe(24)
        self.access_token = None

    async def __aenter__(self):
        self.manager = async_playwright()
        runtime = await self.manager.__aenter__()
        try:
            proxy = self.route.browser_proxy if self.route else None
            arguments = ['--disable-quic', '--disable-background-networking', '--disable-component-update',
                         '--disable-blink-features=AutomationControlled', '--force-webrtc-ip-handling-policy=disable_non_proxied_udp',
                         '--disable-gpu', '--renderer-process-limit=2', '--disable-extensions', '--disable-default-apps',
                         '--js-flags=--max-old-space-size=160']
            if proxy:
                arguments.append('--host-resolver-rules=MAP * ~NOTFOUND,EXCLUDE localhost,EXCLUDE 127.0.0.1')
            self.browser = await runtime.chromium.launch(headless=True, proxy=proxy, args=arguments)
            major = self.browser.version.split('.')[0]
            platform = 'Windows NT 10.0; Win64; x64' if sys.platform == 'win32' else 'X11; Linux x86_64'
            self.user_agent = f'Mozilla/5.0 ({platform}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36'
            self.context = await self.browser.new_context(locale='zh-CN', viewport={'width': 1280, 'height': 800}, proxy=proxy,
                                                          service_workers='block', accept_downloads=False, user_agent=self.user_agent)
            self.context.set_default_timeout(self.settings.connect_timeout * 1000)

            await self.context.route('**/*', self.protect_destination)
            self.page = await self.context.new_page()
            return self
        except BaseException:
            await self.__aexit__(None, None, None)
            raise

    async def protect_destination(self, request_route):
        request = request_route.request
        address = urlsplit(request.url)
        if getattr(request, 'resource_type', None) in ('image', 'media', 'font'):
            await request_route.abort()
        elif address.hostname and not allowed_destination(address.hostname):
            await request_route.abort()
        elif any(address.hostname == urlsplit(value).hostname or (address.hostname or '').endswith('.' + urlsplit(value).hostname)
                 for value in ORIGINS.values() if value != self.origin):
            await request_route.abort()
        elif address.hostname == urlsplit(self.origin).hostname and (
            address.path == CHECKIN_PATH
            or (self.provider == 'anyrouter' and (address.path == REFRESH_PATH
                or address.path == NEW_CHECKIN_PATH and request.method != 'GET'))
            or (self.provider == 'agentrouter' and address.path == '/api/user/self')
        ):
            headers = dict(request.headers)
            marker = headers.pop(REQUEST_MARKER, None)
            expected = 'GET' if address.path == '/api/user/self' else 'POST'
            if not same_origin(request.url, self.origin) or request.method != expected or marker != self.request_marker:
                await request_route.abort()
            else:
                await request_route.continue_(headers=headers)
        else:
            await request_route.continue_()

    async def __aexit__(self, *args):
        # A second cancel (for example stop during a timeout) must not release
        # the global execution slot while Chromium is still being closed.
        cleanup = asyncio.create_task(self.close())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def close(self):
        # Closing must never stall the serial queue: each stage is bounded, and stopping the driver kills the browser regardless.
        try:
            if self.browser:
                await asyncio.wait_for(self.browser.close(), 15)
        except (Exception, asyncio.TimeoutError):
            pass
        finally:
            self.browser = None
            self.context = None
            if self.manager:
                try:
                    await asyncio.wait_for(self.manager.__aexit__(None, None, None), 15)
                except (Exception, asyncio.TimeoutError):
                    pass

    async def open(self, path, deadline):
        # Navigation covers the whole page load through the proxy, so it gets the remaining login budget rather than the connect timeout.
        budget = max(0.001, min(deadline - time.monotonic(), self.settings.login_timeout))
        try:
            await self.page.goto(self.origin + path, wait_until='domcontentloaded', timeout=budget * 1000)
        except BrowserTimeout:
            if await self.challenge_visible():
                raise TaskError('needs_manual', '网站要求人工验证，未更换代理') from None
            raise TaskError('network_error', '网站页面连接超时，可切换代理', retry_proxy=True) from None
        await self.settle(deadline)

    async def settle(self, deadline):
        # The WAF challenge page reloads itself once its script has set the cookie; wait until the real page is showing.
        while True:
            try:
                if not is_waf_challenge(await self.page.content()):
                    return
            except BrowserError as error:
                if not navigation_error(error):
                    raise
            if time.monotonic() > deadline:
                raise TaskError('upstream_error', '网站验证页面未在规定时间内完成，可更换代理重试', retry_proxy=True)
            await asyncio.sleep(0.3)

    async def quietly(self, operation):
        try:
            return await operation()
        except BrowserError as error:
            if navigation_error(error):
                return None
            raise

    async def challenge_visible(self):
        for selector in ('[data-sitekey]', 'input[name="cf-turnstile-response"]', 'iframe[src*="captcha"]', 'iframe[src*="challenges.cloudflare.com"]', '#nocaptcha', '.nc-container'):
            locator = self.page.locator(selector)
            count = await self.quietly(locator.count) or 0
            for position in range(count):
                if await self.quietly(locator.nth(position).is_visible):
                    return True
        for text in ('请完成验证', '验证您是真人', 'Verify you are human', '人机验证'):
            if await self.quietly(self.page.get_by_text(text, exact=False).count):
                return True
        return False

    async def dismiss_dialogs(self):
        # The site opens a "系统公告" dialog over the login form; anything left open swallows the submit click.
        for locator in (self.page.get_by_role('button', name='关闭公告', exact=True),
                        self.page.get_by_role('button', name='今日关闭', exact=True),
                        self.page.locator('[role="dialog"] button[aria-label="close"]')):
            if await self.quietly(locator.count) and await self.quietly(locator.first.is_visible):
                try:
                    await locator.first.click(timeout=3000)
                except (BrowserTimeout, BrowserError):
                    continue
                await asyncio.sleep(0.4)
                return True
        return False

    async def api(self, path, *, method='GET', headers=None, body=None, timeout=30000, deadline=None):
        if not path.startswith('/api/') or '\\' in path:
            raise TaskError('upstream_error', '当前请求不是站点 API，已阻止发送凭证或请求')
        deadline = deadline or time.monotonic() + self.settings.login_timeout
        request_headers = dict(headers or {})
        endpoint = urlsplit(path).path
        if endpoint in (CHECKIN_PATH, NEW_CHECKIN_PATH, REFRESH_PATH) and method == 'POST':
            request_headers[REQUEST_MARKER] = self.request_marker
        if self.provider == 'agentrouter' and endpoint == '/api/user/self':
            request_headers[REQUEST_MARKER] = self.request_marker
        if self.access_token:
            request_headers['Authorization'] = 'Bearer ' + self.access_token
        redirect = 'follow' if method == 'GET' and not self.access_token else 'manual'
        payload = {'path': path, 'method': method, 'headers': request_headers, 'body': body, 'redirect': redirect}
        uncertain_message = ('AnyRouter 会话续期响应未确认，请重新提取凭证' if endpoint == REFRESH_PATH
                             else '签到请求可能已发送，但响应未确认；不会立即重复提交')
        for attempt in range(4):
            if not same_origin(getattr(self.page, 'url', self.origin), self.origin):
                raise TaskError('upstream_error', '当前页面不属于该账号平台，已阻止发送凭证或请求')
            payload['timeout'] = min(timeout, max(1, int((deadline - time.monotonic()) * 1000)))
            try:
                result = await self.page.evaluate(FETCH, payload)
            except BrowserError as error:
                if method != 'GET':
                    raise TaskError('upstream_error' if endpoint == REFRESH_PATH else 'uncertain', uncertain_message) from None
                if navigation_error(error) and attempt < 3:
                    await self.settle(deadline)
                    continue
                raise translate(error) from None
            if result.get('type') == 'opaqueredirect' or 300 <= result['status'] < 400:
                raise TaskError('upstream_error' if method == 'GET' or endpoint == REFRESH_PATH else 'uncertain',
                                '网站请求返回重定向，未自动跟随或重复提交')
            if is_waf_challenge(result['text']):
                if method != 'GET':
                    raise TaskError('needs_manual' if endpoint == REFRESH_PATH else 'uncertain',
                                    '网站请求返回验证页面，结果未确认；不会自动重发或切换代理')
                await self.page.reload(wait_until='domcontentloaded', timeout=payload['timeout'])
                await self.settle(deadline)
                continue
            return result['status'], result['text']
        raise TaskError('upstream_error', '网站反复返回验证页面，本次未判定凭证失效；可更换代理', retry_proxy=True)

    async def cookies(self, path=''):
        cookie_list = await self.context.cookies([self.origin + path])
        return {cookie['name']: cookie['value'] for cookie in cookie_list if cookie.get('value')}


class PageClient:
    """Minimal httpx-like client handed to the vendored script; the request is performed by the page."""

    def __init__(self, session, loop, on_submit=None):
        self.session = session
        self.loop = loop
        self.response = None
        self.sent = False
        self.on_submit = on_submit

    def post(self, url, *, headers, timeout):
        address = urlsplit(url)
        if address.scheme != 'https' or address.hostname != urlsplit(TARGET_ORIGIN).hostname or address.path != '/api/user/sign_in':
            raise TaskError('script_error', '脚本目标地址不在允许范围内')
        if not self.sent and self.on_submit:
            self.on_submit()
        self.sent = True
        future = asyncio.run_coroutine_threadsafe(
            self.session.api(address.path, method='POST', headers=dict(headers), timeout=int(timeout * 1000)), self.loop)
        status, text = future.result(timeout + 15)
        self.response = SimpleNamespace(status_code=status, text=text, json=lambda: json.loads(text))
        return self.response


class RouterService:
    @asynccontextmanager
    async def signed_in(self, credentials, route, settings):
        token_auth = uses_access_token(credentials)
        if not token_auth and (not credentials or not credentials.get('session') or not str(credentials.get('api_user', '')).isdigit()):
            raise TaskError('invalid', '尚未获取凭证，请先提取')
        try:
            provider = credentials.get('provider', 'anyrouter')
            if token_auth and provider != 'anyrouter':
                raise TaskError('invalid', '访问令牌仅适用于 AnyRouter')
            async with BrowserSession(route, settings, provider) as session:
                deadline = time.monotonic() + settings.login_timeout
                if token_auth:
                    await session.open('/sign-in', deadline)
                    session.access_token = credentials['access_token']
                    yield session
                    return
                if provider == 'anyrouter' and uses_new_api(credentials):
                    await session.open('/sign-in', deadline)
                    await self.resume_anyrouter(session, credentials, deadline)
                    yield session
                    return
                await session.context.add_cookies([{'name': 'session', 'value': credentials['session'], 'domain': urlsplit(session.origin).hostname,
                                                    'path': '/', 'secure': True, 'httpOnly': True, 'sameSite': 'Lax'}])
                await session.open('/login', deadline)
                yield session
        except TaskError:
            raise
        except BrowserTimeout:
            raise TaskError('network_error', '网站页面加载超时，可切换代理', retry_proxy=True) from None
        except BrowserError as error:
            raise translate(error, 'extract') from None

    async def resume_anyrouter(self, session, credentials, deadline):
        sid = credentials.get('session_id')
        if not isinstance(sid, str) or not 1 <= len(sid) <= 128 or not sid.isascii() or not all(c.isalnum() or c in '_-' for c in sid):
            raise TaskError('invalid', 'AnyRouter 会话 ID 缺失或无效，请重新提取')
        await session.context.add_cookies([{'name': REFRESH_COOKIE, 'value': credentials['session'],
                                            'domain': urlsplit(session.origin).hostname, 'path': REFRESH_COOKIE_PATH,
                                            'secure': True, 'httpOnly': True, 'sameSite': 'Strict'}])
        status, text = await session.api(REFRESH_PATH, method='POST', headers={'X-Auth-Session': sid}, deadline=deadline)
        token, _, _ = auth_bundle(status, text, credentials['api_user'], sid)
        cookies = await session.cookies(REFRESH_PATH)
        refreshed = cookies.get(REFRESH_COOKIE)
        if not refreshed or refreshed == credentials['session']:
            raise TaskError('missing_session', 'AnyRouter 没有返回轮换后的刷新凭证，请重新提取')
        if persist := credentials.get('_persist_rotated_session'):
            persist(refreshed)
        else:
            credentials['session'] = refreshed
        session.access_token = token

    async def validate(self, credentials, route, settings):
        async with self.signed_in(credentials, route, settings) as session:
            profile = await self.read_profile(session, credentials)
            return {'profile': profile, 'quota': quota_of(profile)}

    async def read_profile(self, session, credentials):
        status, text = await session.api('/api/user/self', headers=api_headers(credentials))
        if uses_access_token(credentials):
            check_access_token_response(status, text, '个人资料 → 查看')
        return profile_result(status, text, credentials.get('api_user'))

    async def token_checkin_status(self, session, credentials):
        status, text = await session.api(NEW_CHECKIN_PATH, headers=api_headers(credentials))
        check_access_token_response(status, text, '钱包 → 查看')
        payload = parse_response(status, text)
        data = payload.get('data')
        stats = data.get('stats') if isinstance(data, dict) else None
        if payload.get('success') is not True or not isinstance(stats, dict) or type(stats.get('checked_in_today')) is not bool:
            raise TaskError('upstream_error', 'AnyRouter 未返回有效的签到状态，请检查网站签到功能后重试')
        return stats['checked_in_today']

    async def identify_access_token(self, token, route, settings):
        credentials = {'access_token': token}
        async with self.signed_in(credentials, route, settings) as session:
            profile = await self.read_profile(session, credentials)
            await self.token_checkin_status(session, credentials | {'api_user': str(profile['id'])})
            return profile

    async def insights(self, credentials, route, settings, options):
        async with self.signed_in(credentials, route, settings) as session:
            return await read_console(session, credentials, settings, options)

    async def agent_login_checkin(self, username, password, route, settings, *, on_submit=None, before_credentials=None):
        """AgentRouter uses a fresh login and GET /user/self, not AnyRouter's POST."""
        before, observed_before = None, None
        logs = []
        if before_credentials:
            try:
                async with self.signed_in(before_credentials, route, settings) as previous:
                    status, text = await previous.api('/api/user/self', headers=api_headers(before_credentials))
                    before = profile_result(status, text, before_credentials['api_user'])
                    observed_before = time.time()
                    if quota_of(before) is None:
                        before = None
            except TaskError:
                logs.append('登录前真实余额读取失败；不使用缓存余额或登录响应默认值计算新增')
        async with BrowserSession(route, settings, 'agentrouter') as session:
            await session.open('/login', time.monotonic() + settings.login_timeout)
            if await session.challenge_visible():
                raise TaskError('needs_manual', 'AgentRouter 要求人工验证，已停止登录')
            if on_submit:
                on_submit()
            claimed_at = time.time()
            status, text = await session.api('/api/user/login', method='POST', headers={'Content-Type': 'application/json'},
                                             body=json.dumps({'username': username, 'password': password}))
            login = parse_response(status, text)
            if login.get('success') is not True:
                message = str(login.get('message', ''))
                code = 'needs_manual' if any(word in message.lower() for word in ('验证', 'captcha', 'turnstile', '频繁')) else 'invalid_credentials'
                raise TaskError(code, 'AgentRouter 登录未通过，请检查账号密码或网站验证要求')
            login_profile = profile_result(status, text, None)
            cookies = await session.cookies()
            if not cookies.get('session'):
                raise TaskError('missing_session', 'AgentRouter 登录没有返回完整凭证')
            credentials = {'provider': 'agentrouter', 'session': cookies['session'], 'api_user': str(login_profile['id'])}
            async def profile():
                code, body = await session.api('/api/user/self', headers=api_headers(credentials))
                return profile_result(code, body, credentials['api_user'])
            # Login replies can contain default zero quota/usage fields. Prefer
            # an actual user/self observation made before the fresh login. If
            # credentials were absent/expired, the first post-login query only
            # establishes a baseline and cannot prove credit received earlier.
            if before is None or str(before.get('id')) != credentials['api_user']:
                before = await profile()
                observed_before = time.time()
                logs.append('登录前余额未核实；首次查询仅建立余额基数，之前已发放的额度不计入本轮新增')
            after, observed_after, gain = {}, observed_before, None
            logs.append('AgentRouter：全新隔离会话登录；使用用户信息查询的真实前后余额，不使用登录响应中的默认余额')
            if quota_of(before) is None:
                logs.append('首次查询未返回有效余额，无法核实本轮新增；不会把账号总余额计入奖励')
            for attempt in range(3):
                try:
                    after = await profile()
                    observed_after = time.time()
                    gain = checkin_gain(before, after)
                except TaskError:
                    logs.append('AgentRouter 最新余额读取失败，未把登录成功当成到账')
                    break
                if verified_reward('agentrouter', gain):
                    break
                if attempt < 2:
                    await asyncio.sleep(1)
            signed = verified_reward('agentrouter', gain)
            code = 'signed' if signed else 'no_credit' if gain == 0 else 'uncertain'
            message = f'AgentRouter 已核实本轮新增 ${gain:.4f}' if signed else 'AgentRouter 登录已完成，真实前后余额未核实新增额度，本轮不计入新增统计'
            quota_before, quota_after = quota_of(before), quota_of(after)
            if quota_before is not None and quota_after is not None:
                logs.append(f'签到前 ${quota_before:.4f} → 签到后 ${quota_after:.4f}；余额变化 ${quota_after - quota_before:+.4f}')
            result = {'code': code, 'message': message, 'quota': quota_after if quota_after is not None else quota_before,
                      'quota_before': quota_before, 'quota_after': quota_after, 'used_before': quota_of(before, 'used_quota'),
                      'used_after': quota_of(after, 'used_quota'), 'verified_gain': gain, 'reward_amount': gain if signed else None,
                      'receipt_code': 'accepted', 'observed_before': observed_before, 'observed_after': observed_after,
                      'claimed_at': claimed_at, 'logs': logs}
            return credentials | {'quota': result['quota'], 'checkin_result': result}

    async def checkin(self, credentials, route, settings, *, before_submit=None, on_submit=None, attempt_limit=3, attempt_offset=0):
        if not 1 <= attempt_limit <= 3 or not 0 <= attempt_offset <= 2 or attempt_limit + attempt_offset > 3:
            raise ValueError('签到最多尝试三次')
        async with self.signed_in(credentials, route, settings) as session:
            if uses_new_checkin(credentials):
                return await self.checkin_new_api(credentials, session, before_submit, on_submit)

            async def read_profile():
                status, text = await session.api('/api/user/self', headers=api_headers(credentials))
                return profile_result(status, text, credentials['api_user'])

            before = await read_profile()
            observed_before = time.time()
            if quota_of(before) is None:
                raise TaskError('upstream_error', '未读取到有效的签到前余额，本次未提交签到，请稍后重试')
            if before_submit:
                observed = before_submit(before, observed_before)
                if observed:
                    return observed
            client = PageClient(session, asyncio.get_running_loop(), on_submit)
            provider = SimpleNamespace(domain=TARGET_ORIGIN, sign_in_path=CHECKIN_PATH)
            headers = api_headers(credentials) | {'Origin': TARGET_ORIGIN, 'Referer': TARGET_ORIGIN + '/console'}
            claimed_at = time.time()
            observed_after = observed_before
            after, gain, receipt_code = {}, None, None
            code, message = 'uncertain', '尚未确认签到到账'
            logs, submissions, currency = [], 0, '$'

            def same_day():
                return len({beijing_day(at) for at in (observed_before, claimed_at, observed_after, time.time())}) == 1

            def zero_credit():
                return gain == 0 and quota_of(before, 'used_quota') is not None and quota_of(after, 'used_quota') is not None

            for attempt in range(1, attempt_limit + 1):
                if attempt > 1:
                    await asyncio.sleep(1)
                    try:
                        after = await read_profile()
                        observed_after = time.time()
                        gain = checkin_gain(before, after)
                    except TaskError:
                        code, message = 'uncertain', '再次签到前余额读取失败，停止重试并保留待确认'
                        break
                    if not same_day():
                        code, message = 'uncertain', '签到核验跨越北京时间 00:00，停止重试并保留待确认'
                        break
                    if fixed_reward(gain):
                        code, message = 'signed', '延迟到账已确认新增 $25.0000，停止继续签到'
                        break
                    if not zero_credit():
                        code, message = 'uncertain', '再次签到前余额或消耗无法确认净新增为零，停止重试'
                        break
                baseline = after if attempt > 1 else before
                logs.append(f'第 {attempt + attempt_offset}/3 次签到前余额 {currency}{quota_of(baseline):.4f}')
                client.response = None
                try:
                    async with asyncio.timeout(75):
                        await asyncio.to_thread(anyrouter_checkin.execute_check_in, client, 'selected-account', provider, headers)
                except TimeoutError:
                    raise TaskError('uncertain' if client.sent else 'script_error', '签到操作超时，结果未确认，停止继续提交') from None
                except TaskError:
                    raise
                except Exception:
                    raise TaskError('uncertain' if client.sent else 'script_error', '签到响应未确认，停止继续提交') from None
                submissions += 1
                if client.response is None:
                    raise TaskError('uncertain' if client.sent else 'script_error', '签到没有返回响应，停止继续提交')
                try:
                    receipt_code, message = checkin_result(client.response.status_code, client.response.text)
                except TaskError as error:
                    if error.retry_proxy:
                        raise TaskError('uncertain', '签到已提交但回执异常，停止继续提交') from None
                    raise
                receipt = json.loads(client.response.text)
                receipt_message = str(receipt.get('message', receipt.get('msg', ''))).strip()
                for value in (credentials.get('session'), str(credentials.get('api_user', ''))):
                    if value:
                        receipt_message = receipt_message.replace(value, '[已隐藏]')
                receipt_message = ''.join(character for character in receipt_message if character.isprintable())[:300]
                logs.append(f'第 {attempt + attempt_offset}/3 次网站签到接口返回 HTTP {client.response.status_code}；success={receipt.get("success")}；message={receipt_message or "（空）"}')
                after_read_ok = False
                for reading in range(3):
                    after_read_ok = False
                    try:
                        after = await read_profile()
                        observed_after = time.time()
                        gain = checkin_gain(before, after)
                        after_read_ok = True
                    except TaskError:
                        logs.append(f'第 {reading + 1} 次签到后余额读取失败；只重查余额')
                    if receipt_code == 'already_signed' or fixed_reward(gain):
                        break
                    if reading < 2:
                        await asyncio.sleep(1)
                if not same_day():
                    code, message = 'uncertain', '签到核验跨越北京时间 00:00，无法确定奖励归属日，保留待确认'
                    break
                if fixed_reward(gain):
                    code, message = 'signed', '签到成功，余额变化加回期间消耗后确认新增 $25.0000'
                    break
                if receipt_code == 'already_signed':
                    code, message = ('no_credit' if after_read_ok and zero_credit() else 'uncertain'), '网站提示已领取，但本轮没有核实新增额度，不计为签到成功'
                    break
                code, message = 'uncertain', '未确认固定 $25 到账，请人工核对后点击确认'
                if after_read_ok and quota_of(after) is not None:
                    logs.append(f'第 {attempt + attempt_offset}/3 次签到后余额 {currency}{quota_of(after):.4f}；本轮累计核验新增 {gain if gain is not None else "未知"}')
                if not after_read_ok or not zero_credit():
                    logs.append('余额或消耗读数不完整、发生其他金额变化或请求结果不明，停止继续签到')
                    break
                code, message = 'no_credit', '本轮已核对余额与消耗，但网站没有发放额度；未到账，不计为签到成功，可在后续任务重试'
                if attempt < attempt_limit:
                    logs.append('已核对本次未到账，将重新查余额后再次签到')
            quota_before, quota_after = quota_of(before), quota_of(after)
            used_before, used_after = quota_of(before, 'used_quota'), quota_of(after, 'used_quota')
            logs.append(f'本段共提交 {submissions} 次签到请求（本轮最多 3 次）')
            logs.append(message)
            if quota_after is not None:
                logs.append(f'签到前 {currency}{quota_before:.4f} → 签到后 {currency}{quota_after:.4f}，余额变化 {quota_after - quota_before:+.4f}')
            if used_before is not None and used_after is not None:
                logs.append(f'累计消耗 {currency}{used_before:.4f} → {currency}{used_after:.4f}；期间消耗 {used_after - used_before:+.4f}')
            return {'code': code, 'message': message, 'quota': quota_after if quota_after is not None else quota_before,
                    'quota_before': quota_before, 'quota_after': quota_after, 'used_before': used_before, 'used_after': used_after,
                    'logs': logs, 'receipt_code': receipt_code, 'verified_gain': gain, 'attempts': submissions,
                    'can_fallback': code == 'no_credit' and receipt_code == 'accepted' and after_read_ok and zero_credit() and same_day(),
                    'reward_amount': 25.0 if code == 'signed' else None,
                    'observed_before': observed_before, 'observed_after': observed_after, 'claimed_at': claimed_at}

    async def checkin_new_api(self, credentials, session, before_submit, on_submit):
        token_auth = uses_access_token(credentials)
        before = await self.read_profile(session, credentials)
        observed_before = time.time()
        before_quota, before_used = quota_of(before), quota_of(before, 'used_quota')
        if before_quota is None or before_used is None:
            raise TaskError('upstream_error', 'AnyRouter 签到前余额或消耗不完整，未提交签到')
        if before_submit and (observed := before_submit(before, observed_before)):
            return observed
        if token_auth and await self.token_checkin_status(session, credentials):
            return {'code': 'already_signed', 'message': 'AnyRouter 显示今天已签到，本轮未计新增',
                    'quota': before_quota, 'quota_before': before_quota, 'used_before': before_used, 'logs': []}
        if on_submit:
            on_submit()
        claimed_at = time.time()
        status, text = await session.api(NEW_CHECKIN_PATH, method='POST', headers=api_headers(credentials))
        if token_auth:
            check_access_token_response(status, text, '钱包 → 编辑')
        try:
            payload = parse_response(status, text)
        except TaskError as error:
            if error.code in ('invalid', 'needs_manual'):
                raise
            raise TaskError('uncertain', 'AnyRouter 签到已提交但回执未确认，不会自动重发') from None
        if payload.get('success') is not True:
            message = str(payload.get('message', '')) + ' ' + str(payload.get('message_key', ''))
            if any(word in message.lower() for word in ('captcha', 'turnstile', '验证码', '人机验证', '验证失败')):
                raise TaskError('needs_manual', 'AnyRouter 签到需要人工验证，未重发')
        receipt_code, _ = checkin_result(status, text)
        if receipt_code == 'already_signed':
            return {'code': 'already_signed', 'message': 'AnyRouter 提示今天已签到，本轮未计新增',
                    'quota': before_quota, 'quota_before': before_quota, 'quota_after': None,
                    'used_before': before_used, 'used_after': None, 'logs': []}
        day = beijing_day(claimed_at)
        reward = reported_reward(payload, day)
        gain, after, observed_after = None, {}, observed_before
        for reading in range(3):
            if reading:
                await asyncio.sleep(1)
            try:
                after = await self.read_profile(session, credentials)
            except TaskError:
                continue
            observed_after = time.time()
            gain = checkin_gain(before, after) if quota_of(after, 'used_quota') is not None else None
            if reward is None or matches_reported_reward(gain, reward):
                break
        same_day = all(beijing_day(at) == day for at in (observed_before, observed_after, time.time()))
        signed = same_day and matches_reported_reward(gain, reward)
        after_quota = quota_of(after)
        return {'code': 'signed' if signed else 'uncertain',
                'message': f'AnyRouter 已核实本轮新增 ${reward:.4f}' if signed else 'AnyRouter 已接收签到，但回执与余额未能核对到账；未重复提交',
                'quota': after_quota if after_quota is not None else before_quota, 'quota_before': before_quota,
                'quota_after': after_quota, 'used_before': before_used, 'used_after': quota_of(after, 'used_quota'),
                'observed_before': observed_before, 'observed_after': observed_after, 'claimed_at': claimed_at,
                'receipt_code': receipt_code, 'receipt_reward': reward, 'verified_gain': gain,
                'reward_amount': reward if signed else None, 'logs': []}

    async def extract(self, username, password, route, settings):
        try:
            async with BrowserSession(route, settings) as session:
                deadline = time.monotonic() + max(1, settings.login_timeout - 5)
                await session.open('/login', deadline)
                page = session.page
                while time.monotonic() < deadline:
                    if not same_origin(page.url, session.origin):
                        raise TaskError('login_error', '登录页面离开 AnyRouter，未发送账号密码')
                    if await session.challenge_visible():
                        raise TaskError('needs_manual', '登录页面需要验证码或人工验证，已跳过')
                    if await session.dismiss_dialogs():
                        continue
                    modern = urlsplit(page.url).path.rstrip('/') == '/sign-in'
                    if modern:
                        user_box = page.locator('form input[name="username"]')
                        password_box = page.locator('form input[name="password"][type="password"]')
                        submit = page.locator('form button[type="submit"]')
                    else:
                        user_box = page.get_by_placeholder('请输入您的用户名或邮箱地址', exact=True)
                        password_box = page.get_by_placeholder('请输入您的密码', exact=True)
                        submit = page.get_by_role('button', name='继续', exact=True)
                    if await session.quietly(user_box.is_visible) and await session.quietly(password_box.is_visible):
                        break
                    if not modern:
                        option = page.get_by_role('button', name='mail 使用 邮箱或用户名 登录', exact=True).first
                        if not await session.quietly(option.is_visible):
                            option = page.get_by_text('使用 邮箱或用户名 登录', exact=True).first
                        if await session.quietly(option.is_visible):
                            await option.click(timeout=self.login_step_timeout(deadline))
                    await asyncio.sleep(0.25)
                else:
                    raise TaskError('login_error', '未找到 AnyRouter 登录表单，网站可能调整了页面')
                await user_box.fill(username, timeout=self.login_step_timeout(deadline))
                await password_box.fill(password, timeout=self.login_step_timeout(deadline))
                if not same_origin(page.url, session.origin):
                    raise TaskError('login_error', '登录页面离开 AnyRouter，未提交账号密码')
                def is_login_response(response):
                    return (same_origin(response.url, session.origin) and urlsplit(response.url).path == LOGIN_PATH
                            and response.request.method == 'POST')
                try:
                    async with page.expect_response(is_login_response, timeout=self.login_step_timeout(deadline)) as response_wait:
                        await submit.click(timeout=self.login_step_timeout(deadline))
                    response = await response_wait.value
                except BrowserTimeout:
                    if await session.challenge_visible():
                        raise TaskError('needs_manual', '登录触发人工验证，已停止') from None
                    raise
                body = await response.text()
                if len(body) > MAX_RESPONSE_BYTES:
                    raise TaskError('upstream_error', 'AnyRouter 登录响应格式异常，未更新凭证')
                if response.status in (403, 429) or is_waf_challenge(body):
                    raise TaskError('needs_manual', '网站拒绝登录或需要人工验证，未更新凭证')
                login = parse_response(response.status, body)
                if login.get('success') is not True:
                    message = (str(login.get('message', '')) + ' ' + str(login.get('message_key', ''))).lower()
                    if any(word in message for word in ('验证', '风控', '频繁', '次数', 'captcha', 'turnstile', 'rate limit', 'too many')):
                        raise TaskError('needs_manual', '网站要求验证或限制登录频率，已停止')
                    if any(word in message for word in ('incorrect', 'banned', '不正确', '错误', '封禁')):
                        raise TaskError('invalid_credentials', '网站拒绝了登录，请核对账号密码或账号状态')
                    raise TaskError('login_error', 'AnyRouter 未接受登录，请检查网站的账密登录状态')
                data = login.get('data')
                if isinstance(data, dict) and (data.get('require_verification') or data.get('flow_token') or data.get('require_2fa') or data.get('requires_2fa')):
                    raise TaskError('needs_manual', 'AnyRouter 登录需要二次验证，已停止自动登录')
                if modern:
                    token, sid, user_id = auth_bundle(response.status, body)
                    refresh = (await session.cookies(REFRESH_PATH)).get(REFRESH_COOKIE)
                    if not refresh:
                        raise TaskError('missing_session', 'AnyRouter 登录成功但缺少刷新 Cookie，未更新凭证')
                    session.access_token = token
                    credentials = {'session_kind': NEW_API_SESSION, 'session': refresh, 'session_id': sid, 'api_user': user_id}
                else:
                    profile = profile_result(response.status, body, None)
                    cookies = await session.cookies()
                    if not cookies.get('session'):
                        raise TaskError('missing_session', '用户资料已返回，但缺少 session Cookie，不判定为提取成功')
                    credentials = {'session': cookies['session'], 'api_user': str(profile['id']), 'cookies': cookies}
                status, text = await session.api('/api/user/self', headers=api_headers(credentials), deadline=deadline)
                profile = profile_result(status, text, credentials['api_user'])
                return credentials | {'quota': quota_of(profile), 'user_agent': session.user_agent}
        except TaskError:
            raise
        except BrowserTimeout:
            raise TaskError('login_error', 'AnyRouter 登录表单或响应超时，请检查网站或人工验证要求') from None
        except BrowserError as error:
            raise translate(error, 'extract') from None

    @staticmethod
    def login_step_timeout(deadline):
        return max(1, int((deadline - time.monotonic()) * 1000))
