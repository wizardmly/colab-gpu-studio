import { useEffect, useState } from 'react';
import { RotateCcw, X } from 'lucide-react';
import type { ComputeSpec, GpuJob } from '../lib/gpu-api';
import { buildGpuSpecOptions } from '../lib/colab-check';
import { instanceIdentity, instanceQueueable } from '../lib/instance-submission';
import type { FailureRetryMode, GpuSelectionMode, GpuSpecKey } from '../lib/v020-types';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { RuntimeSelection, type RuntimeLifecycle, type RuntimeSelectionValue } from './RuntimeSelection';
import styles from '../gpu.module.css';

function toGpuSpecKey(raw: { variant?: string; accelerator?: string; shape?: string } | null | undefined): GpuSpecKey | null {
  const accelerator = typeof raw?.accelerator === 'string' ? raw.accelerator.trim().toUpperCase() : '';
  if (!accelerator || accelerator === 'NONE') return null;
  const shape = String(raw?.shape || '').toUpperCase() === 'SHAPE_HIGHMEM' ? 'SHAPE_HIGHMEM' : 'SHAPE_STANDARD';
  return { variant: 'VARIANT_GPU', accelerator, shape };
}

function normalizeRetryMax(mode: FailureRetryMode, rawMax: unknown): number {
  if (mode === 'none') return 0;
  const parsed = rawMax === undefined || rawMax === null ? 5 : Number(rawMax);
  if (!Number.isFinite(parsed)) return 5;
  return parsed < 0 ? -1 : Math.max(0, Math.min(1000, Math.floor(parsed)));
}

export function buildInitialRetryDraft(
  job: GpuJob,
  fallbackChoice: RuntimeSelectionValue,
  instances: GpuInstance[],
  runtimeCap: number,
): { choice: RuntimeSelectionValue; maxRuntime: number } {
  const policy = job.execution_policy || {};
  const accountId = (typeof policy.account_id === 'string' && policy.account_id)
    || (typeof job.requested_account_id === 'string' && job.requested_account_id)
    || (typeof job.account_id === 'string' && job.account_id)
    || fallbackChoice.accountId
    || null;
  const rawInstanceId = (typeof policy.instance_id === 'string' && policy.instance_id)
    || (typeof job.requested_instance_id === 'string' && job.requested_instance_id)
    || null;
  const matchedInstance = rawInstanceId
    ? instances.find((item) => instanceIdentity(item) === rawInstanceId && instanceQueueable(item))
    : undefined;
  const instanceId = matchedInstance ? rawInstanceId : null;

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
      accountId,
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
): { ok: true; policy: Record<string, unknown> } | { ok: false; message: string } {
  const decision = resolveInstanceSubmission(choice, instances);
  if (!decision.ok) return { ok: false, message: decision.message };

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

// Re-export locally from instance-submission so helpers stay self-contained without unused import warnings.
import { resolveInstanceSubmission } from '../lib/instance-submission';

export function RetryCloudDialog({
  job,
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
  onConfirm: (executionPolicy: Record<string, unknown>) => void;
}) {
  const initial = buildInitialRetryDraft(job, fallbackChoice, instances, runtimeCap);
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
  const failureText = String(job.error_message || job.error || '');
  const isNoRuntimes = job.error_code === 'gpu_no_runtimes'
    || /NO_RUNTIMES|无法分配运行时/i.test(failureText);
  const canEditParams = Boolean(onEditInCreate && (job.resolved_params || job.params));
  const isRerunCompleted = String(job.state || '').toLowerCase() === 'completed';

  function handleConfirm() {
    if (busy) return;
    if (runtimeInvalid) {
      setLocalError(runtimeInvalid);
      return;
    }
    const built = buildRetryExecutionPolicy(choice, maxRuntime, instances, specs);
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
        className={styles.dialog}
        role="dialog"
        aria-modal="true"
        aria-label="修改重试云参数"
        onClick={(event) => event.stopPropagation()}
      >
        <div className={styles.cardHead}>
          <div>
            <h2>{isRerunCompleted ? '调整云参数并再次生成' : '修改重试云参数'}</h2>
            <p className="muted small">
              {job.workflow_key || `任务 ${job.id.slice(0, 8)}`}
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

        {failureText && (
          <p className="status error small" role="status">上次原因：{failureText}</p>
        )}

        {isNoRuntimes && (
          <p className="muted small">
            提示：当前机型暂时没有空闲算力，可在下方将「GPU 配置」切换为「指定 GPU」（例如换用 L4、G4、A100）或「按列表自动尝试」，也可切换其他 Google 账号后重试。
          </p>
        )}

        <RuntimeSelection
          idPrefix="retry-runtime"
          value={choice}
          accounts={accounts}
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

        {(localError || error) && (
          <p className="status error small" role="alert">{localError || error}</p>
        )}

        <div className="actions">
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
            disabled={busy || Boolean(runtimeInvalid)}
            onClick={handleConfirm}
          >
            <RotateCcw size={14} strokeWidth={1.8} aria-hidden />
            {busy ? '提交中…' : isRerunCompleted ? '确认再次生成' : '确认重试'}
          </button>
        </div>
      </section>
    </div>
  );
}
