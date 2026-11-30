// Runs only when the user pastes this into AnyRouter's DevTools console.
// HttpOnly cookies require an explicit copy from Application > Cookies.
export const SESSION_CONSOLE_CODE = String.raw`(() => {
  if (location.origin !== 'https://anyrouter.top') {
    throw new Error('请在已登录的 https://anyrouter.top 页面运行');
  }
  let auth;
  const chunks = window.rspackChunknewapi_web;
  if (chunks) {
    let require;
    chunks.push([['any-assistant-' + Date.now()], {}, r => { require = r; }]);
    const id = Object.keys(require.m).find(id => {
      const source = String(require.m[id]);
      return source.includes('accessExpiresAt:') && source.includes('pendingLoginVerification:');
    });
    if (!id) throw new Error('网站会话结构已变化，请使用账号密码提取，或手动填写新版凭证');
    auth = Object.values(require(id)).find(value => typeof value?.getState === 'function')?.getState().auth;
    if (!auth?.user?.id || !auth?.session?.sid) throw new Error('请先登录 AnyRouter，并等待控制台加载完成');
  }
  let user = auth?.user;
  if (!user) {
    try { user = JSON.parse(localStorage.getItem('user') || 'null'); } catch {}
  }
  if (typeof user?.id === 'number' && !Number.isSafeInteger(user.id)) throw new Error('用户 ID 超出浏览器安全整数范围，请手动填写数字字符串');
  const apiUser = String(user?.id || prompt('请输入当前账号的数字用户 ID（api_user）') || '').trim();
  if (!/^[0-9]+$/.test(apiUser) || BigInt(apiUser) < 1n || BigInt(apiUser) > 9223372036854775807n) {
    throw new Error('没有获取到有效的 api_user');
  }
  const name = auth ? 'new_api_refresh' : 'session';
  const readable = document.cookie.split(';').map(part => part.trim()).find(part => part.startsWith(name + '='));
  let session = readable?.slice(name.length + 1) || prompt('粘贴 Application → Cookies → https://anyrouter.top 中 ' + name + ' 的 Value；不要粘贴访问令牌') || '';
  session = session.trim();
  if (session.startsWith(name + '=')) session = session.slice(name.length + 1).split(';', 1)[0].trim();
  if (!session || !/^[\x21-\x7e]+$/.test(session) || session.includes(';')) throw new Error('未提供有效 Cookie 值，已取消');
  const result = {session, api_user: apiUser, ...(auth ? {session_kind: 'new_api', session_id: auth.session.sid} : {})};
  const text = JSON.stringify(result, null, 2);
  if (typeof copy === 'function') copy(text);
  console.log(text);
  console.info('凭证已生成。粘贴到助手的 session 输入框自动填入；批量导入可直接粘贴 JSON。请勿分享凭证。');
})();`;
