import { useState } from 'react';
import { Cpu, Layers, Monitor, HardDrive, Leaf, Boxes, Sparkles, ChevronDown, Info, Square, Search } from 'lucide-react';
import type { ComputeSpec, GpuSettings, GpuUsage } from '../lib/gpu-api';
import { ComputeSpecs } from '../components/ComputeSpecs';
import type { SharedResources } from '../components/SharedInstanceModal';
import { InstanceCenter } from '../components/InstanceCenter';
import type { GpuInstance } from '../components/AccountDirectory';
import { BudgetSummary } from '../components/CuBudget';
import { Meter, Quota } from '../components/Meter';
import { jobStateLabel } from '../lib/job-stage-rows';
import { Card } from '../components/ui';
import { STRATEGIES } from '../lib/labels';
import styles from '../gpu.module.css';
import { cuNumber, formatBytes, shown } from '../lib/ui-helpers';

const STRATEGY_ICON = { save: Leaf, batch: Boxes, smart: Sparkles } as const;
const STORAGE_LABEL = {
  drive_hot_cache: '热缓存 + Google 云盘',
  drive_keep_local: 'Google 云盘（本地全量）',
  local: '本站服务器',
};

export interface ComputeResourcesProps extends SharedResources {
  settings: GpuSettings | null;
  usage: GpuUsage | null;
  instances?: GpuInstance[];
  onStop?: () => void;
  onManageFiles?: () => void;
  onCheck?: () => void;
  onContinue?: (instance: GpuInstance) => void;
  onOpenWorkbench?: (instance: GpuInstance) => void;
  onRefreshInstances?: () => void | Promise<void>;
  loadingStop?: boolean;
  loadingCheck?: boolean;
  specs?: ComputeSpec[];
  specsNote?: string;
  error?: string;
}

