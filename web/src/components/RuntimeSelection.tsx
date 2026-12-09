import { useState } from 'react';
import type { ComputeSpec, Provider } from '../lib/gpu-api';
import { buildGpuSpecOptions, gpuSpecKeyId } from '../lib/colab-check';
import { instanceIdentity, instanceMachineLabel, instanceQueueable, instanceReusable } from '../lib/instance-submission';
import type { FailureRetryMode, GpuSelectionMode, GpuSpecKey } from '../lib/v020-types';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { formatInstanceTime } from '../lib/instance-time';
import { gpuLabel } from '../lib/gpu-label';
import styles from './v020.module.css';

export type RuntimeLifecycle = 'save' | 'batch' | 'smart' | 'retain';

export interface RuntimeSelectionValue {
  accountId: string | null;
  instanceId: string | null;
  lifecycle: RuntimeLifecycle;
  retainIdleMinutes: number;
  gpuSelection?: GpuSelectionMode;
  requestedSpec?: GpuSpecKey | null;
  queueMode?: 'queue' | 'new_instance';
  failureRetry?: FailureRetryMode;
  failureRetryMax?: number;
}

export interface RuntimeSelectionProps {
  value: RuntimeSelectionValue;
  accounts: GpuAccount[];
  instances: GpuInstance[];
  provider: Provider;
  specs?: ComputeSpec[];
  loadingCheck?: boolean;
  onCheckGpu?: () => void;
  onChange: (value: RuntimeSelectionValue) => void;
  idPrefix?: string;
}

const lifecycleLabels: Record<RuntimeLifecycle, string> = {
  smart: '智能：短暂空闲保留',
  save: '节省：任务结束后释放',
  batch: '批次：兼容任务复用',
  retain: '保留：继续使用此机器',
};

function accountStatus(account: GpuAccount): string {
  return account.status || 'unknown';
}

function instanceId(instance: GpuInstance): string {
  return instanceIdentity(instance);
}

function isAccountSelectable(account: GpuAccount): boolean {
  const colabConnected = account.authorization?.colab?.connected === true || account.colab?.status === 'connected' || account.colab_status === 'connected';
  return account.enabled !== false && account.allow_allocation === true && accountStatus(account) === 'connected' && colabConnected;
}

function instanceLabel(instance: GpuInstance): string {
  const cutoff = instance.hard_deadline_at || instance.idle_deadline_at;
  return `${instance.instance_label || instance.label || instanceId(instance)} · ${gpuLabel(instance)} · ${instance.state || '状态未知'}${cutoff ? ` · 截止 ${formatInstanceTime(cutoff)}` : ''}`;
}

const RETRY_LIMIT_PRESETS = [0, 5, 10, 20, 50] as const;

