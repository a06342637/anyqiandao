import { useState, type ClipboardEvent, type FormEvent } from 'react';
import { Copy, KeyRound, LockKeyhole, Terminal } from 'lucide-react';
import { api, refreshData } from './api';
import { Button, useToast, useTrack } from './ui';
import type { Account } from './types';

import { parseCredentials, type CredentialRow } from './credentialFormat';
import { SESSION_CONSOLE_CODE } from './credentialHelper';
export { parseCredentials } from './credentialFormat';

interface ImportResult { added: number; skipped: number; queued: number; job_ids: string[]; }

export default function CredentialImport({ account, onDone }: { account?: Account; onDone?: () => void }) {
  const [username, setUsername] = useState('');
  const [note, setNote] = useState('');
  const [session, setSession] = useState('');
  const [apiUser, setApiUser] = useState('');
  const [sessionKind, setSessionKind] = useState<'legacy' | 'new_api'>('legacy');
  const [sessionId, setSessionId] = useState('');
  const [bulk, setBulk] = useState(false);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState('');
  const toast = useToast();
  const track = useTrack();
  const pasteCredential = (event: ClipboardEvent<HTMLInputElement>) => {
    const value = event.clipboardData.getData('text').trim();
    if (!value.startsWith('{') && !value.startsWith('[')) return;
    event.preventDefault();
    try {
      const rows = parseCredentials(value);
      if (rows.length !== 1) throw new Error('单个凭证只能粘贴一个账号；多个账号请使用批量凭证');
      const row = rows[0];
      setSession(row.session); setApiUser(row.api_user); setSessionKind(row.session_kind || 'legacy'); setSessionId(row.session_id || '');
      if (!account && row.username) setUsername(row.username);
      if (!account && row.note !== undefined) setNote(row.note);
      toast('已识别并填入凭证，请核对后导入', 'success');
    } catch (caught) { toast((caught as Error).message, 'error'); }
  };
  const copyConsoleCode = async () => {
    try { await navigator.clipboard.writeText(SESSION_CONSOLE_CODE); toast('F12 代码已复制', 'success'); }
    catch { toast('复制失败，请展开代码并手动复制', 'error'); }
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setProgress('');
    let added = 0, skipped = 0;
    try {
      const rows = parseCredentials(bulk ? text : JSON.stringify([{ username, session, api_user: apiUser, note, ...(sessionKind === 'new_api' ? { session_kind: 'new_api', session_id: sessionId } : {}) }]));
      const jobIds: string[] = [];
      if (account) {
        const { username: _username, note: _note, ...credentials } = rows[0];
        const result = await api<{ job_ids: string[] }>(`/accounts/${account.id}/credentials`, 'PUT', credentials);
        jobIds.push(...result.job_ids); added = 1;
      } else {
        let buffer: CredentialRow[] = [], bytes = 0;
        const send = async () => {
          const result = await api<ImportResult>('/accounts/import-credentials', 'POST', { accounts: buffer });
          added += result.added; skipped += result.skipped; jobIds.push(...result.job_ids); buffer = []; bytes = 0;
          setProgress(`已保存 ${added} 个，跳过 ${skipped} 个重复账号`); refreshData();
        };
        for (const row of rows) {
          const annotated = { ...row, note: row.note ?? note.trim() };
          const size = new TextEncoder().encode(JSON.stringify(annotated)).length;
          if (buffer.length && (buffer.length >= 100 || bytes + size > 400000)) await send();
          buffer.push(annotated); bytes += size;
        }
        if (buffer.length) await send();
      }
      setSession(''); setApiUser(''); setSessionKind('legacy'); setSessionId(''); setText(''); setUsername(''); setNote(''); refreshData();
      if (jobIds.length) track(jobIds, { label: `Session 账号签到 ${jobIds.length} 个` });
      const message = account ? '凭证已更新' : `已导入 ${added} 个 Session 账号${skipped ? `，跳过 ${skipped} 个重复账号（更新请到账号列表）` : ''}`;
      setProgress(message); toast(`${message}；${jobIds.length ? '只提交签到，不执行登录' : '未触发登录，可在账号列表签到'}`, 'success');
      onDone?.();
    } catch (caught) { toast(`${(caught as Error).message}${added ? `；此前已保存 ${added} 个，其余未提交` : ''}`, 'error'); }
    finally { setBusy(false); }
  };
  return <form onSubmit={submit} autoComplete="off" className="credential-import">
    {!account && <div className="segmented inline credential-mode"><button type="button" disabled={busy} className={!bulk ? 'selected' : ''} onClick={() => setBulk(false)}>单个凭证</button><button type="button" disabled={busy} className={bulk ? 'selected' : ''} onClick={() => setBulk(true)}>批量凭证</button></div>}
    <div className="credential-helper">
      <div className="credential-helper-heading"><strong><Terminal size={16} />F12 获取可导入凭证</strong><Button type="button" disabled={busy} onClick={() => void copyConsoleCode()}><Copy size={14} />复制 F12 代码</Button></div>
      <ol><li>点击「复制 F12 代码」，登录 <a href="https://anyrouter.top/dashboard" target="_blank" rel="noreferrer">AnyRouter 控制台</a>，按 F12，在 Console（控制台）粘贴代码，先不要回车。</li><li>切到 Application（应用）→ Cookies → https://anyrouter.top，复制新版 <code>new_api_refresh</code> 的 Value。旧版复制 <code>session</code>。</li><li>回到 Console，按回车运行已粘贴的代码；弹窗里粘贴刚复制的 Cookie 值。代码自动读取用户 ID 与新版会话 ID，生成并复制 JSON。</li><li>{bulk ? '将生成的 JSON 粘贴到下方批量凭证框；多个账号可组合为 JSON 数组。' : '将生成的 JSON 直接粘贴到下方 session 输入框，程序会自动填入全部凭证字段。'} 核对后点击{account ? '「更新凭证」' : '「导入 Session 凭证」'}。</li></ol>
      <p className="form-hint">新版刷新 Cookie 受 HttpOnly 保护，需要从 Cookies 面板复制。复制后尽快导入；网站刷新、重新登录或助手签到可能轮换 Cookie，再次导入请重新获取。凭证仅供自己使用。</p>
      <details><summary>查看 F12 代码</summary><pre><code>{SESSION_CONSOLE_CODE}</code></pre></details>
    </div>
    {bulk ? <><label className="field">粘贴 F12 JSON、凭证或 GitHub 配置<textarea rows={7} required disabled={busy} value={text} onChange={event => setText(event.target.value)} spellCheck={false} maxLength={8388608} placeholder={'粘贴 F12 生成的 JSON 对象或数组\n旧版也支持 session值----api_user'} /></label><p className="form-hint">新版 JSON 保留 session_kind 与 session_id；旧版支持一行一组 session----api_user 或 GitHub 配置。可选 username 作为显示名称，无需密码。</p></> : <>
      <label className="field">{account ? '账号' : '账号名称（可选）'}<input value={account?.username || username} readOnly={!!account} disabled={busy} maxLength={512} onChange={event => setUsername(event.target.value)} placeholder="留空以 api_user 标识，不作为登录用户名" /></label>
      <label className="field">会话类型<select value={sessionKind} disabled={busy} onChange={event => { setSessionKind(event.target.value as 'legacy' | 'new_api'); setSessionId(''); }}><option value="legacy">旧版 session</option><option value="new_api">新版 new_api_refresh</option></select></label>
      <label className="field">session{sessionKind === 'new_api' ? '（new_api_refresh）' : ''}<input type="password" value={session} onChange={event => setSession(event.target.value)} onPaste={pasteCredential} required maxLength={65536} disabled={busy} autoComplete="new-password" placeholder="粘贴 F12 JSON 自动填入，或填写 Cookie 值" /></label>
      <label className="field">api_user<input value={apiUser} onChange={event => setApiUser(event.target.value)} required inputMode="numeric" pattern="[0-9]+" maxLength={19} disabled={busy} placeholder="账号对应的数字用户 ID" /></label>
      {sessionKind === 'new_api' && <label className="field">session_id<input value={sessionId} onChange={event => setSessionId(event.target.value)} required pattern="[A-Za-z0-9_-]+" maxLength={128} disabled={busy} autoComplete="off" placeholder="F12 代码自动读取的新版会话 ID" /></label>}
    </>}
    {!account && <label className="field">{bulk ? '统一备注（可选）' : '备注（可选）'}<input aria-label={bulk ? '统一备注（可选）' : '备注（可选）'} value={note} onChange={event => setNote(event.target.value)} maxLength={500} disabled={busy} placeholder="例如：主账号、测试用、所属人" /><span className="form-hint">{bulk ? 'JSON 可用 note 字段单独填写备注；没有 note 字段的账号使用此备注。' : '备注会保存到账号列表，可随时编辑。'}</span></label>}
    <div className="notice credential-notice"><LockKeyhole size={16} /><span>识别为 <strong>Session 手动导入 · 仅签到</strong>。凭证加密保存；失效后保留账号并暂停后续自动处理，等待你手动更新，不尝试密码登录。{account && ' api_user 必须与原账号一致。'}</span></div>
    <p className="form-hint">开启「提取后自动签到」时，保存后签到一次并加入默认计划；关闭时仅保存。重复账号不会覆盖已有密码或 Cookie。</p>
    <Button variant="primary" type="submit" busy={busy} className="full-width"><KeyRound size={16} />{account ? '更新凭证' : '导入 Session 凭证'}</Button>
    {progress && <p className="import-progress" role="status">{progress}</p>}
  </form>;
}
