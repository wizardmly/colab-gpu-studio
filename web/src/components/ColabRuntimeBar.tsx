import { useEffect, useRef, useState } from 'react';
import { ChevronDown, Cpu, HardDrive, Loader, Play, Power, Search, Square, Timer, Wrench } from 'lucide-react';
import {
  apiMessage,
  updateGoogleAccount,
  type ComputeSpec,
  type GpuSettings,
  type GpuUsage,
  type Provider,
} from '../lib/gpu-api';
import {
  describeColabRuntime,
  isAccountBudgetMissing,
  shortGpuName,
} from '../lib/colab-studio';
import { RuntimePolicyFields } from './RuntimePolicyFields';
import { formatInstanceTime } from '../lib/instance-time';
import { bootFailed, keepaliveLabel, sharedGpu, sharedHistory, sharedReason, sharedState } from '../lib/shared-instance';
import { canManageInstance, instanceIdentity, instanceQueueable, instanceReusable } from '../lib/instance-submission';
import { cuNumber, keyId, readableState } from '../lib/ui-helpers';
import type { RuntimeChoice } from '../pages/CreatePage';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { ComputeSpecs } from './ComputeSpecs';
import type { RuntimeLifecycle } from './RuntimeSelection';
import { Balance, cap } from './CuBudget';
import { Meter } from './Meter';

export const lifecycleLabels: Record<RuntimeLifecycle, string> = {
  smart: '智能：短暂空闲保留（默认）',
  save: '节省：任务结束后释放',
  batch: '批次：兼容任务复用',
  retain: '保留：继续使用此机器',
};

export const lifecycleSummary: Record<RuntimeLifecycle, string> = { smart: '智能保留', save: '跑完释放', retain: '保留热机', batch: '批次复用' };

export interface ColabRuntimeBarProps {
  runtime: Provider;
  onRuntimeChange: (next: Provider) => void;
  settings: GpuSettings | null;
  usage: GpuUsage | null;
  accounts: GpuAccount[];
  onAccountsChange: (next: GpuAccount[]) => void;
  instances: GpuInstance[];
  runtimeChoice: RuntimeChoice;
  onRuntimeChoiceChange: (next: RuntimeChoice) => void;
  maxRuntime: number;
  onMaxRuntimeChange: (next: number) => void;
  runtimeCap: number;
  runtimeError: string;
  activeJobsCount: number;
  specs: ComputeSpec[];
  specsNote: string;
  loadingCheck: boolean;
  onCheckGpu: () => void;
  onRetainInstance: (instance: GpuInstance) => void;
  onCancelRetainInstance?: (instance: GpuInstance) => void;
  onContinueInstance?: (instance: GpuInstance) => void;
  onStopInstance: (instance: GpuInstance) => void;
  onEmergencyStop: () => void;
  onOpenCompute: () => void;
  onOpenSettings: () => void;
  onManageShared?: () => void;
  isAdmin?: boolean;
}