export function RuntimeSelection({
  value,
  accounts,
  instances,
  provider,
  specs,
  loadingCheck,
  onCheckGpu,
  onChange,
  idPrefix = 'runtime',
}: RuntimeSelectionProps) {
  const retainId = idPrefix === 'runtime' ? 'retain-idle-minutes' : `${idPrefix}-retain-idle-minutes`;
  const [customRetryLimit, setCustomRetryLimit] = useState(false);
  const queueMode = value.queueMode === 'new_instance' ? 'new_instance' : 'queue';
  const gpuSelection: GpuSelectionMode = value.gpuSelection || 'workflow';
  const failureRetry: FailureRetryMode = value.failureRetry || 'alloc';
  const rawRetryMax = value.failureRetryMax === undefined ? 5 : Number(value.failureRetryMax);
  const failureRetryMax = Number.isFinite(rawRetryMax)
    ? (rawRetryMax < 0 ? -1 : Math.max(0, Math.min(1000, Math.floor(rawRetryMax))))
    : 5;
  const isPresetLimit = failureRetryMax === -1
    || (RETRY_LIMIT_PRESETS as readonly number[]).includes(failureRetryMax);
  const showCustomRetryInput = customRetryLimit || !isPresetLimit;
  const retryLimitSelectValue = showCustomRetryInput ? 'custom' : String(failureRetryMax);
  const gpuSpecOptions = buildGpuSpecOptions(specs, value.requestedSpec);
  const selectedGpuSpec = value.requestedSpec || gpuSpecOptions[0]?.key || null;
  const hasLiveGpuSpecs = gpuSpecOptions.some((opt) => opt.source === 'live');
  const selectedAccount = accounts.find((account) => account.account_id === value.accountId);
  const sameAccount = instances.filter((instance) => !value.accountId || instance.account_id === value.accountId);
  const queueableInstances = sameAccount.filter((instance) => instanceQueueable(instance));
  const staleInstance = value.instanceId ? sameAccount.find((instance) => instanceId(instance) === value.instanceId && !instanceQueueable(instance)) : undefined;
  const candidateInstances = staleInstance ? [...queueableInstances, staleInstance] : queueableInstances;
  const selectedInstance = candidateInstances.find((instance) => instanceId(instance) === value.instanceId);
  const hasAccounts = accounts.some(isAccountSelectable);
  const accountReason = !accounts.length ? '尚未加载账号。' : !hasAccounts ? '没有已连接且允许分配的账号；请先在设置中的账号目录完成授权。' : '';
  const instanceReason = queueMode !== 'new_instance' && value.instanceId && (!selectedInstance || !instanceQueueable(selectedInstance))
    ? '所选机器已释放或不能复用。提交前会停下来，不会静默改用其他账号。'
    : '';

  function update(patch: Partial<RuntimeSelectionValue>) {
    onChange({ ...value, ...patch });
  }

  function changeAccount(accountId: string) {
    update({ accountId: accountId || null, instanceId: null });
  }

  return (
    <section className={styles.selection} aria-label="运行选择">
      <div className={styles.selectionPanel}>
        <div>
          <p className={styles.eyebrow}>运行设置</p>
          <h3>选择账号与机器</h3>
        </div>
        <div className={styles.selectionRow}>
          <label htmlFor={`${idPrefix}-account`}>账号
            <select id={`${idPrefix}-account`} value={value.accountId || ''} onChange={(event) => changeAccount(event.target.value)} disabled={!hasAccounts}>
              <option value="">自动选择（当前 owner 允许的账号）</option>
              {accounts.map((account) => <option key={account.account_id} value={account.account_id} disabled={!isAccountSelectable(account)}>{account.alias || account.account_id} · {accountStatus(account) === 'connected' ? '可用' : accountStatus(account)}</option>)}
            </select>
          </label>
          {accountReason && <span className={styles.selectionHint}>{accountReason}</span>}
        </div>
        <div className={styles.selectionRow}>
          <label htmlFor={`${idPrefix}-queue-mode`}>并发与排队策略
            <select
              id={`${idPrefix}-queue-mode`}
              value={queueMode}
              onChange={(event) => {
                const next = event.target.value === 'new_instance' ? 'new_instance' : 'queue';
                update({ queueMode: next, ...(next === 'new_instance' ? { instanceId: null } : {}) });
              }}
            >
              <option value="queue">按机型串行排队 · 自动接力热机（默认）</option>
              <option value="new_instance">新开机器并行跑（不等前序任务）</option>
            </select>
          </label>
          <span className={styles.selectionHint}>
            {queueMode === 'new_instance'
              ? '当前账号有任务时也会尝试新开一台 VM 并行执行。'
              : '有同账号或锁定热机在跑时自动停在排队队列，前序完成后立即接力这台机器。'}
          </span>
        </div>
        <div className={styles.selectionRow}>
          <label htmlFor={`${idPrefix}-instance`}>机器
            <select
              id={`${idPrefix}-instance`}
              value={queueMode === 'new_instance' ? '' : (value.instanceId || '')}
              onChange={(event) => update({ instanceId: event.target.value || null, queueMode: 'queue' })}
              disabled={queueMode === 'new_instance' || (!candidateInstances.length && Boolean(value.accountId))}
            >
              <option value="">自动分配兼容机器</option>
              {candidateInstances.map((instance) => {
                const qOk = instanceQueueable(instance);
                const rOk = instanceReusable(instance);
                return (
                  <option key={instanceId(instance)} value={instanceId(instance)} disabled={!qOk}>
                    {!qOk
                      ? `${instanceMachineLabel(instance)} · 不能复用`
                      : rOk
                        ? `${instanceLabel(instance)} · 空闲可立即复用`
                        : `${instanceLabel(instance)} · 运行中（选定后排队接力）`}
                  </option>
                );
              })}
            </select>
          </label>
          {selectedAccount && <span className={styles.selectionHint}>当前账号：{selectedAccount.alias}。指定机器时不会静默切换到其他账号。</span>}
          {instanceReason && <span className={styles.selectionHint}>{instanceReason}</span>}
        </div>
        {provider === 'colab' && !value.instanceId && (
          <>
            <div className={styles.selectionRow}>
              <label htmlFor={`${idPrefix}-gpu-selection`}>GPU 配置
                <select
                  id={`${idPrefix}-gpu-selection`}
                  value={gpuSelection}
                  onChange={(event) => {
                    const next = event.target.value as GpuSelectionMode;
                    if (next === 'specific') {
                      update({ gpuSelection: 'specific', requestedSpec: value.requestedSpec || gpuSpecOptions[0]?.key || null });
                    } else {
                      update({ gpuSelection: next, requestedSpec: null });
                    }
                  }}
                >
                  <option value="workflow">工作流默认配置</option>
                  <option value="auto">不指定，按机器列表自动尝试</option>
                  <option value="specific">指定 GPU</option>
                </select>
              </label>
              <p className={styles.selectionHint}>
                {gpuSelection === 'auto'
                  ? '按机器列表顺序申请，当前配置无法分配时尝试下一项，每项尝试一次。'
                  : gpuSelection === 'specific'
                    ? '严格申请下方指定的 GPU 规格；排队等待与热机复用也会按该机型匹配。'
                    : '只申请工作流指定的 GPU 配置。'}
              </p>
            </div>
            {gpuSelection === 'specific' && (
              <div className={styles.selectionRow}>
                <label htmlFor={`${idPrefix}-gpu-spec`}>指定目标 GPU
                  <select
                    id={`${idPrefix}-gpu-spec`}
                    value={gpuSpecKeyId(selectedGpuSpec)}
                    onChange={(event) => {
                      const picked = gpuSpecOptions.find((opt) => opt.id === event.target.value);
                      if (picked) update({ gpuSelection: 'specific', requestedSpec: picked.key });
                    }}
                  >
                    {gpuSpecOptions.map((opt) => (
                      <option key={opt.id} value={opt.id}>{opt.label}</option>
                    ))}
                  </select>
                </label>
                <p className={styles.selectionHint}>
                  {hasLiveGpuSpecs
                    ? '已加载当前账号的可用 Colab GPU 资格列表。'
                    : '当前为常用 Colab GPU 规格列表，可刷新获取账号实际申请资格。'}
                </p>
                {onCheckGpu && (
                  <button
                    type="button"
                    className="button secondary small"
                    style={{ alignSelf: 'flex-start' }}
                    disabled={loadingCheck}
                    onClick={onCheckGpu}
                  >
                    {loadingCheck ? '检查中…' : '刷新可用 GPU'}
                  </button>
                )}
              </div>
            )}
          </>
        )}
        <div className={styles.selectionRow}>
          <label htmlFor={`${idPrefix}-lifecycle`}>任务完成后的策略
            <select id={`${idPrefix}-lifecycle`} value={value.lifecycle} onChange={(event) => update({ lifecycle: event.target.value as RuntimeLifecycle })}>
              {(Object.keys(lifecycleLabels) as RuntimeLifecycle[]).map((lifecycle) => <option key={lifecycle} value={lifecycle}>{lifecycleLabels[lifecycle]}</option>)}
            </select>
          </label>
        </div>
        {(value.lifecycle === 'smart' || value.lifecycle === 'retain') && <div className={styles.selectionRow}>
          <label htmlFor={retainId}>空闲保留时间（分钟）
            <input id={retainId} type="number" min={1} max={30} step={1} value={value.retainIdleMinutes} onChange={(event) => update({ retainIdleMinutes: Math.max(1, Math.min(30, Number(event.target.value) || 1)) })} />
          </label>
          <p className={styles.cuHint}>保留期间仍会累计站内估算 CU；官方实际扣费来源未知，不显示为 0，也不承诺 Colab 永久在线。硬截止仍由服务端控制。</p>
        </div>}
        {provider === 'colab' && (
          <>
            <div className={styles.selectionRow}>
              <label htmlFor={`${idPrefix}-failure-retry`}>失败时自动重试
                <select
                  id={`${idPrefix}-failure-retry`}
                  value={failureRetry}
                  onChange={(event) => {
                    const next = event.target.value as FailureRetryMode;
                    if (next === 'none') {
                      setCustomRetryLimit(false);
                      update({ failureRetry: 'none', failureRetryMax: 0 });
                    } else {
                      update({
                        failureRetry: next,
                        failureRetryMax: failureRetryMax === 0 ? 5 : failureRetryMax,
                      });
                    }
                  }}
                >
                  <option value="alloc">仅申请失败自动重试（默认，如无空闲算力）</option>
                  <option value="all">申请或运行异常都自动重试</option>
                  <option value="none">不自动重试（失败后手动处理）</option>
                </select>
              </label>
              <p className={styles.selectionHint}>
                {failureRetry === 'none' || failureRetryMax === 0
                  ? '当前不会自动重试；遇到申请或执行失败时立即停在失败状态，需手动点击重试。'
                  : failureRetryMax < 0
                    ? (failureRetry === 'all'
                      ? '将按 15s → 30s → 60s 持续原地无限重试（含申请与运行异常，不含参数/预算/超时错误），直到成功或手动取消。'
                      : '遇到 Colab 无空闲 GPU（NO_RUNTIMES）或创建异常时，将按 15s → 30s → 60s 持续原地无限重试，直到成功或手动取消。')
                    : failureRetry === 'all'
                      ? '除了申请无空闲算力，运行中断或执行异常也会在释放旧机后自动原地退避重试（不重试参数、预算或超时错误）。'
                      : '遇到 Colab 无空闲 GPU（NO_RUNTIMES）或创建异常时，按 15s → 30s → 60s 退避原地重试，不新建重复任务。'}
              </p>
            </div>
            {failureRetry !== 'none' && (
              <>
                <div className={styles.selectionRow}>
                  <label htmlFor={`${idPrefix}-failure-retry-limit`}>自动重试上限
                    <select
                      id={`${idPrefix}-failure-retry-limit`}
                      value={retryLimitSelectValue}
                      onChange={(event) => {
                        const raw = event.target.value;
                        if (raw === 'custom') {
                          setCustomRetryLimit(true);
                          if (failureRetryMax < 0) update({ failureRetry, failureRetryMax: 10 });
                          return;
                        }
                        setCustomRetryLimit(false);
                        update({ failureRetry, failureRetryMax: Number(raw) });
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
                </div>
                {showCustomRetryInput && (
                  <div className={styles.selectionRow}>
                    <label htmlFor={`${idPrefix}-failure-retry-max`}>自定义重试上限（0 为不自动重试，支持 1–1000）
                      <input
                        id={`${idPrefix}-failure-retry-max`}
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
                            update({ failureRetry, failureRetryMax: parsed });
                          }
                        }}
                      />
                    </label>
                  </div>
                )}
              </>
            )}
          </>
        )}
        {provider === 'mock' && <p className={styles.selectionHint}>Mock 只用于离线验收，不会启动真实 GPU 或消耗 CU。</p>}
      </div>
    </section>
  );
}
