import { useEffect, useState } from 'react';
import { errorSummary } from '../lib/job-detail-copy';
import { workflowTitle } from '../lib/workflow-copy';
import { RotateCcw, X } from 'lucide-react';
import type { ComputeSpec, GpuJob } from '../lib/gpu-api';
import { buildGpuSpecOptions, normalizeRetryMax } from '../lib/colab-check';
import { instanceIdentity, instanceQueueable, resolveInstanceSubmission } from '../lib/instance-submission';
import type { GpuExecutionPolicyV020, FailureRetryMode, GpuSelectionMode, GpuSpecKey } from '../lib/v020-types';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { sharedIncompatibility, type SharedWorkflow } from '../lib/shared-instance';
import { isAccountSelectable, RuntimeSelection, type RuntimeLifecycle, type RuntimeSelectionValue } from './RuntimeSelection';
import styles from '../gpu.module.css';

function toGpuSpecKey(raw: { variant?: string; accelerator?: string; shape?: string } | null | undefined): GpuSpecKey | null {
  const accelerator = typeof raw?.accelerator === 'string' ? raw.accelerator.trim().toUpperCase() : '';
  if (!accelerator || accelerator === 'NONE') return null;
  const shape = String(raw?.shape || '').toUpperCase() === 'SHAPE_HIGHMEM' ? 'SHAPE_HIGHMEM' : 'SHAPE_STANDARD';
  return { variant: 'VARIANT_GPU', accelerator, shape };
}

export function buildInitialRetryDraft(
  job: GpuJob,
  fallbackChoice: RuntimeSelectionValue,
  instances: GpuInstance[],
  runtimeCap: number,
  randomSeed = false,
): { choice: RuntimeSelectionValue; maxRuntime: number } {
  const policy = job.execution_policy || {};
  // A scheduled account is not an explicit pin for a new random generation.
  const requested = policy.account_id ?? job.requested_account_id ?? null;
  const accountId = randomSeed || job.shared_instance ? requested : requested || job.account_id || fallbackChoice.accountId || null;
  const rawInstanceId = (typeof policy.instance_id === 'string' && policy.instance_id)
    || (typeof job.requested_instance_id === 'string' && job.requested_instance_id)
    || null;
  const matchedInstance = rawInstanceId
    ? instances.find((item) => instanceIdentity(item) === rawInstanceId && instanceQueueable(item))
    : undefined;
  const instanceId = matchedInstance && (matchedInstance.is_shared || !randomSeed || accountId) ? rawInstanceId : null;

  const policyGpu = policy.gpu_selection;
  const gpuSelection: GpuSelectionMode = policyGpu === 'workflow' || policyGpu === 'auto' || policyGpu === 'specific'
    ? policyGpu
    : (fallbackChoice.gpuSelection || 'workflow');
  const rawSpec = toGpuSpecKey(policy.requested_spec ?? job.runtime_spec_requested);
  const requestedSpec = gpuSelection === 'specific'
    ? (rawSpec ?? fallbackChoice.requestedSpec ?? null)
    : null;

  const rawLifecycle = policy.lifecycle;
  const lifecycle: RuntimeLifecycle = rawLifecycle === 'save' || rawLifecycle === 'batch' || rawLifecycle === 'smart' || rawLifecycle === 'retain'
    ? rawLifecycle
    : fallbackChoice.lifecycle;
  const rawIdle = policy.retain_idle_minutes ?? fallbackChoice.retainIdleMinutes ?? 15;
  const retainIdleMinutes = Math.max(1, Math.min(30, Math.round(Number(rawIdle) || 15)));
  const queueMode = policy.queue_mode === 'new_instance' ? 'new_instance' : 'queue';
  const rawRetryMode = policy.failure_retry;
  const failureRetry: FailureRetryMode = rawRetryMode === 'none' || rawRetryMode === 'alloc' || rawRetryMode === 'all'
    ? rawRetryMode
    : (fallbackChoice.failureRetry || 'alloc');
  const failureRetryMax = normalizeRetryMax(
    failureRetry,
    policy.failure_retry_max ?? fallbackChoice.failureRetryMax ?? 5,
  );

  const rawMaxRuntime = Number(policy.max_runtime_minutes ?? job.max_runtime_minutes ?? 60);
  const safeCap = Math.max(1, Math.round(runtimeCap || 60));
  const maxRuntime = Number.isFinite(rawMaxRuntime) && rawMaxRuntime >= 1
    ? Math.max(1, Math.min(safeCap, Math.round(rawMaxRuntime)))
    : Math.min(60, safeCap);

  return {
    choice: {
      accountId: matchedInstance?.is_shared ? matchedInstance.account_id || null : accountId,
      instanceId,
      lifecycle,
      retainIdleMinutes,
      gpuSelection,
      requestedSpec,
      queueMode,
      failureRetry,
      failureRetryMax,
    },
    maxRuntime,
  };
}