export function ColabRuntimeBar({
  runtime,
  onRuntimeChange,
  settings,
  usage,
  accounts,
  onAccountsChange,
  instances,
  runtimeChoice,
  onRuntimeChoiceChange,
  maxRuntime,
  onMaxRuntimeChange,
  runtimeCap,
  runtimeError,
  activeJobsCount,
  specs,
  specsNote,
  loadingCheck,
  onCheckGpu,
  onRetainInstance,
  onCancelRetainInstance,
  onStopInstance, onContinueInstance,
  onEmergencyStop,
  onOpenCompute,
  onOpenSettings, onManageShared,
  isAdmin = false,
}: ColabRuntimeBarProps) {
  const [open, setOpen] = useState(false);
  const [enabling, setEnabling] = useState(false);
  const [localError, setLocalError] = useState('');
  const wrapRef = useRef<HTMLDivElement>(null);
  const enableKeys = useRef<Record<string, string>>({});

  const summary = describeColabRuntime({ runtime, settings, accounts, instances, runtimeChoice });
  const last = isAdmin && runtime === 'colab' && !summary.primaryInstance
    ? sharedHistory(instances).find(i => i.provider === 'colab' && !i.shared_history_hidden) : undefined;
  const failed = last && bootFailed(last) && !last.boot?.retried_by;
  if (failed) {
    summary.tone = 'attention';
    summary.pillLabel = `上次共享 ${sharedGpu(last)} 开机失败`;
    summary.pillSub = sharedReason(last);
  }
  const hasShared = instances.some(item => item.is_shared && item.state !== 'deleted');
  const sharedPrimary = summary.primaryInstance?.is_shared ? summary.primaryInstance : null;
  const realAvailable = Boolean(settings?.real_enabled) && settings?.offline_mode !== true;
  const dailyCap = usage?.daily_limit;
  const activeSample = isAdmin && summary.activeAccount ? usage?.ccu?.snapshots?.[summary.activeAccount.account_id] : undefined;
  const used = usage?.daily_estimated_units;

  useEffect(() => {
    if (!open) return;
    const closeOutside = (event: PointerEvent) => {
      if (wrapRef.current && !wrapRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        setOpen(false);
      }
    };
    document.addEventListener('pointerdown', closeOutside, true);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', closeOutside, true);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  async function quickEnable(account: GpuAccount) {
    if (enabling) return;
    if (isAccountBudgetMissing(account)) { setOpen(false); onOpenSettings(); return; }
    setEnabling(true);
    setLocalError('');
    const key = enableKeys.current[account.account_id] ||= `enable-${account.account_id}-${keyId()}`;
    const patch: Record<string, unknown> = { allow_allocation: true };
    try {
      const updated = await updateGoogleAccount(account.account_id, patch, key) as unknown as GpuAccount;
      delete enableKeys.current[account.account_id];
      onAccountsChange(accounts.map((item) => (item.account_id === account.account_id ? { ...item, ...updated } : item)));
      onRuntimeChange('colab');
    } catch (cause) {
      setLocalError(apiMessage(cause));
    } finally {
      setEnabling(false);
    }
  }

  function updateChoice(patch: Partial<RuntimeChoice>) {
    onRuntimeChoiceChange({ ...runtimeChoice, ...patch });
  }

  return (
    <div className="runtimeBar" ref={wrapRef}>
      <button
        type="button"
        className="runtimePill"
        data-shared={summary.primaryInstance?.is_shared}
        data-tone={summary.tone}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label={`Colab 运行时状态：${summary.pillLabel} ${summary.pillSub}`}
        onClick={() => setOpen((current) => !current)}
      >
        <span className="runtimeDot" data-tone={summary.tone} aria-hidden />
        <span className="runtimePillTitle">{summary.pillLabel}</span>
        {sharedPrimary && <span className="runtimePillCompact" aria-hidden>
          <span>共享 {sharedGpu(sharedPrimary)}</span><small>{sharedState(sharedPrimary)}</small>
        </span>}
        {summary.pillSub && <small className="runtimePillSub">{summary.pillSub}</small>}
        <ChevronDown size={14} strokeWidth={1.8} aria-hidden className={open ? 'runtimeChevOpen' : undefined} />
      </button>

      {open && (
        <section className="runtimePopover" role="dialog" aria-label="Colab 运行时控制">
          <div className="runtimePopHead">
            <div>
              <strong>{summary.pillLabel}</strong>
              <p className="muted small">
                个人近 24 小时预估 {cuNumber(used)} / {cap(dailyCap)}
                {activeJobsCount > 0 ? ` · ${activeJobsCount} 个进行中` : ''}
              </p>
            </div>
          </div>
          <Meter label="个人近 24 小时预估 CU" used={used} limit={dailyCap} />
          {activeSample && <div className="small">
            {summary.activeAccount?.alias} · 账号日预算 {activeSample.configured ? cap(activeSample.daily) : '未配置'} · 全局日预算 {cap(usage?.global_budget?.daily)}
            <Balance sample={activeSample} />
          </div>}
          {failed && onManageShared && <button type="button" className="button small secondary"
            onClick={() => { setOpen(false); onManageShared(); }}>查看共享机器历史</button>}

          <div className="runtimeSwitch" role="group" aria-label="执行模式">
            <button
              type="button"
              disabled={!realAvailable}
              data-active={runtime === 'colab'}
              onClick={() => onRuntimeChange('colab')}
            >
              <Cpu size={14} strokeWidth={1.8} aria-hidden />
              <span>Colab GPU（真实算力）</span>
            </button>
            <button
              type="button"
              data-active={runtime === 'mock'}
              onClick={() => onRuntimeChange('mock')}
            >
              <Play size={14} strokeWidth={1.8} aria-hidden />
              <span>离线模拟（不扣 CU）</span>
            </button>
          </div>

          {realAvailable && !hasShared && !summary.activeAccount && (
            <div className="runtimeNotice">
              <p className="small">
                {isAdmin
                  ? '还没有已连接的 Google Colab 账号。先完成 Google 授权才能申请免费或付费 GPU。'
                  : '超级管理员暂未向当前用户分配已授权的 Google Colab 账号，请联系管理员分配算力。'}
              </p>
              {isAdmin && (
                <button
                  type="button"
                  className="button small"
                  onClick={() => { setOpen(false); onOpenSettings(); }}
                >
                  连接 Google 账号
                </button>
              )}
            </div>
          )}

          {realAvailable && !hasShared && summary.needsDriveAccount && (
            <div className="runtimeNotice">
              <p className="small">
                {isAdmin
                  ? `账号「${summary.needsDriveAccount.alias}」尚缺 Google Drive 授权，无法缓存模型和回传作品。`
                  : `已分配账号「${summary.needsDriveAccount.alias}」尚缺 Google Drive 授权，请联系超级管理员完成授权。`}
              </p>
              {isAdmin && (
                <button
                  type="button"
                  className="button small"
                  onClick={() => { setOpen(false); onOpenSettings(); }}
                >
                  <HardDrive size={14} strokeWidth={1.8} aria-hidden />
                  继续去连接 Google Drive
                </button>
              )}
            </div>
          )}

          {realAvailable && !hasShared && !summary.usableAccounts.length && summary.needsAllocationAccount && (
            <div className="runtimeNotice">
              <p className="small">
                {isAdmin
                  ? `账号「${summary.needsAllocationAccount.alias}」已连接，但尚未开启「加入自动调度池」或安全预算。`
                  : `账号「${summary.needsAllocationAccount.alias}」尚未开启算力分配，请联系超级管理员启用。`}
              </p>
              {isAdmin && (
                <button
                  type="button"
                  className="button small"
                  disabled={enabling}
                  onClick={() => void quickEnable(summary.needsAllocationAccount!)}
                >
                  <Power size={14} strokeWidth={1.8} aria-hidden />
                  {enabling ? '开启中…' : isAccountBudgetMissing(summary.needsAllocationAccount) ? '去设置账号预算' : `一键启用「${summary.needsAllocationAccount.alias}」算力分配`}
                </button>
              )}
            </div>
          )}

          {localError && <p className="status error small" role="alert">{localError}</p>}

          {summary.liveInstances.length > 0 && (
            <div className="runtimeMachines">
              <div className="runtimeSubhead">
                <span>在线 Colab 机器</span>
                <small className="muted">{summary.liveInstances.length} 台</small>
              </div>
              {summary.liveInstances.map((inst) => {
                const id = instanceIdentity(inst);
                const state = String(inst.state || '').toLowerCase();
                const reusable = instanceReusable(inst);
                const queueable = instanceQueueable(inst);
                const pinned = runtimeChoice.instanceId === id && runtimeChoice.queueMode !== 'new_instance';
                if (inst.is_shared) return (
                  <div className="runtimeMachineRow" key={id} data-pinned={pinned}>
                    <div className="runtimeMachineMeta">
                      <strong>{sharedGpu(inst)} · {inst.instance_label || '共享热机'} · {sharedState(inst)}</strong>
                      <small>{keepaliveLabel(inst)} · 排队 {inst.queue_depth || 0}</small>
                      <small className="muted">已预热 {inst.warmup?.warmed_workflows?.join('、') || '0 项'}</small>
                    </div>
                    <div className="runtimeMachineBtns">
                      <button type="button" className="button small secondary" disabled={!queueable} onClick={() => {
                        setOpen(false);
                        if (onContinueInstance) onContinueInstance(inst);
                        else updateChoice({ accountId: inst.account_id || null, instanceId: id, queueMode: 'queue' });
                      }}>在创作页锁定此热机</button>
                      {onManageShared && canManageInstance(inst, isAdmin) && <button type="button" className="button small secondary"
                        onClick={() => { setOpen(false); onManageShared(); }}>管理共享机器</button>}
                    </div>
                  </div>
                );
                const cutoff = inst.retained_until || inst.idle_deadline_at || inst.hard_deadline_at;
                const alias = (inst.account_id && accounts.find((a) => a.account_id === inst.account_id)?.alias)
                  || inst.account_alias_snapshot
                  || 'Colab';
                return (
                  <div className="runtimeMachineRow" key={id} data-pinned={pinned}>
                    <div className="runtimeMachineMeta">
                      <strong>
                        {shortGpuName(inst)} · {inst.instance_label || inst.label || id.slice(0, 8)}
                      </strong>
                      <small className="muted">
                        {alias} · {readableState(state)}
                        {cutoff ? ` · 截止 ${formatInstanceTime(cutoff)}` : ''}
                      </small>
                    </div>
                    <div className="runtimeMachineBtns">
                      {queueable && (
                        <button
                          type="button"
                          className={`button small ${pinned ? 'retained' : 'secondary'}`}
                          onClick={() => updateChoice({
                            accountId: inst.account_id || runtimeChoice.accountId,
                            instanceId: pinned ? null : id,
                            queueMode: 'queue',
                          })}
                        >
                          {pinned ? (reusable ? '已锁定复用' : '已锁定接力') : (reusable ? '复用此热机' : '排队接力此机')}
                        </button>
                      )}
                      {canManageInstance(inst, isAdmin) && state !== 'releasing' && (() => {
                        const instRetained = state === 'retained_idle'
                          || inst.retention_mode === 'retain'
                          || inst.retention_mode === 'smart'
                          || Boolean(inst.retained_until);
                        return (
                          <>
                            {instRetained && onCancelRetainInstance ? (
                              <button
                                type="button"
                                className="button retained small"
                                title="取消空闲保留（任务完成后自动释放，空闲时立即释放）"
                                onClick={() => onCancelRetainInstance(inst)}
                              >
                                <Timer size={13} aria-hidden />已保留 · 取消
                              </button>
                            ) : (
                              <button
                                type="button"
                                className="button secondary small"
                                title="延长空闲保留"
                                onClick={() => onRetainInstance(inst)}
                              >
                                <Timer size={13} aria-hidden />保留
                              </button>
                            )}
                            <button
                              type="button"
                              className="button danger small"
                              onClick={() => { setOpen(false); onStopInstance(inst); }}
                            >
                              <Square size={12} aria-hidden />释放
                            </button>
                          </>
                        );
                      })()}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {runtime === 'colab' && (
            <details className="foldable" open={runtimeError ? true : undefined}>
              <summary>高级调度设置（{sharedPrimary ? '共享热机由管理员保活' : lifecycleSummary[runtimeChoice.lifecycle]} · 限时 {maxRuntime || '—'}m）</summary>
              <div className="foldContent runtimeControls">
                <label className="field">
                  <span>调度账号</span>
                  <select
                    id="topbar-runtime-account"
                    value={runtimeChoice.accountId || ''}
                    disabled={!summary.usableAccounts.length}
                    onChange={(event) => updateChoice({ accountId: event.target.value || null, instanceId: null })}
                  >
                    <option value="">自动选择已启用账号</option>
                    {accounts.map((account) => (
                      <option
                        key={account.account_id}
                        value={account.account_id}
                        disabled={!summary.usableAccounts.some((item) => item.account_id === account.account_id)}
                      >
                        {account.alias || account.account_id} · {account.status === 'connected' ? '可用' : readableState(account.status)}
                      </option>
                    ))}
                  </select>
                </label>

                {!sharedPrimary && <>
                <label className="field">
                  <span>任务结束后策略</span>
                  <select
                    id="topbar-runtime-lifecycle"
                    value={runtimeChoice.lifecycle}
                    onChange={(event) => updateChoice({ lifecycle: event.target.value as RuntimeLifecycle })}
                  >
                    {(Object.keys(lifecycleLabels) as RuntimeLifecycle[]).map(value => (
                      <option key={value} value={value}>{lifecycleLabels[value]}</option>
                    ))}
                  </select>
                </label>

                {(runtimeChoice.lifecycle === 'retain' || runtimeChoice.lifecycle === 'smart') && (
                  <label className="field">
                    <span>空闲保留分钟数（1–30）</span>
                    <input
                      id="topbar-retain-minutes"
                      type="number"
                      min={1}
                      max={30}
                      step={1}
                      value={runtimeChoice.retainIdleMinutes}
                      onChange={(event) => updateChoice({
                        retainIdleMinutes: Math.max(1, Math.min(30, Number(event.target.value) || 1)),
                      })}
                    />
                  </label>
                )}

                </>}
                <label className="field">
                  <span>并发与排队策略</span>
                  <select
                    id="topbar-runtime-queue-mode"
                    value={runtimeChoice.queueMode === 'new_instance' ? 'new_instance' : 'queue'}
                    onChange={(event) => {
                      const next = event.target.value === 'new_instance' ? 'new_instance' : 'queue';
                      updateChoice({ queueMode: next, ...(next === 'new_instance' ? { instanceId: null } : {}) });
                    }}
                  >
                    <option value="queue">按机型排队接力热机（默认）</option>
                    <option value="new_instance">新开机器并行跑</option>
                  </select>
                </label>

                <RuntimePolicyFields compact idPrefix="topbar-runtime" specs={specs}
                  value={runtimeChoice} onChange={onRuntimeChoiceChange} />

                <label className="field">
                  <span>单任务最长运行（分钟，上限 {runtimeCap}）</span>
                  <input
                    id="topbar-max-runtime"
                    type="number"
                    min={1}
                    max={runtimeCap}
                    value={maxRuntime || ''}
                    onChange={(event) => onMaxRuntimeChange(Number(event.target.value))}
                  />
                </label>
                {runtimeError && <p className="status error small" role="alert">{runtimeError}</p>}
              </div>
            </details>
          )}

          {specsNote && <p className="muted small" role="status">{specsNote}</p>}
          {specs.length > 0 && <ComputeSpecs specs={specs} />}

          <div className="runtimePopFooter">
            <button
              type="button"
              className="button secondary small"
              disabled={loadingCheck}
              onClick={onCheckGpu}
            >
              {loadingCheck ? <Loader size={13} className="runtimeSpin" aria-hidden /> : <Search size={13} aria-hidden />}
              {loadingCheck ? '检查中…' : '检查可用 GPU'}
            </button>
            <button
              type="button"
              className="button secondary small"
              onClick={() => { setOpen(false); onOpenCompute(); }}
            >
              <Wrench size={13} aria-hidden />{isAdmin ? '算力与对账' : '算力用量'}
            </button>
            {activeJobsCount > 0 && (isAdmin || !hasShared) && (
              <button
                type="button"
                className="button danger small"
                onClick={() => { setOpen(false); onEmergencyStop(); }}
              >
                <Square size={12} aria-hidden />急停任务 ({activeJobsCount})
              </button>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
