export interface CheckinBalance {
  code: string; quota_before: number | null; quota_after: number | null; delta: number | null; earned: number | null;
  used_before: number | null; used_after: number | null;
  created: number; balance_source: 'live' | 'legacy';
}
export interface DailyCheckin {
  checkin_day: string; today_checkin: 'confirmed' | 'uncertain' | 'no_credit' | 'unconfirmed'; last_signed_at: number | null;
  manual_confirmation: boolean;
}
export type Provider = 'anyrouter' | 'agentrouter';
export interface Account extends DailyCheckin {
  provider: Provider;
  checkin_route: NetworkRoute;
  id: string; username: string; validity: string; message: string; has_password: boolean; has_result: boolean; has_legacy_credentials?: boolean;
  credential_source: 'password' | 'session' | 'access_token' | 'missing';
  last_validated: number | null; last_extracted: number | null; last_checkin: number | null;
  checkin_status: string | null; quota: number | null; created: number; updated: number; note: string; position: number; last_balance: CheckinBalance | null;
}
export interface Selection { ids?: string[]; all_matching?: boolean; validity?: string; exclude_ids?: string[]; only_extracted?: boolean; needs_confirmation?: boolean; provider?: Provider; }
export interface PageData<Item> { items: Item[]; total: number; page: number; limit: number; }
export interface Job {
  id: string; account_id: string | null; proxy_id: string | null; kind: string; status: string; source: string;
  message: string; created: number; started: number | null; finished: number | null; username?: string;
}
export interface JobStatus {
  id: string; account_id: string | null; proxy_id: string | null; kind: string; status: string; message: string; finished: number | null;
  username: string | null; validity: string | null; quota: number | null; proxy_name: string | null; balance: CheckinBalance | null;
}
export interface Dashboard {
  resource_wait: string; global_concurrency: number;
  accounts: { total: number; valid: number; invalid: number; extracted: number };
  jobs: { pending: number; running: number }; next_run: number | null; paused: boolean; pause_reason: string; timezone: string;
  proxy_mode: 'pool' | 'direct'; enabled_proxies: number; storage_error: boolean; max_concurrency: number; checkin_concurrency: number;
}
export interface QueueSettings { max_concurrency: number; checkin_concurrency: number; }
export interface QueueData extends PageData<Job>, QueueSettings {
  resource_wait: string; global_concurrency: number;
  paused: boolean; pause_reason: string;
  counts: { queue_pending: number; queue_running: number; checkin_pending: number; checkin_running: number };
}
export interface Schedule {
  mode: 'interval' | 'random_window'; window_start: string; window_end: string;
  network_route: NetworkRoute;
  id: string; name: string; interval_minutes: number; enabled: boolean; next_run: number;
  last_run: number | null; created: number; account_count: number; account_ids?: string[];
}
export interface ProxyNode {
  id: string; name: string; enabled: boolean; scheme: 'auto' | 'http' | 'socks5' | 'ssh'; host: string; port: number;
  username: string; has_password: boolean; status: string; message: string; latency: number | null;
  tested_at: number | null; candidate_fingerprint: string | null; trusted: boolean;
}
export type ProxyOption = Pick<ProxyNode, 'id' | 'name' | 'enabled' | 'scheme'>;
export interface SiteBranding { site_name: string; site_icon_text: string; }
export interface RuntimeSettings extends SiteBranding {
  operation_routes: OperationRoutes;
  checkin_fallback_proxy_ids: string[];
  proxy_mode: 'pool' | 'direct'; connect_timeout: number; login_timeout: number; account_gap: number;
  log_retention_days: number; queue_retention_days: number; log_cleanup_hours: number; log_cleanup_enabled: boolean; timezone: string;
  auto_checkin: boolean; auto_checkin_interval_minutes: number; auto_reextract: boolean;
  max_concurrency: number; checkin_concurrency: number; stats_retention_days: number;
}
export interface NetworkRoute { mode: 'inherit' | 'direct' | 'proxy'; proxy_id?: string | null; }
export type OperationRoutes = Record<'extract' | 'refresh' | 'validate' | 'balance' | 'checkin' | 'tokens' | 'dashboard', NetworkRoute>;
export interface SettingsData { settings: RuntimeSettings; version: string; script_revision: string; last_log_cleanup: number | null; next_log_cleanup: number | null; auto_schedule_id: string | null; }
export interface CleanupResult { removed: number; logs: number; jobs: number; checkins: number; }
export interface HistoryResult { removed: number; protected: number; }
export interface CheckinEntry extends CheckinBalance { id: string; account_id: string; job_id: string | null; username: string | null; }
export interface LogEntry {
  id: number; job_id: string | null; account_id: string | null; kind: string; level: string; message: string; created: number; username: string | null; category: string;
}
export interface ActionResult { queued: number; skipped?: number; filtered_count?: number; needs_password?: string[]; needs_password_count?: number; job_ids?: string[]; }
export interface StatsAccount extends DailyCheckin {
  provider: Provider;
  account_id: string; username: string; note: string; quota: number | null; validity: string; signed: number; already: number; failed: number; uncertain: number; no_credit: number;
  earned: number; last: number | null; last_code: string | null; last_balance: CheckinBalance | null;
  manual: number;
}
export interface Stats {
  provider: Provider | null;
  manual: number;
  range: 'day' | 'week' | 'month'; since: number; until: number; timezone: string; attempts: number; signed: number; already: number; failed: number; uncertain: number; no_credit: number; earned: number;
  balance_total: number; balance_accounts: number; accounts_total: number; legacy_records: number; unmeasured: number;
  series: { day: string; signed: number; already: number; failed: number; uncertain: number; no_credit: number; earned: number }[]; accounts: StatsAccount[]; stats_retention_days: number;
}
declare global { const __APP_VERSION__: string; }
