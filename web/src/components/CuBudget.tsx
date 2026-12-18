import { useState } from 'react';
import { apiMessage, refreshBalance, saveGlobalBudget, type Budget, type BudgetUsage, type CcuSnapshot, type GpuUsage, type Period } from '../lib/gpu-api';
import { cuNumber } from '../lib/ui-helpers';
import styles from './v020.module.css';

const periods = ['daily', 'monthly'] as const;
const titles = { daily: '日预算 · 近 24 小时', monthly: '月预算 · 近 31 天' };
export const cap = (n?: number | null) => n === null ? '不限额' : n === undefined ? '未知' : `${n} CU`;

export function BudgetEditor({ saved, global = false, busy, onSave }: {
  saved: Budget; global?: boolean; busy?: boolean; onSave: (budget: Budget) => void;
}) {
  const [draft, setDraft] = useState<Partial<Record<Period, string>>>({});
  const values: Budget = {};
  let valid = true;
  let changed = false;
  const fields = periods.map(period => {
    const initial = String(saved[period] ?? (global ? 'env' : 'unset'));
    const raw = draft[period] ?? initial;
    const mode = ['env', 'unlimited', 'unset'].includes(raw) ? raw : 'custom';
    const value = raw === 'env' ? null : raw === 'unlimited' ? raw : Number(raw);
    if (mode === 'custom' && (!raw.trim() || !Number.isFinite(value) || Number(raw) < 0)) valid = false;
    if (mode === 'unset' && period === 'daily') valid = false;
    if (mode !== 'unset' && raw !== initial) changed = true;
    if (mode !== 'unset' && (global || raw !== initial)) values[period] = value;
    const set = (v: string) => setDraft(prev => ({ ...prev, [period]: v }));
    const title = titles[period];
    return <div key={period} className={styles.budgetField}>
      <span>{title}</span>
      <select aria-label={title} value={mode} disabled={busy} onChange={event =>
        set(event.target.value === 'custom' ? (typeof saved[period] === 'number' ? initial : '') : event.target.value)}>
        {global && <option value="env">沿用环境配置</option>}
        {initial === 'unset' && <option value="unset">{period === 'daily' ? '未配置 · 禁止分配' : '未设置 · 无月限制'}</option>}
        <option value="custom">自定义 CU</option>
        <option value="unlimited">不限额</option>
      </select>
      {mode === 'custom' && <input aria-label={title + ' CU'} type="number" min="0" step="any" required
        disabled={busy} value={raw} onChange={event => set(event.target.value)} />}
    </div>;
  });
  return <form className={styles.budgetForm} onSubmit={event => {
    event.preventDefault();
    if (valid && changed && !busy) onSave(values);
  }}>
    {fields}
    {changed && <button type="submit" className="button small" disabled={busy || !valid}>保存</button>}
  </form>;
}

export function Balance({ sample, accountId, onReload }: {
  sample?: CcuSnapshot; accountId?: string; onReload?: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const expired = sample?.status === 'fresh' && sample.sampled_at != null && Date.now() / 1000 - sample.sampled_at > 180;
  const status = { fresh: '已采集', never: '未采集', stale: '已过期', failed: '采集失败' }[expired ? 'stale' : sample?.status ?? 'never'];
  async function refresh() {
    if (!accountId || busy) return;
    setBusy(true); setError('');
    try {
      await refreshBalance(accountId);
      await onReload?.();
    } catch (err) { setError(apiMessage(err)); }
    finally { setBusy(false); }
  }
  return <div className={styles.balance}>
    <strong>Google 剩余 {sample?.balance == null ? '未知' : cuNumber(sample.balance) + ' CU'}</strong>
    <span className="muted small">{status}{(expired || sample?.stale) && sample?.balance != null && ' · 旧值'}
      {sample?.sampled_at != null && ' · 最近成功 ' + new Date(sample.sampled_at * 1000).toLocaleString()}</span>
    {accountId && onReload && <button type="button" className="button secondary small" disabled={busy} onClick={refresh}>
      {busy ? '采集中…' : '刷新余额'}
    </button>}
    {error && <span role="alert" className="status error">{error}</span>}
  </div>;
}

export function Occupancy({ title, value }: { title: string; value: BudgetUsage }) {
  return <div className="small">{title}（估算含预留） · {periods.map(period => {
    const used = value[`${period}_committed`];
    const limit = value[period];
    return <span key={period}> {period === 'daily' ? '近 24 小时' : '近 31 天'} {cuNumber(used)} / {cap(limit)}
      {limit != null && used != null && used >= limit && <b className="status error"> {title}已达上限</b>} </span>;
  })}</div>;
}

export function BudgetSummary({ usage, edit, onReload }: {
  usage?: GpuUsage | null; edit?: boolean; onReload?: () => Promise<void>;
}) {
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const global = usage?.global_budget;
  if (!global) return null;
  async function save(values: Budget) {
    setBusy(true); setNotice('');
    try {
      await saveGlobalBudget(values);
      await onReload?.();
      setNotice('全局预算已保存。');
    } catch (err) { setNotice(apiMessage(err)); }
    finally { setBusy(false); }
  }
  return <div className={styles.stack}>
    {usage?.personal_committed && <Occupancy title="个人任务" value={{
      daily: usage.daily_limit, monthly: usage.monthly_limit,
      daily_committed: usage.personal_committed.daily, monthly_committed: usage.personal_committed.monthly,
    }} />}
    <Occupancy title="全局实例" value={global} />
    <Occupancy title="全局任务" value={{ ...global, daily_committed: global.daily_jobs, monthly_committed: global.monthly_jobs }} />
    <small className="muted">任务与实例分别校验，不相加。个人配额、单任务上限和共享保护仍生效。0 CU 禁止新增消耗。</small>
    {edit && <><strong>全局预算</strong>
      <BudgetEditor key={JSON.stringify(global.overrides)} saved={global.overrides} busy={busy} global onSave={save} />
      {notice && <small role="status">{notice}</small>}</>}
    {Object.entries(usage?.ccu?.snapshots ?? {}).map(([id, sample]) => <div key={id}>
      <b>{sample.alias || 'Google 账号'}</b>
      <Balance sample={sample} accountId={edit ? id : undefined} onReload={onReload} />
      {sample.configured && periods.map(period => {
        const account = sample[period];
        const personal = period === 'daily' ? usage.daily_limit : usage.monthly_limit;
        const ceiling = global[period];
        const tighter = personal != null && (ceiling == null || personal < ceiling) ? '个人' : '全局';
        if (personal == null || (account != null && account <= personal)) return null;
        return <small key={period} className="muted">{period === 'daily' ? '日' : '月'}预算受{tighter}上限 {personal} CU 约束。 </small>;
      })}
      {sample.configured ? <Occupancy title="账号实例" value={sample} /> : <small>账号日预算未配置或无效，无法分配。</small>}
    </div>)}
  </div>;
}
