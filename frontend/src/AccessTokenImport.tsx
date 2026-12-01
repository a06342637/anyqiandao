import { useState, type FormEvent } from 'react';
import { KeyRound } from 'lucide-react';
import { api, refreshData } from './api';
import { Button, useToast, useTrack } from './ui';

export default function AccessTokenImport({ accountId, onDone }: { accountId?: string; onDone?: () => void }) {
  const [token, setToken] = useState('');
  const [busy, setBusy] = useState(false);
  const [queued, setQueued] = useState(false);
  const toast = useToast();
  const track = useTrack();

  async function submit(event: FormEvent) {
    event.preventDefault();
    const accessToken = token.trim();
    if (!/^nap_[A-Za-z0-9_-]+$/.test(accessToken)) {
      toast('请输入以 nap_ 开头的 AnyRouter 访问令牌', 'error');
      return;
    }
    setBusy(true);
    try {
      const { job_id } = await api<{ job_id: string }>('/accounts/access-token', 'POST', {
        access_token: accessToken, account_id: accountId,
      });
      setToken('');
      setQueued(true);
      track([job_id], { label: accountId ? '更新访问令牌' : '验证访问令牌' });
      refreshData();
      onDone?.();
    } catch (error) {
      toast((error as Error).message, 'error');
    } finally {
      setBusy(false);
    }
  }

  return <form onSubmit={submit} autoComplete="off" className="credential-import">
    <div className="credential-helper">
      <p>在 AnyRouter 的「安全 → 访问令牌 → 创建访问令牌」勾选以下三项：</p>
      <ul>
        <li><strong>个人资料 → 查看</strong>（<code>profile:read</code>），识别账号并核对余额。</li>
        <li><strong>钱包 → 查看</strong>（<code>wallet:read</code>），查询今天是否已签到。</li>
        <li><strong>钱包 → 编辑</strong>（<code>wallet:write</code>），提交签到。此权限也包含钱包的其他编辑操作。</li>
      </ul>
      <p className="form-hint">其他权限可以留空。复制创建后显示的 <code>nap_</code> 访问令牌。</p>
    </div>
    <label className="field">访问令牌<input type="password" value={token} onChange={event => { setToken(event.target.value); setQueued(false); }} required maxLength={256} disabled={busy} autoComplete="new-password" placeholder="nap_…" /></label>
    <p className="form-hint">{accountId ? '验证同一账号后加密更新令牌。' : '自动识别账号并加密保存令牌，验证后加入签到队列。'}</p>
    <Button variant="primary" type="submit" busy={busy} className="full-width"><KeyRound size={16} />{accountId ? '更新令牌' : '添加并签到'}</Button>
    {queued && <p className="import-progress" role="status">令牌验证已入队，可在执行队列查看进度。</p>}
  </form>;
}