export function buildRetryExecutionPolicy(
  choice: RuntimeSelectionValue,
  maxRuntime: number,
  instances: GpuInstance[],
  specs: ComputeSpec[],
  workflow?: SharedWorkflow,
): { ok: true; policy: GpuExecutionPolicyV020 & Record<string, unknown> } | { ok: false; message: string } {
  const decision = resolveInstanceSubmission(choice, instances);
  if (!decision.ok) return { ok: false, message: decision.message };

  const target = instances.find(inst => decision.instanceId && instanceIdentity(inst) === decision.instanceId);
  if (target?.is_shared) {
    const reason = sharedIncompatibility(target, workflow);
    if (target.provider !== 'colab' || reason) return { ok: false, message: reason || '所选共享机器不支持 Colab' };
  }
  const effectiveGpuSelection: GpuSelectionMode = !decision.instanceId
    ? (choice.gpuSelection || 'workflow')
    : 'workflow';
  const effectiveRequestedSpec = !decision.instanceId && effectiveGpuSelection === 'specific'
    ? (choice.requestedSpec || buildGpuSpecOptions(specs)[0]?.key || null)
    : null;
  if (effectiveGpuSelection === 'specific' && !effectiveRequestedSpec) {
    return { ok: false, message: '请选择目标 GPU 规格，或切换为按列表自动尝试 / 工作流默认配置。' };
  }

  const rawMode: FailureRetryMode = choice.failureRetry || 'alloc';
  const normalizedMax = normalizeRetryMax(rawMode, choice.failureRetryMax);
  const effectiveMode: FailureRetryMode = normalizedMax === 0 ? 'none' : rawMode;

  return {
    ok: true,
    policy: {
      provider: 'colab',
      max_runtime_minutes: maxRuntime,
      allocation: decision.allocation,
      account_id: decision.accountId,
      instance_id: decision.instanceId,
      gpu_selection: effectiveGpuSelection,
      ...(effectiveRequestedSpec ? { requested_spec: effectiveRequestedSpec } : {}),
      queue_mode: decision.queueMode,
      lifecycle: choice.lifecycle,
      retain_idle_minutes: choice.retainIdleMinutes,
      failure_retry: effectiveMode,
      failure_retry_max: normalizedMax,
    },
  };
}