export function ComputeUsageSection({ settings, usage, isAdmin = false, onReload }: Pick<ComputeResourcesProps, 'settings' | 'usage' | 'isAdmin'> & { onReload?: () => Promise<void> }) {
  const [open, setOpen] = useState<string>('');
  const realEnabled = Boolean(settings?.real_enabled) && settings?.offline_mode !== true;
  const activeCount = Number(usage?.active_runtimes ?? 0);
  const limit = usage?.daily_limit;
  const recon = usage?.reconciliation;
  const unresolved = (usage?.ccu?.anomalies || []).filter((item) => !item.resolved_at);

  return (
    <div className={styles.stack}>
      <Card icon={<HardDrive size={17} strokeWidth={1.6} aria-hidden />} title={isAdmin ? 'CU 用量' : '我的日/月配额'}
        aside={<span className="pill">在线机器 {activeCount}</span>}>
        <div className={styles.quotaGrid}>
          <Quota label="个人近 24 小时预估" used={usage?.daily_estimated_units} limit={limit} />
          <Quota label="个人近 31 天预估" used={usage?.monthly_estimated_units} limit={usage?.monthly_limit} />
        </div>
        <small className="muted">个人有效配额受全局上限约束。单任务上限 {usage?.max_job_units ?? '—'} CU。</small>
        {isAdmin && <BudgetSummary usage={usage} onReload={onReload} edit />}
      </Card>

      {isAdmin && <Card icon={<HardDrive size={17} strokeWidth={1.6} aria-hidden />} title="我的任务对账（Google 余额差）">
        {recon?.measured_jobs ? <div className={styles.grid2}>
          <div className={styles.statBox}><small className="muted">独占实测</small><strong>{cuNumber(recon?.measured_actual_units)}<em> CU</em></strong><small className="muted">任务前后余额差</small></div>
          <div className={styles.statBox}><small className="muted">同期估算</small><strong>{cuNumber(recon?.measured_estimated_units)}<em> CU</em></strong><small className="muted">按费率估算</small></div>
          <div className={styles.statBox}><small className="muted">差额</small><strong>{cuNumber(recon?.variance_units)}<em> CU</em></strong><small className="muted">实测 − 估算</small></div>
          <div className={styles.statBox}><small className="muted">可对账任务</small><strong>{shown(recon?.measured_jobs)}<em> / {shown((recon?.measured_jobs || 0) + (recon?.unmeasured_jobs || 0))}</em></strong></div>
        </div> : <p className="muted small">暂无可对账任务，采集到任务前后的余额后会显示独占实测。</p>}
        {unresolved.length > 0 && (
          <p className="small" style={{ color: 'var(--danger)' }}>
            检测到空转机器：{unresolved.map((item) => `${item.alias || item.account_id}（${shown(item.assignments)} 台 / 无在跑任务）`).join('；')}
          </p>
        )}
        {(recon?.recent || []).slice(0, 4).map((row) => (
          <div key={String(row.job_id)} className="muted small">
            {String(row.job_id || '').slice(0, 8)} · {jobStateLabel(row.state)}
            {row.ccu_attribution !== 'contended' && row.actual_units != null && ` · 实测 ${cuNumber(row.actual_units)} CU`}
            {row.estimated_units != null && ` · 估算 ${cuNumber(row.estimated_units)} CU`}
            {row.ccu_attribution === 'contended' ? ' · 存在重叠，不计入实测' : ''}
            {row.actual_units == null && row.ccu_attribution !== 'contended' && (row.pending ? ' · 等待任务结束'
              : row.ccu_source === 'baseline_missing' ? ' · 缺少起始样本'
              : row.ccu_source === 'after_missing' ? ' · 结束采样失败'
              : row.ccu_source === 'balance_increased' ? ' · 余额增加，无法归因' : ' · 无可用实测样本')}
          </div>
        ))}
      </Card>}

      <details className="foldable">
        <summary><span className={styles.advTitle}><Layers size={16} strokeWidth={1.6} aria-hidden />运行策略说明</span></summary>
        <div className="foldContent">
          <div className={styles.strategyList}>
            {STRATEGIES.map((s) => {
              const Icon = STRATEGY_ICON[s.value];
              const isOpen = open === s.value;
              return (
                <div key={s.value} className={styles.strategy} data-open={isOpen}>
                  <button type="button" aria-expanded={isOpen} onClick={() => setOpen(isOpen ? '' : s.value)}>
                    <Icon size={18} strokeWidth={1.5} aria-hidden />
                    <span><strong>{s.name}</strong><small className="muted">{s.short}</small></span>
                    <ChevronDown size={16} strokeWidth={1.6} aria-hidden className={styles.chev} />
                  </button>
                  {isOpen && <p className="muted small">{s.long}<br />在顶栏「Colab 运行时」或「创作 › 机器分配与运行设置」里选择。</p>}
                </div>
              );
            })}
          </div>
        </div>
      </details>

      <div className={styles.note}><Info size={16} strokeWidth={1.6} aria-hidden /><span>日、月用量分别统计最近 24 小时和 31 天。{realEnabled ? '用量按运行时间和费率估算，实际扣费以 Google 账单为准。' : '模拟模式的数据仅供演示，不代表真实账单。'}
        {isAdmin && realEnabled && '实测取任务前后余额差，同一账号并行运行时仅供参考。'}</span></div>
    </div>
  );
}

