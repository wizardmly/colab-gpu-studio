import { useState } from 'react';
import { buildGpuSpecOptions, gpuSpecKeyId, normalizeRetryMax } from '../lib/colab-check';
import type { FailureRetryMode, GpuSelectionMode } from '../lib/v020-types';
import type { RuntimeSelectionProps, RuntimeSelectionValue } from './RuntimeSelection';
import styles from './v020.module.css';

type Props = Pick<RuntimeSelectionProps, 'value' | 'onChange' | 'specs' | 'loadingCheck' | 'onCheckGpu'> & {
  idPrefix: string;
  compact?: boolean;
};

export function RuntimePolicyFields({ value, onChange, specs, loadingCheck, onCheckGpu, idPrefix, compact }: Props) {
  const labelClass = compact ? 'field' : undefined;
  const gpuId = `${idPrefix}-${compact ? 'gpu' : 'gpu-selection'}`;
  const gpuSelection = value.gpuSelection || 'workflow';
  const gpuSpecOptions = buildGpuSpecOptions(specs, value.requestedSpec);
  const selectedGpuSpec = value.requestedSpec || gpuSpecOptions[0]?.key || null;
  const hasLiveGpuSpecs = gpuSpecOptions.some((opt) => opt.source === 'live');
  const failureRetry = value.failureRetry || 'alloc';
  const failureRetryMax = normalizeRetryMax(failureRetry, value.failureRetryMax);
  // Keep the editor open when typing a preset, but follow changes from the other form.
  const [customLimit, setCustomLimit] = useState<number | null>(null);
  if (customLimit !== null && customLimit !== failureRetryMax) setCustomLimit(null);
  const showCustomRetryInput = customLimit === failureRetryMax || ![-1, 0, 5, 10, 20, 50].includes(failureRetryMax);
  const retryLimitSelectValue = showCustomRetryInput ? 'custom' : String(failureRetryMax);

  function update(patch: Partial<RuntimeSelectionValue>) {
    onChange({ ...value, ...patch });
  }

  return <>
    {!value.instanceId && (
      <>
        <div className={styles.selectionRow}>
          <label className={labelClass} htmlFor={gpuId}><span>{compact ? 'GPU 选机策略' : 'GPU 配置'}</span>
            <select
              id={gpuId}
              value={gpuSelection}
              onChange={(event) => {
                const next = event.target.value as GpuSelectionMode;
                if (next === 'specific') {
                  update({ gpuSelection: 'specific', requestedSpec: selectedGpuSpec });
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
          {!compact && <p className={styles.selectionHint}>
            {gpuSelection === 'auto'
              ? '按机器列表顺序申请，当前配置无法分配时尝试下一项，每项尝试一次。'
              : gpuSelection === 'specific'
                ? '严格申请下方指定的 GPU 规格；排队等待与热机复用也会按该机型匹配。'
                : '只申请工作流指定的 GPU 配置。'}
          </p>}
        </div>
        {gpuSelection === 'specific' && (
          <div className={styles.selectionRow}>
            <label className={labelClass} htmlFor={`${idPrefix}-gpu-spec`}><span>指定目标 GPU</span>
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
            {!compact && <p className={styles.selectionHint}>
              {hasLiveGpuSpecs
                ? '已加载当前账号的可用 Colab GPU 资格列表。'
                : '当前为常用 Colab GPU 规格列表，可刷新获取账号实际申请资格。'}
            </p>}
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
      <label className={labelClass} htmlFor={`${idPrefix}-failure-retry`}><span>失败时自动重试</span>
        <select
          id={`${idPrefix}-failure-retry`}
          value={failureRetry}
          onChange={(event) => {
            const next = event.target.value as FailureRetryMode;
            if (next === 'none') {
              setCustomLimit(null);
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
      {!compact && <p className={styles.selectionHint}>
        {failureRetry === 'none' || failureRetryMax === 0
          ? '申请或运行失败后，需要手动重试。'
          : failureRetryMax < 0
            ? (failureRetry === 'all'
              ? '将按 15s → 30s → 60s 持续原地无限重试（含申请与运行异常，不含参数/预算/超时错误），直到成功或手动取消。'
              : '遇到 Colab 无空闲 GPU（NO_RUNTIMES）或创建异常时，将按 15s → 30s → 60s 持续原地无限重试，直到成功或手动取消。')
            : failureRetry === 'all'
              ? '除了申请无空闲算力，运行中断或执行异常也会在释放旧机后自动间隔重试（不重试参数、预算或超时错误）。'
              : '遇到 Colab 无空闲 GPU（NO_RUNTIMES）或创建异常时，按 15s → 30s → 60s 间隔重试，不新建重复任务。'}
      </p>}
    </div>
    {failureRetry !== 'none' && (
      <>
        <div className={styles.selectionRow}>
          <label className={labelClass} htmlFor={`${idPrefix}-failure-retry-limit`}><span>自动重试上限</span>
            <select
              id={`${idPrefix}-failure-retry-limit`}
              value={retryLimitSelectValue}
              onChange={(event) => {
                const raw = event.target.value;
                if (raw === 'custom') {
                  setCustomLimit(failureRetryMax < 0 ? 10 : failureRetryMax);
                  if (failureRetryMax < 0) update({ failureRetry, failureRetryMax: 10 });
                  return;
                }
                setCustomLimit(null);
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
            <label className={labelClass} htmlFor={`${idPrefix}-failure-retry-max`}><span>自定义重试上限（0 为不自动重试，支持 1–1000）</span>
              <input
                id={`${idPrefix}-failure-retry-max`}
                type="number"
                min={0}
                max={1000}
                step={1}
                value={failureRetryMax}
                onChange={(event) => {
                  const parsed = event.target.value === ''
                    ? 0
                    : Math.max(0, Math.min(1000, Math.floor(Number(event.target.value))));
                  if (Number.isFinite(parsed)) {
                    setCustomLimit(parsed);
                    update({ failureRetry, failureRetryMax: parsed });
                  }
                }}
              />
            </label>
          </div>
        )}
      </>
    )}
  </>;
}