export function RetryCloudDialog({
  job, workflow,
  randomSeed = false,
  fallbackChoice,
  accounts,
  instances,
  specs,
  loadingCheck = false,
  onCheckGpu,
  runtimeCap,
  busy = false,
  error = '',
  onClose,
  onEditInCreate,
  onConfirm,
}: {
  job: GpuJob;
  workflow?: SharedWorkflow;
  randomSeed?: boolean;
  fallbackChoice: RuntimeSelectionValue;
  accounts: GpuAccount[];
  instances: GpuInstance[];
  specs: ComputeSpec[];
  loadingCheck?: boolean;
  onCheckGpu?: () => void;
  runtimeCap: number;
  busy?: boolean;
  error?: string;
  onClose: () => void;
  onEditInCreate?: (job: GpuJob) => void;
  onConfirm: (executionPolicy: GpuExecutionPolicyV020 & Record<string, unknown>) => void;
}) {
  const initial = buildInitialRetryDraft(job, fallbackChoice, instances, runtimeCap, randomSeed);
  const [choice, setChoice] = useState<RuntimeSelectionValue>(initial.choice);
  const [maxRuntime, setMaxRuntime] = useState<number>(initial.maxRuntime);
  const [localError, setLocalError] = useState('');

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busy) onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [busy, onClose]);

  const safeCap = Math.max(1, Math.round(runtimeCap || 60));
  const runtimeInvalid = !Number.isInteger(maxRuntime) || maxRuntime < 1 || maxRuntime > safeCap
    ? `请输入 1 到 ${safeCap} 分钟。`
    : '';
  const failureText = errorSummary(job.error_message || job.error || job.error_code || '');
  const options = buildGpuSpecOptions(specs);
  const canEditParams = Boolean(!randomSeed && onEditInCreate && (job.resolved_params || job.params));
  const isRerunCompleted = String(job.state || '').toLowerCase() === 'completed';

  const title = randomSeed ? '换随机种子再次生成' : isRerunCompleted ? '按原参数再次生成' : '修改重试云参数';
  const projectAccounts = randomSeed ? accounts.filter(account =>
    !Array.isArray(account.projects) || !account.projects.length || account.projects.includes(job.project_id)) : accounts;
  const selectedId = choice.accountId || instances.find(item => instanceIdentity(item) === choice.instanceId)?.account_id;
  const unavailable = randomSeed && selectedId && !projectAccounts.some(account =>
    account.account_id === selectedId && isAccountSelectable(account));

  function handleConfirm() {
    if (busy || unavailable) return;
    if (runtimeInvalid) {
      setLocalError(runtimeInvalid);
      return;
    }
    const built = buildRetryExecutionPolicy(choice, maxRuntime, instances, specs, workflow);
    if (!built.ok) {
      setLocalError(built.message);
      return;
    }
    setLocalError('');
    onConfirm(built.policy);
  }

  return (
    <div
      className={styles.dialogBackdrop}
      role="presentation"
      onClick={() => { if (!busy) onClose(); }}
    >
      <section
        className={`${styles.dialog} ${styles.retryDialog}`}
        role="dialog"
        aria-modal="true"
        aria-label={title}
        onClick={(event) => event.stopPropagation()}
      >
        <div className={styles.cardHead}>
          <div>
            <h2>{title}</h2>
            <p className="muted small">
              {workflowTitle(job)}
              {!randomSeed && isRerunCompleted && (job.resolved_seed ?? job.resolved_params?.seed) != null && ` · 种子 ${job.resolved_seed ?? job.resolved_params?.seed}`}
              {job.workflow_version !== undefined ? ` · v${String(job.workflow_version)}` : ''}
            </p>
          </div>
          <button
            className={styles.iconGhost}
            type="button"
            aria-label="关闭"
            disabled={busy}
            onClick={onClose}
          >
            <X size={18} strokeWidth={1.6} aria-hidden />
          </button>
        </div>

        {randomSeed && <p className="status">将使用新的随机种子创建 Colab 任务，运行会消耗真实 CU。</p>}
        {unavailable && <p className="status error" role="alert">指定账号已不可用，请重新选择可用账号或自动选择。</p>}
        {failureText && (
          <p className="status error small" role="status">上次原因：{failureText}</p>
        )}

        <div className={styles.stack}>
          <strong>换用 GPU 规格</strong>
          <div className={styles.chipRow} role="group" aria-label="换用 GPU 规格">
            {['L4', 'A100', '自动尝试'].map(label => {
              const auto = label === '自动尝试';
              const spec = options.find(option => option.key.accelerator === label)?.key;
              const selected = !choice.instanceId && (auto ? choice.gpuSelection === 'auto'
                : choice.gpuSelection === 'specific' && choice.requestedSpec?.accelerator === label);
              return <button key={label} className={styles.chip} data-active={selected} aria-pressed={selected}
                type="button" disabled={busy || (!auto && !spec)} onClick={() => {
                  setLocalError('');
                  setChoice({ ...choice, instanceId: null, gpuSelection: auto ? 'auto' : 'specific', requestedSpec: spec || null });
                }}>{label}</button>;
            })}
          </div>
          <small className="muted">当前选择 · {choice.instanceId ? '复用指定机器' : choice.gpuSelection === 'auto'
            ? '自动尝试' : choice.requestedSpec?.accelerator || '工作流默认配置'}</small>
        </div>

        <RuntimeSelection workflow={workflow}
          idPrefix="retry-runtime"
          retryTimeout={
            <div className="field">
              <label htmlFor="retry-max-runtime">单个任务最长运行（分钟）</label>
              <input
                id="retry-max-runtime"
                type="number"
                inputMode="numeric"
                min={1}
                max={safeCap}
                value={maxRuntime || ''}
                aria-invalid={Boolean(runtimeInvalid)}
                onChange={(event) => {
                  setLocalError('');
                  setMaxRuntime(Number(event.target.value));
                }}
              />
              <span className="muted small">服务器上限 {safeCap} 分钟（含环境恢复与采样时间）。</span>
            </div>
          }
          value={choice}
          accounts={projectAccounts}
          instances={instances}
          provider="colab"
          specs={specs}
          loadingCheck={loadingCheck}
          onCheckGpu={onCheckGpu}
          onChange={(next) => {
            setLocalError('');
            setChoice(next);
          }}
        />

        {(localError || error) && (
          <p className="status error small" role="alert">{localError || error}</p>
        )}

        <div className={`actions ${styles.retryActions}`}>
          {canEditParams && (
            <button
              className="button secondary"
              type="button"
              disabled={busy}
              onClick={() => onEditInCreate?.(job)}
            >
              回创作页改生成参数
            </button>
          )}
          <button
            className="button secondary"
            type="button"
            disabled={busy}
            onClick={onClose}
          >
            取消
          </button>
          <button
            className="button"
            type="button"
            disabled={busy || Boolean(runtimeInvalid || unavailable)}
            onClick={handleConfirm}
          >
            <RotateCcw size={14} strokeWidth={1.8} aria-hidden />
            {busy ? '提交中…' : randomSeed ? '确认随机生成' : isRerunCompleted ? '确认再次生成' : '确认重试'}
          </button>
        </div>
      </section>
    </div>
  );
}
