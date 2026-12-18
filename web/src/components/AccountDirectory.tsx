import type { SharedInstanceFields } from '../lib/v020-types';
import { useDialogDismiss } from './ui';
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Check, LoaderCircle, Pencil, RefreshCw, X } from 'lucide-react';
import { type AccountDisconnectResult, apiMessage, createGoogleAccount, disconnectGoogleAccount, getGoogleAccounts, getGoogleClientConfig, startGoogleAccountAuth, updateGoogleAccount } from '../lib/gpu-api';
import styles from './v020.module.css';

export type AccountStatus = 'connected' | 'needs_reauth' | 'disabled' | 'error' | string;
export type AuthorizationStatus = 'connected' | 'needs_reauth' | 'disabled' | 'error' | 'not_connected' | string;

export interface GpuAccount {
  account_id: string;
  alias: string;
  status: AccountStatus;
  colab?: { status?: AuthorizationStatus; scopes?: string[]; checked_at?: string; expires_at?: string };
  drive?: { status?: AuthorizationStatus; scopes?: string[]; checked_at?: string; expires_at?: string };
  colab_status?: AuthorizationStatus;
  drive_status?: AuthorizationStatus;
  drive_account_id?: string | null;
  drive_account_alias?: string | null;
  authorization?: { colab?: { connected?: boolean; configured?: boolean; expires_at?: string | null; message?: string }; drive?: { connected?: boolean; configured?: boolean; expires_at?: string | null; message?: string; delegated_to?: string; delegated_alias?: string } };
  allow_allocation?: boolean;
  enabled?: boolean;
  budget?: number | Record<string, unknown> | null;
  budget_limit?: number | null;
  strategy?: string;
  instance_count?: number;
  active_instance_count?: number;
  active_instances?: number;
  active_tasks?: number;
  last_checked_at?: string;
  last_error?: string;
  email_masked?: string;
  [key: string]: unknown;
}

export interface GpuInstance extends SharedInstanceFields {
  version?: number;
  runtime_spec_requested?: Record<string, unknown>;
  /** Backend presents the durable resource id as `id`; instance_id is legacy input compatibility. */
  id?: string;
  instance_id?: string;
  instance_label?: string;
  label?: string;
  account_id?: string | null;
  account_alias_snapshot?: string | null;
  provider?: 'mock' | 'colab' | string;
  state?: string;
  lifecycle?: string;
  retention_mode?: string | null;
  gpu_reported?: string;
  runtime_spec_reported?: string | Record<string, unknown>;
  current_job_id?: string | null;
  current_job_title?: string;
  created_at?: string;
  last_seen_at?: string;
  retained_until?: string | number | null;
  idle_deadline_at?: string | number | null;
  hard_deadline_at?: string | number | null;
  estimated_units?: number | null;
  actual_units?: number | null;
  unit_rate?: number | null;
  verified?: boolean;
  runtime_verified?: boolean;
  last_error_code?: string;
  last_error?: string;
  [key: string]: unknown;
}

export interface GpuInstanceJob {
  id: string;
  title?: string;
  state?: string;
  progress?: number;
  created_at?: string;
  updated_at?: string;
  account_alias_snapshot?: string;
  [key: string]: unknown;
}

export interface GpuInstanceEvent {
  id?: string;
  event_type?: string;
  state?: string;
  message?: string;
  created_at?: string;
  [key: string]: unknown;
}

export interface AccountDirectoryApi {
  getGpuAccounts: () => Promise<GpuAccount[]>;
  getGpuAccountConfig: (accountId?: string) => Promise<{ configured?: boolean }>;
  createGpuAccount: (body: { alias: string }, idempotencyKey: string) => Promise<GpuAccount>;
  updateGpuAccount: (accountId: string, patch: Record<string, unknown>, idempotencyKey: string) => Promise<GpuAccount>;
  disconnectGpuAccount: (accountId: string, idempotencyKey: string, confirmActiveStop: boolean) => Promise<AccountDisconnectResult>;
  startGpuAccountAuth: (accountId: string, purpose: 'colab' | 'drive', idempotencyKey: string) => Promise<{ authorization_url?: string } | string>;
}

