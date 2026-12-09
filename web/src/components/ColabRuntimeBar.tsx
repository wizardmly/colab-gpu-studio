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
import { buildGpuSpecOptions, gpuSpecKeyId } from '../lib/colab-check';
import type { FailureRetryMode, GpuSelectionMode } from '../lib/v020-types';
import { formatInstanceTime } from '../lib/instance-time';
import { instanceIdentity, instanceQueueable, instanceReusable } from '../lib/instance-submission';
import { cuNumber, keyId, readableState } from '../lib/ui-helpers';
import type { RuntimeChoice } from '../pages/CreatePage';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { ComputeSpecs } from './ComputeSpecs';
import type { RuntimeLifecycle } from './RuntimeSelection';

const LIFECYCLE_OPTIONS: Array<{ value: RuntimeLifecycle; label: string }> = [
  { value: 'smart', label: '智能：短暂空闲保留（默认）' },
  { value: 'save', label: '跑完释放（最省 CU）' },
  { value: 'retain', label: '跑完保留热机（连抽免冷启动）' },
  { value: 'batch', label: '批次排队复用' },
];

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
  onStopInstance: (instance: GpuInstance) => void;
  onEmergencyStop: () => void;
  onOpenCompute: () => void;
  onOpenSettings: () => void;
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
  onStopInstance,
  onEmergencyStop,
  onOpenCompute,
  onOpenSettings,
  isAdmin = false,
}: ColabRuntimeBarProps) {
  const [open, setOpen] = useState(false);
  const [enabling, setEnabling] = useState(false);
  const [localError, setLocalError] = useState('');
  const [customRetryLimit, setCustomRetryLimit] = useState(false);
  const wrapRef = useRef<HTMLDivElement>(null);
  const enableKeys = useRef<Record<string, string>>({});

  const summary = describeColabRuntime({ runtime, settings, accounts, instances, runtimeChoice });
  const gpuSelection: GpuSelectionMode = runtimeChoice.gpuSelection || 'workflow';
  const failureRetry: FailureRetryMode = runtimeChoice.failureRetry || 'alloc';
  const rawRetryMax = runtimeChoice.failureRetryMax === undefined ? 5 : Number(runtimeChoice.failureRetryMax);
  const failureRetryMax = Number.isFinite(rawRetryMax)
    ? (rawRetryMax < 0 ? -1 : Math.max(0, Math.min(1000, Math.floor(rawRetryMax))))
    : 5;
  const isPresetLimit = failureRetryMax === -1 || [0, 5, 10, 20, 50].includes(failureRetryMax);
  const showCustomRetryInput = customRetryLimit || !isPresetLimit;
  const retryLimitSelectValue = showCustomRetryInput ? 'custom' : String(failureRetryMax);
  const gpuSpecOptions = buildGpuSpecOptions(specs, runtimeChoice.requestedSpec);
  const selectedGpuSpec = runtimeChoice.requestedSpec || gpuSpecOptions[0]?.key || null;
  const realAvailable = Boolean(settings?.real_enabled) && settings?.offline_mode !== true;
  const dailyCap = Number(usage?.daily_limit || settings?.budget?.daily_units || 0);
  const used = Number(usage?.actual_units ?? usage?.estimated_units ?? 0);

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
    setEnabling(true);
    setLocalError('');
    const key = enableKeys.current[account.account_id] ||= `enable-${account.account_id}-${keyId()}`;
    const patch: Record<string, unknown> = { allow_allocation: true };
    if (isAccountBudgetMissing(account)) {
      const fallbackCap = dailyCap > 0 ? dailyCap : 100;
      patch.budget = { daily: fallbackCap, daily_units: fallbackCap };
    }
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
        data-tone={summary.tone}
        aria-expanded={open}
        aria-haspopup="dialog"
        aria-label={`Colab 运行时状态：${summary.pillLabel}`}
        onClick={() => setOpen((current) => !current)}
      >
        <span className="runtimeDot" data-tone={summary.tone} aria-hidden />
        <span className="runtimePillTitle">{summary.pillLabel}</span>
        {summary.pillSub && <small className="runtimePillSub">{summary.pillSub}</small>}
        <ChevronDown size={14} strokeWidth={1.8} aria-hidden className={open ? 'runtimeChevOpen' : undefined} />
      </button>

      {open && (
        <section className="runtimePopover" role="dialog" aria-label="Colab 运行时控制">
          <div className="runtimePopHead">
            <div>
              <strong>Colab 运行时</strong>
              <p className="muted small">
                今日用量 {cuNumber(used)} / {dailyCap || '—'} CU
                {activeJobsCount > 0 ? ` · ${activeJobsCount} 个进行中` : ''}
              </p>
            </div>
            <span className={`pill ${runtime === 'colab' && realAvailable ? 'solid' : ''}`}>
              {runtime === 'colab' && realAvailable ? 'Colab GPU' : '离线模拟'}
            </span>
          </div>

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

          {realAvailable && !summary.activeAccount && (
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

          {realAvailable && summary.needsDriveAccount && (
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

          {realAvailable && !summary.usableAccounts.length && summary.needsAllocationAccount && (
            <div className="runtimeNotice">
              <p className="small">
                {isAdmin
                  ? `账号「${summary.needsAllocationAccount.alias}」已连接，但尚未开启「允许分配」或安全预算。`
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
                  {enabling ? '开启中…' : `一键启用「${summary.needsAllocationAccount.alias}」算力分配`}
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
                          className={`button small ${pinned ? '' : 'secondary'}`}
                          onClick={() => updateChoice({
                            accountId: inst.account_id || runtimeChoice.accountId,
                            instanceId: pinned ? null : id,
                            queueMode: 'queue',
                          })}
                        >
                          {pinned ? (reusable ? '已锁定复用' : '已锁定接力') : (reusable ? '复用此热机' : '排队接力此机')}
                        </button>
                      )}
                      {state !== 'releasing' && (() => {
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
                              onClick={() => onStopInstance(inst)}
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
            <div className="runtimeControls">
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

              <label className="field">
                <span>任务结束后策略</span>
                <select
                  id="topbar-runtime-lifecycle"
                  value={runtimeChoice.lifecycle}
                  onChange={(event) => updateChoice({ lifecycle: event.target.value as RuntimeLifecycle })}
                >
                  {LIFECYCLE_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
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

              {!runtimeChoice.instanceId && (
                <>
                  <label className="field">
                    <span>GPU 选机策略</span>
                    <select
                      id="topbar-runtime-gpu"
                      value={gpuSelection}
                      onChange={(event) => {
                        const next = event.target.value as GpuSelectionMode;
                        if (next === 'specific') {
                          updateChoice({
                            gpuSelection: 'specific',
                            requestedSpec: runtimeChoice.requestedSpec || gpuSpecOptions[0]?.key || null,
                          });
                        } else {
                          updateChoice({ gpuSelection: next, requestedSpec: null });
                        }
                      }}
                    >
                      <option value="workflow">按工作流推荐机型</option>
                      <option value="auto">自动顺延可用机型</option>
                      <option value="specific">指定 GPU</option>
                    </select>
                  </label>
                  {gpuSelection === 'specific' && (
                    <label className="field">
                      <span>指定目标 GPU</span>
                      <select
                        id="topbar-runtime-gpu-spec"
                        value={gpuSpecKeyId(selectedGpuSpec)}
                        onChange={(event) => {
                          const picked = gpuSpecOptions.find((opt) => opt.id === event.target.value);
                          if (picked) updateChoice({ gpuSelection: 'specific', requestedSpec: picked.key });
                        }}
                      >
                        {gpuSpecOptions.map((opt) => (
                          <option key={opt.id} value={opt.id}>{opt.label}</option>
                        ))}
                      </select>
                    </label>
                  )}
                </>
              )}

              <label className="field">
                <span>失败时自动重试</span>
                <select
                  id="topbar-runtime-failure-retry"
                  value={failureRetry}
                  onChange={(event) => {
                    const next = event.target.value as FailureRetryMode;
                    if (next === 'none') {
                      setCustomRetryLimit(false);
                      updateChoice({ failureRetry: 'none', failureRetryMax: 0 });
                    } else {
                      updateChoice({
                        failureRetry: next,
                        failureRetryMax: failureRetryMax === 0 ? 5 : failureRetryMax,
                      });
                    }
                  }}
                >
                  <option value="alloc">仅申请失败自动重试（默认）</option>
                  <option value="all">申请或运行异常都自动重试</option>
                  <option value="none">不自动重试</option>
                </select>
              </label>

              {failureRetry !== 'none' && (
                <>
                  <label className="field">
                    <span>自动重试上限</span>
                    <select
                      id="topbar-runtime-failure-retry-limit"
                      value={retryLimitSelectValue}
                      onChange={(event) => {
                        const raw = event.target.value;
                        if (raw === 'custom') {
                          setCustomRetryLimit(true);
                          if (failureRetryMax < 0) updateChoice({ failureRetry, failureRetryMax: 10 });
                          return;
                        }
                        setCustomRetryLimit(false);
                        updateChoice({ failureRetry, failureRetryMax: Number(raw) });
                      }}
                    >
                      <option value="0">0（不自动重试）</option>
                      <option value="5">5 次（默认）</option>
                      <option value="10">10 次</option>
                      <option value="20">20 次</option>
                      <option value="50">50 次</option>
                      <option value="custom">自定义次数（0–1000）</option>
                      <option value="-1">无限重试（直到成功或手动取消）</option>
                    </select>
                  </label>

                  {showCustomRetryInput && (
                    <label className="field">
                      <span>自定义重试上限（0 为不重试，1–1000）</span>
                      <input
                        id="topbar-runtime-failure-retry-max"
                        type="number"
                        min={0}
                        max={1000}
                        step={1}
                        value={failureRetryMax >= 0 ? failureRetryMax : 10}
                        onChange={(event) => {
                          const parsed = event.target.value === ''
                            ? 0
                            : Math.max(0, Math.min(1000, Math.floor(Number(event.target.value))));
                          if (Number.isFinite(parsed)) {
                            updateChoice({ failureRetry, failureRetryMax: parsed });
                          }
                        }}
                      />
                    </label>
                  )}
                </>
              )}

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
              <Wrench size={13} aria-hidden />算力与对账
            </button>
            {activeJobsCount > 0 && (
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
