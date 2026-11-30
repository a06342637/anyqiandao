export interface CredentialRow { username?: string; session: string; api_user: string; note?: string; session_kind?: 'new_api'; session_id?: string; }
export function parseCredentials(text: string): CredentialRow[] {
  const value = text.trim();
  if (!value) throw new Error('请先粘贴凭证');
  let entries: unknown[];
  if (value.startsWith('[') || value.startsWith('{')) {
    let parsed: unknown;
    try { parsed = JSON.parse(value); } catch { throw new Error('JSON 格式不正确，请使用凭证数组或 session----api_user'); }
    entries = Array.isArray(parsed) ? parsed : [parsed];
  } else {
    entries = value.split(/\r?\n/).filter(line => line.trim()).map((line, index) => {
      const parts = line.split('----');
      if (parts.length !== 2) throw new Error(`第 ${index + 1} 行格式有歧义，请改用 JSON 凭证格式`);
      return { session: parts[0].trim(), api_user: parts[1].trim() };
    });
  }
  if (!entries.length) throw new Error('凭证列表为空');
  return entries.map((entry, index) => {
    if (!entry || typeof entry !== 'object') throw new Error(`第 ${index + 1} 条不是有效凭证对象`);
    const row = entry as { username?: unknown; name?: unknown; session?: unknown; cookies?: { session?: unknown }; api_user?: unknown; note?: unknown; session_kind?: unknown; session_id?: unknown };
    const session = row.session ?? row.cookies?.session;
    if (typeof row.api_user === 'number' && !Number.isSafeInteger(row.api_user)) throw new Error(`第 ${index + 1} 条 api_user 请使用带引号的数字字符串`);
    const apiUser = String(row.api_user ?? '').trim();
    if (typeof session !== 'string' || !session.trim() || session.trim().length > 65536 || !/^\d{1,19}$/.test(apiUser) || BigInt(apiUser) < 1n || BigInt(apiUser) > 9223372036854775807n) throw new Error(`第 ${index + 1} 条缺少有效的 session 或 api_user`);
    const username = row.username ?? row.name;
    if (row.note !== undefined && (typeof row.note !== 'string' || row.note.length > 500)) throw new Error(`第 ${index + 1} 条备注须为最多 500 字的文本`);
    const modern = row.session_kind === 'new_api';
    if (row.session_kind != null && !modern) throw new Error(`第 ${index + 1} 条会话类型不受支持`);
    if (modern ? typeof row.session_id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(row.session_id) : row.session_id != null) throw new Error(`第 ${index + 1} 条新版会话须同时提供 session_kind=new_api 和有效 session_id`);
    if (!modern && session.trim().startsWith('new_api_refresh=')) throw new Error(`第 ${index + 1} 条 new_api_refresh 请使用新版会话格式`);
    return { session: session.trim(), api_user: BigInt(apiUser).toString(), ...(modern ? { session_kind: 'new_api' as const, session_id: row.session_id as string } : {}), ...(typeof username === 'string' && username.trim() ? { username: username.trim() } : {}), ...(typeof row.note === 'string' ? { note: row.note.trim() } : {}) };
  });
}