export function ComputeResourcesSection({
  settings,
  usage,
  instances = [], isAdmin = false, users, accounts, workflows, models,
  onStop,
  onManageFiles,
  onCheck,
  onContinue,
  onOpenWorkbench,
  onRefreshInstances,
  loadingStop,
  loadingCheck,
  specs = [],
  specsNote = '',
  error = '',
}: ComputeResourcesProps) {
  const realEnabled = Boolean(settings?.real_enabled) && settings?.offline_mode !== true;
  const activeCount = Number(usage?.active_runtimes ?? 0);
  const storage = settings?.storage_status;
  const storageLabel = storage ? STORAGE_LABEL[storage.mode] : settings?.storage === 'drive' ? 'Google 云盘' : '本站服务器';

  return (
    <div className={styles.stack}>
      <InstanceCenter instances={instances} isAdmin={isAdmin} users={users} models={models} workflows={workflows} accounts={accounts}
        provider={realEnabled ? 'colab' : 'mock'} snapshots={usage?.ccu?.snapshots}
        onContinue={onContinue} onOpenWorkbench={onOpenWorkbench} onRefresh={onRefreshInstances} />
      <Card
        icon={<Monitor size={17} strokeWidth={1.6} aria-hidden />}
        title="当前设备与运行环境"
        aside={<span className={`pill ${realEnabled ? 'solid' : ''}`}>{realEnabled ? '真实 GPU' : '模拟模式'}</span>}
      >
        <p className="muted small">{realEnabled ? '任务会在 Google Colab 的 GPU 上真实运行。' : '现在是本地模拟，不会连接 Colab，也不会扣 CU。'}</p>
        <div className={styles.triple}>
          <div><small className="muted">真实 GPU</small><strong>{realEnabled ? '已启用' : '未启用'}</strong></div>
          <div><small className="muted">在线机器</small><strong>{activeCount}</strong></div>
          <div><small className="muted">文件存放</small><strong>{storageLabel}</strong></div>
        </div>
        {(storage?.disk_total_bytes != null || storage?.cache_max_bytes != null) && (
          <div className={styles.grid2}>
            <div className={styles.statBox}>
              <small className="muted">本地热缓存</small>
              <b>{storage.eviction_enabled && (storage.cache_max_bytes ?? 0) > 0
                ? `${formatBytes(storage.cache_used_bytes)} / ${formatBytes(storage.cache_max_bytes)}`
                : '未启用自动淘汰'}</b>
              {storage.eviction_enabled && <Meter label="本地热缓存占用" used={storage.cache_used_bytes} limit={storage.cache_max_bytes} />}
              <small className="muted">本地 {storage.cached_artifact_count} 项 · 云盘归档 {storage.evicted_artifact_count} 项</small>
            </div>
            {storage.disk_free_bytes != null && storage.disk_total_bytes != null && (
              <div className={styles.statBox}>
                <small className="muted">服务器磁盘剩余</small>
                <b>{formatBytes(storage.disk_free_bytes)} / {formatBytes(storage.disk_total_bytes)}</b>
                <Meter label="服务器磁盘占用" used={storage.disk_total_bytes - storage.disk_free_bytes}
                  limit={storage.disk_total_bytes} alert={storage.disk_low_warning === true} />
                {storage.disk_low_warning === true && <div className="status error" role="alert">服务器磁盘空间不足，请及时清理。
                  {onManageFiles && <button type="button" className={styles.linkButton} onClick={onManageFiles}>去作品库整理大文件 →</button>}
                </div>}
              </div>
            )}
          </div>
        )}
        <div className={styles.twoButtons}>
          <button className="button" disabled={loadingCheck} type="button" onClick={onCheck}>
            <Search size={16} strokeWidth={1.8} aria-hidden />{loadingCheck ? '检查中…' : '检查可用 GPU'}
          </button>
          {(isAdmin || !instances.some(i => i.is_shared && i.state !== 'deleted')) && <button className="button danger" disabled={loadingStop} type="button" onClick={onStop}>
            <Square size={14} strokeWidth={1.8} aria-hidden />{loadingStop ? '停止中…' : '停止全部任务'}
          </button>}
        </div>
        {specsNote && <p className="muted small" role="status">{specsNote}</p>}
        {specs.length > 0 && <ComputeSpecs specs={specs} />}
      </Card>
      {error && <p className="status error" role="alert">{error}</p>}
    </div>
  );
}

export function ComputePage(props: ComputeResourcesProps) {
  return (
    <div className={styles.stack}>
      <div className={styles.pageHead}>
        <h2><Cpu size={20} strokeWidth={1.6} aria-hidden />算力</h2>
      </div>

      <div className={styles.managementLayout}>
        <ComputeResourcesSection {...props} />
        <ComputeUsageSection settings={props.settings} usage={props.usage} isAdmin={props.isAdmin} />
      </div>
    </div>
  );
}

export function ThemePicker() {
  const [theme, setTheme] = useState(() => typeof document === 'undefined' ? 'dark' : document.documentElement.dataset.theme || 'dark');
  function change(value: string) {
    setTheme(value);
    try { localStorage.setItem('studio-theme', value); } catch { /* theme still applies to this session */ }
    if (typeof document !== 'undefined') document.documentElement.dataset.theme = value;
  }
  return (
    <div className={styles.themeChoices} role="group" aria-label="界面颜色">
      {[
        { value: 'dark', label: '深色' },
        { value: 'light', label: '浅色' },
        { value: 'system', label: '跟随系统' },
      ].map(({ value, label }) => (
        <button
          key={value}
          type="button"
          aria-pressed={theme === value}
          onClick={() => change(value)}
        >
          <span className={styles.themePreview} data-theme={value} aria-hidden />
          {label}
        </button>
      ))}
    </div>
  );
}
