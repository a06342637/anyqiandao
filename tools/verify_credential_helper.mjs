import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import { createRequire } from 'node:module';

const require = createRequire(new URL('../frontend/package.json', import.meta.url));
const ts = require('typescript');
function load(name) {
  const source = fs.readFileSync(new URL(`../frontend/src/${name}.ts`, import.meta.url), 'utf8');
  const compiled = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } }).outputText;
  const exports = {};
  vm.runInNewContext(compiled, { exports, TextEncoder });
  return exports;
}
const { parseCredentials } = load('credentialFormat');
const { SESSION_CONSOLE_CODE } = load('credentialHelper');
const modern = { session: 'synthetic-refresh', api_user: '42', session_kind: 'new_api', session_id: 'synthetic-sid' };
assert.equal(JSON.stringify(parseCredentials(JSON.stringify(modern))[0]), JSON.stringify(modern));
assert.equal(parseCredentials('synthetic----00042')[0].api_user, '42');
assert.equal(parseCredentials('{"cookies":{"session":"synthetic"},"api_user":42}')[0].session, 'synthetic');
for (const value of [{ ...modern, session_id: null }, { ...modern, session_kind: null }, { ...modern, session_id: 'bad/sid' }, { ...modern, api_user: 9007199254740992 }]) {
  assert.throws(() => parseCredentials(JSON.stringify(value)));
}

function run({ origin = 'https://anyrouter.top', modern = false, cookie = '', prompts = ['synthetic-refresh'], signedIn = true } = {}) {
  let copied;
  const auth = signedIn ? { user: { id: 42 }, session: { sid: 'synthetic-sid' } } : {};
  const loader = () => ({ n: { getState: () => ({ auth }) } });
  // Same shape as the observed site's Rspack store factory, without actual credentials.
  loader.m = { auth: function () { return { accessExpiresAt: null, pendingLoginVerification: null }; } };
  const window = modern ? { rspackChunknewapi_web: { push: args => args[2](loader) } } : {};
  vm.runInNewContext(SESSION_CONSOLE_CODE, {
    location: { origin }, window, document: { cookie },
    localStorage: { getItem: () => '{"id":42}' },
    prompt: () => prompts.shift(), copy: text => { copied = text; },
    console: { log() {}, info() {} },
    fetch: () => { throw new Error('Helper must not send any network request'); },
  });
  return JSON.parse(copied);
}
assert.deepEqual(run({ modern: true }), modern);
assert.deepEqual(run({ cookie: 'session=synthetic-old', prompts: [] }), { session: 'synthetic-old', api_user: '42' });
assert.throws(() => run({ origin: 'https://example.com' }), /已登录/);
assert.throws(() => run({ modern: true, signedIn: false }), /先登录/);
assert.throws(() => run({ prompts: [null] }), /取消/);
assert.throws(() => run({ prompts: ['bad;cookie'] }), /取消/);
console.log('Credential JSON parsing and F12 helper checks passed; no network requests.');