export interface AccountDirectoryProps {
  /** Optional externally loaded list. When supplied it is kept in sync with the view. */
  accounts?: GpuAccount[];
  api?: Partial<AccountDirectoryApi>;
  onAccountsChange?: (accounts: GpuAccount[]) => void;
  onSaved?: (message: string) => void;
  showGuide?: boolean;
  onSetupRequested?: () => void;
}

let idSequence = 0;
function newIdempotencyKey(): string {
  idSequence += 1;
  return `account-${Date.now().toString(36)}-${idSequence.toString(36)}`;
}

function listPayload(value: unknown): GpuAccount[] {
  if (Array.isArray(value)) return value as GpuAccount[];
  if (value && typeof value === 'object') {
    const record = value as Record<string, unknown>;
    for (const key of ['accounts', 'items', 'data']) if (Array.isArray(record[key])) return record[key] as GpuAccount[];
  }
  return [];
}

function accountPayload(value: unknown): GpuAccount {
  if (value && typeof value === 'object' && 'account_id' in value) return value as GpuAccount;
  if (value && typeof value === 'object' && 'data' in value) return accountPayload((value as Record<string, unknown>).data);
  return value as GpuAccount;
}

const defaultAccountApi: AccountDirectoryApi = {
  getGpuAccounts: async () => listPayload(await getGoogleAccounts()),
  getGpuAccountConfig: getGoogleClientConfig,
  createGpuAccount: async (body, key) => accountPayload(await createGoogleAccount(body, key)),
  updateGpuAccount: async (accountId, patch, key) => accountPayload(await updateGoogleAccount(accountId, patch as Parameters<typeof updateGoogleAccount>[1], key)),
  disconnectGpuAccount: (accountId, key, _confirmActiveStop) => disconnectGoogleAccount(accountId, key),
  startGpuAccountAuth: (accountId, purpose, key) => startGoogleAccountAuth(accountId, purpose, key),
};

function disconnectMessage(result: AccountDisconnectResult): string {
  if (result.remote_confirmed && result.disconnected) return '本地已解绑，Google 已确认撤销授权。';
  const local = result.disconnected ? '本地已解绑' : '本地解绑未确认';
  const reason = result.status === 'local_only_shared_client'
    ? '因共享 OAuth 客户端，已跳过远端撤销'
    : result.status === 'no_credential' ? '未找到本地凭据，无法确认远端 Google 授权已撤销'
      : '远端 Google 授权未确认撤销';
  return `${local}，${reason}。必要时请到 Google 账号安全页手动撤销。`;
}

function authStatus(account: GpuAccount, purpose: 'colab' | 'drive'): AuthorizationStatus {
  const authorization = account.authorization?.[purpose];
  if (authorization) return authorization.connected ? 'connected' : authorization.message ? 'needs_reauth' : 'not_connected';
  return account[purpose]?.status || account[`${purpose}_status`] || 'not_connected';
}

function statusLabel(status: string): string {
  return ({ connected: '已连接', needs_reauth: '需重新授权', disabled: '已停用', error: '错误', not_connected: '未连接' } as Record<string, string>)[status] || status;
}

function nextAuthorization(account: GpuAccount): 'colab' | 'drive' | null {
  if (authStatus(account, 'colab') !== 'connected') return 'colab';
  if (authStatus(account, 'drive') !== 'connected') return 'drive';
  return null;
}

function connectionHint(account: GpuAccount): string {
  if (account.enabled === false) return '启用此账号后可继续连接。';
  if (authStatus(account, 'colab') !== 'connected') return '连接 Colab，授权工作台使用这个 Google 账号的算力。';
  if (authStatus(account, 'drive') !== 'connected') return 'Colab 已连接，接下来连接 Drive 保存文件。独立连接 Drive 时请选择同一个 Google 账号，也可在下方复用其他账号的 Drive。';
  if (!account.allow_allocation) return '授权已保存，加入自动调度池后可用于新任务。';
  return 'Colab 与 Drive 已连接，可以使用此账号运行任务。';
}

function activeCount(account: GpuAccount): number {
  return Number(account.active_instance_count ?? account.active_instances ?? 0);
}

function checkedAt(account: GpuAccount): string {
  const value = account.last_checked_at || account.colab?.checked_at || account.drive?.checked_at;
  if (!value) return '尚未检查';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString();
}

function safeAuthRedirect(value: { authorization_url?: string } | string): string | null {
  const candidate = typeof value === 'string' ? value : value.authorization_url;
  if (!candidate || typeof window === 'undefined') return null;
  try {
    const url = new URL(candidate, window.location.origin);
    if (url.protocol !== 'https:' && url.origin !== window.location.origin) return null;
    return url.href;
  } catch {
    return null;
  }
}

export function AccountDirectory({ accounts: suppliedAccounts, api, onAccountsChange, onSetupRequested, showGuide, onSaved }: AccountDirectoryProps) {
  const accountApi = useMemo(() => ({ ...defaultAccountApi, ...api }), [api]);
  const [accounts, setAccounts] = useState<GpuAccount[]>(suppliedAccounts || []);
  const accountsRef = useRef(accounts);
  const [alias, setAlias] = useState('');
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editAlias, setEditAlias] = useState('');
  const [budgetDraft, setBudgetDraft] = useState<Record<string, string>>({});
  const [disconnecting, setDisconnecting] = useState<GpuAccount | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [status, setStatus] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [loaded, setLoaded] = useState(false);
  const directoryRef = useRef<HTMLElement>(null);
  const dismissBackdrop = useDialogDismiss(Boolean(disconnecting), Boolean(busy), () => { setDisconnecting(null); setError(''); });
  const keyRef = useRef<Record<string, string>>({});
  const loadRef = useRef(false);
  const updatePending = useRef(false);

  const replaceAccounts = useCallback((next: GpuAccount[]) => {
    accountsRef.current = next;
    setAccounts(next);
    onAccountsChange?.(next);
  }, [onAccountsChange]);

  const refresh = useCallback(async () => {
    if (loadRef.current) return;
    loadRef.current = true;
    setLoading(true);
    setError('');
    try {
      replaceAccounts(await accountApi.getGpuAccounts());
      setLoaded(true);
    } catch (cause) {
      setLoaded(false);
      setError(apiMessage(cause));
    } finally {
      loadRef.current = false;
      setLoading(false);
    }
  }, [accountApi, replaceAccounts]);

  useEffect(() => {
    if (suppliedAccounts) {
      accountsRef.current = suppliedAccounts;
      setAccounts(suppliedAccounts);
    }
  }, [suppliedAccounts]);
  useEffect(() => { void refresh(); }, [refresh]);
  useEffect(() => {
    if (loaded && window.location.hash === '#google-accounts') {
      directoryRef.current?.scrollIntoView({ block: 'start' });
    }
  }, [loaded]);

  function keyFor(operation: string): string {
    return keyRef.current[operation] ||= newIdempotencyKey();
  }
  function finishKey(operation: string) { delete keyRef.current[operation]; }

  async function createAccount(event: FormEvent) {
    event.preventDefault();
    if (busy || loading || !loaded) return;
    setBusy('account-connect'); setError(''); setStatus('正在查找已有连接…');
    let redirecting = false;
    try {
      // Read the durable directory again so a lost creation response or a page
      // reload can resume an existing record before creating another one.
      const current = await accountApi.getGpuAccounts();
      replaceAccounts(current);
      let nextAlias = alias.trim();
      let account = nextAlias ? current.find((item) => item.alias.toLocaleLowerCase() === nextAlias.toLocaleLowerCase()) : undefined;
      if (!account || (account.enabled !== false && nextAuthorization(account))) {
        const config = await accountApi.getGpuAccountConfig(account?.account_id);
        if (!config.configured) {
          setStatus('首次连接请先完成 Google 应用配置，然后回到这里连接账号。');
          onSetupRequested?.();
          return;
        }
      }
      if (!account) {
        if (!nextAlias) {
          nextAlias = '主账号';
          let suffix = 2;
          while (current.some((item) => item.alias === nextAlias)) nextAlias = `Google 账号 ${suffix++}`;
        }
        const operation = `account-create-${nextAlias}`;
        setAlias(nextAlias);
        account = await accountApi.createGpuAccount({ alias: nextAlias }, keyFor(operation));
        replaceAccounts([...accountsRef.current, account]);
        finishKey(operation);
      }
      setAlias(account.alias);
      setStatus(`「${account.alias}」${connectionHint(account)}`);
      if (account.enabled === false) return;
      const purpose = nextAuthorization(account);
      if (purpose) {
        await redirectToAuthorization(account, purpose);
        redirecting = true;
      }
    } catch (cause) {
      setError(apiMessage(cause)); setStatus('连接尚未完成。请在已有账号卡片中继续连接，也可刷新列表后重试。');
    } finally { if (!redirecting) setBusy(null); }
  }

  async function updateAccount(account: GpuAccount, patch: Record<string, unknown>, operation: string, success: string) {
    if (busy || updatePending.current) return;
    updatePending.current = true;
    setBusy(operation); setError(''); setStatus('正在保存账号设置…');
    try {
      const updated = await accountApi.updateGpuAccount(account.account_id, patch, keyFor(operation));
      replaceAccounts(accountsRef.current.map(item => item.account_id === account.account_id ? updated : item));
      finishKey(operation); setStatus(success);
      if (patch.alias) setEditingId(null);
      if (patch.budget) {
        setBudgetDraft(previous => {
          const next = { ...previous };
          delete next[account.account_id];
          return next;
        });
        onSaved?.(success);
      }
    } catch (cause) {
      setError(apiMessage(cause)); setStatus('保存尚未确认，可以直接重试，不会重复提交。');
    } finally { updatePending.current = false; setBusy(null); }
  }

  function renameAccount(account: GpuAccount) {
    if (busy || updatePending.current) return;
    const alias = editAlias.trim();
    if (!alias) return;
    if (alias === (account.alias || '').trim()) {
      setEditingId(null);
      return;
    }
    void updateAccount(account, { alias }, `account-rename-${account.account_id}-${alias}`, '账号别名已更新。');
  }

  async function redirectToAuthorization(account: GpuAccount, purpose: 'colab' | 'drive') {
    const operation = `account-auth-${account.account_id}-${purpose}`;
    const response = await accountApi.startGpuAccountAuth(account.account_id, purpose, keyFor(operation));
    const target = safeAuthRedirect(response);
    if (!target) throw new Error('授权地址无效，请稍后重试。');
    finishKey(operation);
    window.location.assign(target);
  }

  async function authorize(account: GpuAccount, purpose: 'colab' | 'drive') {
    if (busy) return;
    setBusy(`account-auth-${account.account_id}-${purpose}`); setError(''); setStatus(`正在准备 ${purpose === 'colab' ? 'Colab' : 'Drive'} 授权…`);
    try {
      await redirectToAuthorization(account, purpose);
    } catch (cause) {
      setError(apiMessage(cause)); setStatus('连接尚未完成，请在此账号下重试。首次使用请先完成下方 Google 应用配置。'); setBusy(null);
    }
  }

  async function disconnect() {
    const account = disconnecting;
    if (!account || busy) return;
    const operation = `account-disconnect-${account.account_id}`;
    setBusy(operation); setError(''); setStatus('正在请求解除连接…');
    try {
      const result = await accountApi.disconnectGpuAccount(account.account_id, keyFor(operation), activeCount(account) > 0);
      if (result.disconnected) replaceAccounts(accountsRef.current.filter(item => item.account_id !== account.account_id));
      else await refresh();
      finishKey(operation); setDisconnecting(null); setStatus(disconnectMessage(result));
    } catch (cause) {
      setError(apiMessage(cause)); setStatus('解除连接尚未确认，可以直接重试。');
    } finally { setBusy(null); }
  }

  return (
    <section ref={directoryRef} id="google-accounts" className={styles.directory} aria-label="Google 账号目录" aria-busy={loading}>
      {(showGuide ?? !accounts.length) && <div className={styles.guide} aria-label="连接算力的三个步骤">
        {onSetupRequested ? <button type="button" onClick={onSetupRequested}>① 配置 Google 应用</button>
          : <span>① 配置 Google 应用</span>}
        <span aria-hidden>→</span><span>② 授权 Colab 与 Drive</span>
        <span aria-hidden>→</span><span>③ 开启算力分配</span>
      </div>}
      <header className={styles.sectionHeader}>
        <p className={styles.muted}>Colab 提供算力，Drive 保存文件。首次连接需分别授权。</p>
        <button type="button" className={styles.iconButton} onClick={() => void refresh()} disabled={Boolean(busy) || loading} aria-label="刷新账号"><RefreshCw size={16} aria-hidden /></button>
      </header>
      {status && <p className={styles.status} role="status">{status}</p>}
      {error && <p className={styles.error} role="alert">{error}</p>}

      <form onSubmit={createAccount}>
        <label className={styles.fieldLabel} htmlFor="new-gpu-account-alias">{accounts.length ? '其他账号的显示名称（可选）' : '显示名称（可选）'}</label>
        <div className={styles.createRow}>
          <input id="new-gpu-account-alias" value={alias} onChange={(event) => setAlias(event.target.value)} placeholder="例如 主力账号-Ultra，留空自动命名" maxLength={80} disabled={Boolean(busy) || loading || !loaded} />
          <button type="submit" className={styles.button} disabled={Boolean(busy) || loading || !loaded}>
            {busy === 'account-connect' ? '连接中…' : accounts.length ? '连接其他账号' : '连接 Google 账号'}
          </button>
        </div>
      </form>
      {!accounts.length ? (
        <div className={styles.empty} role="status">
          {loading ? <strong>正在读取已保存的账号与授权…</strong> : !loaded ? (
            <><strong>账号列表读取失败</strong><span>请点击右上角刷新，重新读取已保存的连接。</span></>
          ) : (
            <><strong>还没有保存的 Google 账号</strong><span>点击“连接 Google 账号”开始，先连接 Colab，再连接 Drive。</span></>
          )}
        </div>
      ) : <div className={styles.stack}>
        {accounts.map((account) => {
          const active = activeCount(account);
          const budget = typeof account.budget === 'object' && account.budget ? account.budget : {};
          const saved = String(budget.daily_units ?? budget.daily ?? (typeof account.budget === 'number' ? account.budget : account.budget_limit) ?? '');
          const amount = budgetDraft[account.account_id] ?? saved;
          const changed = amount !== '' && (saved === '' || Number(amount) !== Number(saved));
          const colab = authStatus(account, 'colab');
          const drive = authStatus(account, 'drive');
          const savingAlias = busy?.startsWith(`account-rename-${account.account_id}-`);
          return (
            <article className={styles.accountCard} key={account.account_id}>
              <div className={styles.cardTop}>
                <div className={styles.minWidth}>
                  {editingId === account.account_id ? (
                    <div className={styles.inlineEdit}>
                      <input autoFocus aria-label="账号别名" maxLength={80} value={editAlias} disabled={Boolean(busy)}
                        onFocus={event => event.currentTarget.select()} onChange={event => setEditAlias(event.target.value)}
                        onKeyDown={event => {
                          if (event.nativeEvent.isComposing || busy || updatePending.current) return;
                          if (event.key === 'Enter') { event.preventDefault(); renameAccount(account); }
                          if (event.key === 'Escape') { event.stopPropagation(); setEditingId(null); }
                        }} />
                      <button type="button" className={styles.iconButton} disabled={!editAlias.trim() || Boolean(busy)}
                        aria-label={savingAlias ? '保存中…' : '保存名称'} title="保存名称" onClick={() => renameAccount(account)}>
                        {savingAlias ? <LoaderCircle size={16} className="runtimeSpin" aria-hidden /> : <Check size={16} aria-hidden />}
                      </button>
                      <button type="button" className={styles.iconButton} disabled={Boolean(busy)} aria-label="取消改名"
                        title="取消改名" onClick={() => {
                          if (busy || updatePending.current) return;
                          setEditingId(null);
                        }}><X size={16} aria-hidden /></button>
                    </div>
                  ) : <div className={styles.accountName}>
                    <h3 title={account.alias}>{account.alias || '未命名账号'}</h3>
                    <button type="button" className={styles.iconButton} aria-label="改名" title="改名" disabled={Boolean(busy)}
                      onClick={() => {
                        if (busy || updatePending.current) return;
                        setEditingId(account.account_id);
                        setEditAlias(account.alias || '');
                      }}>
                      <Pencil size={15} aria-hidden />
                    </button>
                  </div>}
                  <p className={styles.muted}>{account.email_masked || '身份邮箱已隐藏'} · 最近检查：{checkedAt(account)}</p>
                </div>
                <span className={`${styles.badge} ${account.status === 'connected' ? styles.good : account.status === 'error' ? styles.bad : ''}`}>{statusLabel(account.status)}</span>
              </div>
              {account.last_error && <p className={styles.warning}>{account.last_error}</p>}
              <p className={styles.muted} role="status">{connectionHint(account)}</p>
              <div className={styles.authGrid}>
                {(['colab', 'drive'] as const).map((purpose) => {
                  const auth = purpose === 'colab' ? colab : drive;
                  const delegatedAlias = purpose === 'drive' ? (account.drive_account_alias || account.authorization?.drive?.delegated_alias) : null;
                  const label = purpose === 'colab' ? 'Colab' : 'Drive';
                  return (
                    <div className={styles.authCell} key={purpose}>
                      <span>{label}</span>
                      <b>{delegatedAlias ? `复用「${delegatedAlias}」(${statusLabel(auth)})` : statusLabel(auth)}</b>
                    </div>
                  );
                })}
              </div>
              <div className={styles.accountControls}>
                <label className={styles.toggleRow}><input type="checkbox" role="switch" checked={account.enabled !== false} disabled={Boolean(busy)} onChange={(event) => void updateAccount(account, { enabled: event.target.checked }, `account-enabled-${account.account_id}`, event.target.checked ? '账号已启用。' : '账号已停用，不会分配新任务。')} /><span>启用此账号<small>关闭后停止使用此账号分配新任务。</small></span></label>
                <label className={styles.toggleRow}><input type="checkbox" role="switch" checked={account.allow_allocation === true} disabled={Boolean(busy) || account.enabled === false} onChange={(event) => void updateAccount(account, { allow_allocation: event.target.checked }, `account-allocation-${account.account_id}`, event.target.checked ? '已允许新任务分配。' : '已禁止新任务分配。')} /><span>加入自动调度池<small>自动选机时可使用此账号的算力。</small></span></label>
                {accounts.length > 1 && (
                  <label className={styles.budgetField}>
                    <span>Drive 存储来源</span>
                    <select
                      aria-label="Drive 存储来源"
                      value={account.drive_account_id || ''}
                      disabled={Boolean(busy)}
                      onChange={(event) => {
                        const target = event.target.value || null;
                        void updateAccount(
                          account,
                          { drive_account_id: target },
                          `account-drive-source-${account.account_id}`,
                          target ? '已切换为复用指定账号的 Drive 存储。' : '已切换为使用本账号独立 Drive。',
                        );
                      }}
                    >
                      <option value="">本账号独立 Drive</option>
                      {accounts
                        .filter((item) => item.account_id !== account.account_id && !item.drive_account_id && authStatus(item, 'drive') === 'connected')
                        .map((item) => (
                          <option key={item.account_id} value={item.account_id}>
                            复用：{item.alias || item.account_id.slice(0, 8)}
                          </option>
                        ))}
                    </select>
                  </label>
                )}
                <form className={styles.budgetForm} onSubmit={event => {
                  event.preventDefault();
                  if (!changed || !Number.isFinite(Number(amount)) || Number(amount) < 0) return;
                  void updateAccount(account, { budget: { ...budget, daily: Number(amount), daily_units: Number(amount) } },
                    `account-budget-${account.account_id}-${Number(amount)}`, '账号预算已更新。');
                }}>
                  <label className={styles.budgetField}>
                    <span>每日估算 CU 上限</span>
                    <input type="number" min="0" step="any" required value={amount} disabled={Boolean(busy)}
                      onChange={event => setBudgetDraft({ ...budgetDraft, [account.account_id]: event.target.value })} />
                  </label>
                  {changed && <button type="submit" className="button small" disabled={Boolean(busy)}>保存</button>}
                </form>
              </div>
              {active > 0 && <span className={styles.warningInline}>活动资源 {active} 个，不能直接解除</span>}
              <div className={styles.cardActions}>
                {(['colab', 'drive'] as const).map(purpose => {
                  if (purpose === 'drive' && account.drive_account_id) return null;
                  const auth = purpose === 'colab' ? colab : drive;
                  const action = auth === 'connected' ? '重新授权' : auth === 'needs_reauth' ? '重新连接' : '连接';
                  return <button key={purpose} type="button"
                    className={nextAuthorization(account) === purpose ? styles.button : styles.buttonSecondary}
                    disabled={Boolean(busy) || account.enabled === false} onClick={() => void authorize(account, purpose)}>
                    {`${action} ${purpose === 'colab' ? 'Colab' : 'Drive'}`}
                  </button>;
                })}
                <button type="button" className={styles.buttonDanger} disabled={Boolean(busy)} onClick={() => { setError(''); setDisconnecting(account); }}>解除连接</button>
              </div>
            </article>
          );
        })}
      </div>}

      <details className={styles.muted}>
        <summary>刷新或更新后找不到授权？</summary>
        <p className={styles.muted}>先刷新列表，查看原账号的 Colab 与 Drive 状态。服务器需要沿用原有数据和加密配置，才能恢复已保存的授权。</p>
      </details>

      {disconnecting && <div className={styles.sheetBackdrop} role="presentation" onClick={dismissBackdrop}><section className={styles.sheet} role="dialog" aria-modal="true" aria-labelledby="disconnect-title"><h3 id="disconnect-title">确认解除「{disconnecting.alias}」？</h3>{activeCount(disconnecting) > 0 ? <p className={styles.warning}>检测到 {activeCount(disconnecting)} 个活动实例/任务。解除前必须由服务端执行安全停机检查；若仍无法安全停机，操作会失败，历史记录不会丢失。</p> : <p className={styles.muted}>将解除本站连接，并在可行时尝试撤销 Google 授权。历史任务和作品会保留。服务端会再次检查活动资源。</p>}{error && <p className={styles.error} role="alert">{error}</p>}<div className={styles.sheetActions}><button type="button" className={styles.buttonSecondary} onClick={() => { setDisconnecting(null); setError(''); }} disabled={Boolean(busy)}>取消</button><button type="button" className={styles.buttonDanger} onClick={() => void disconnect()} disabled={Boolean(busy)}>{activeCount(disconnecting) ? '确认安全检查后解除' : '确认解除连接'}</button></div></section></div>}
    </section>
  );
}

export { defaultAccountApi };
