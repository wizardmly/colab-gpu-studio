import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Check, CloudDownload, HardDrive, RefreshCw, AlertTriangle } from 'lucide-react';
import {
  apiMessage,
  getWorkflowCacheStatus,
  prepareWorkflowCache,
  type GpuWorkflow,
  type WorkflowCacheStatus,
} from '../lib/gpu-api';
import type { GpuAccount } from './AccountDirectory';
import { formatBytes, keyId, terminalStates } from '../lib/ui-helpers';
import { jobStateLabel } from '../lib/job-stage-rows';
import styles from '../gpu.module.css';

export function WorkflowCachePanel({
  workflow,
  projectId,
  accounts = [],
  onOpenJob,
  onClose,
  compact = false,
}: {
  workflow: GpuWorkflow;
  projectId: string;
  accounts?: GpuAccount[];
  onOpenJob?: (jobId: string, projectId?: string) => void;
  onClose?: () => void;
  compact?: boolean;
}) {
  const usableAccounts = useMemo(
    () => accounts.filter((a) => a.enabled !== false && a.authorization?.colab?.connected && a.authorization?.drive?.connected),
    [accounts],
  );
  const [expanded, setExpanded] = useState(false);
  const [accountId, setAccountId] = useState<string>(() => usableAccounts[0]?.account_id || '');
  const [status, setStatus] = useState<WorkflowCacheStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [createdJobId, setCreatedJobId] = useState('');
  const prepKeyRef = useRef('');

  useEffect(() => {
    if (!accountId && usableAccounts[0]?.account_id) {
      setAccountId(usableAccounts[0].account_id);
    }
  }, [accountId, usableAccounts]);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const next = await getWorkflowCacheStatus(workflow.id, accountId || null);
      setStatus(next);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setLoading(false);
    }
  }, [workflow.id, accountId]);

  useEffect(() => {
    void load();
  }, [load]);

  async function triggerPrep() {
    if (submitting) return;
    if (!projectId) {
      setError('请先在顶部选择一个项目，再启动 CPU 缓存预热。');
      return;
    }
    setSubmitting(true);
    setError('');
    setNotice('');
    try {
      if (!prepKeyRef.current) prepKeyRef.current = `prep-ui-${workflow.id}-${keyId()}`;
      const result = await prepareWorkflowCache(
        workflow.id,
        {
          project_id: projectId,
          confirmed: true,
          ...(accountId ? { account_id: accountId } : {}),
        },
        prepKeyRef.current,
      );
      prepKeyRef.current = '';
      setCreatedJobId(result.id);
      setNotice('已创建低成本 CPU 缓存预热任务（仅补齐缺失文件，已缓存的模型会自动跳过）。');
      await load();
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setSubmitting(false);
    }
  }

  const latestPrep = status?.latest_prep || null;
  const prepActive = Boolean(latestPrep && !terminalStates.has(String(latestPrep.state || '').toLowerCase()));
  const prepFailed = Boolean(latestPrep && ['failed', 'cancelled'].includes(String(latestPrep.state || '').toLowerCase()));
  const missingCount = status ? Math.max(0, status.total_count - status.cached_count) : 0;
  const missingBytes = status ? Math.max(0, status.total_bytes - status.cached_bytes) : 0;

  if (compact && !expanded) {
    return status?.available && missingCount > 0
      ? <button type="button" className="pill" onClick={() => setExpanded(true)}>Drive 缓存缺少 {missingCount} 项</button>
      : null;
  }

  return (
    <div className={styles.cachePanel} role="region" aria-label="Google Drive 模型缓存状态">
      {compact && <button type="button" className="button ghost small" onClick={() => setExpanded(false)}>收起缓存</button>}
      <div className={styles.cacheHeader}>
        <div className={styles.cacheTitleGroup}>
          <strong><HardDrive size={15} strokeWidth={1.8} aria-hidden />Google Drive 内网缓存状态</strong>
          {status && (
            <span className={`pill ${status.all_cached && status.env_portable ? 'solid' : ''}`}>
              {!status.available
                ? '未连接'
                : status.all_cached && status.env_portable
                  ? `完整就绪 (${status.cached_count}/${status.total_count})`
                  : status.all_cached
                    ? `权重已齐 · 环境待升级`
                    : `已缓存 ${status.cached_count}/${status.total_count}`}
            </span>
          )}
        </div>
        <div className={styles.versionActions}>
          <button type="button" className="button secondary small" disabled={loading} onClick={() => void load()}>
            <RefreshCw size={13} aria-hidden className={loading ? styles.spin : undefined} />
            {loading ? '检查中…' : '刷新检查'}
          </button>
          {onClose && (
            <button type="button" className="button ghost small" onClick={onClose}>收起</button>
          )}
        </div>
      </div>

      {usableAccounts.length > 1 && (
        <label className="field">
          <span>检查与预热使用的 Google 账号</span>
          <select value={accountId} onChange={(e) => setAccountId(e.target.value)}>
            {usableAccounts.map((acct) => (
              <option key={acct.account_id} value={acct.account_id}>
                {acct.alias || acct.account_id}
              </option>
            ))}
          </select>
        </label>
      )}

      {error && <p className="status error small" role="alert">{error}</p>}
      {notice && (
        <div className={styles.cacheNotice} role="status">
          <span className="small">{notice}</span>
          {createdJobId && onOpenJob && (
            <button type="button" className="button secondary small" onClick={() => onOpenJob(createdJobId, projectId)}>
              查看预热进度
            </button>
          )}
        </div>
      )}

      {status && !status.available && status.reason && (
        <p className="muted small">{status.reason}</p>
      )}

      {status && status.available && (
        <>
          <div className={styles.cacheSummaryRow}>
            <span>权重覆盖：<b>{status.cached_count}/{status.total_count}</b>（{formatBytes(status.cached_bytes ?? 0)} / {formatBytes(status.total_bytes ?? 0)}）</span>
            <span>
              环境快照：
              <b>
                {status.env_portable
                  ? '通用快照已就绪（CPU / GPU 互通）'
                  : status.env_cached
                    ? '仅旧版快照（建议重建为跨机型通用快照）'
                    : '未构建'}
              </b>
            </span>
          </div>

          {latestPrep && (
            <div className={styles.cachePrepBanner} data-state={prepFailed ? 'failed' : prepActive ? 'active' : 'done'}>
              <span className="small">
                {prepFailed ? (
                  <>
                    <AlertTriangle size={13} aria-hidden /> 最近一次 CPU 预热失败（{latestPrep.error_message || latestPrep.error_code || jobStateLabel(latestPrep.state)}）。点击下方按钮可断点补齐剩余文件，已入库文件自动跳过。
                  </>
                ) : prepActive ? (
                  <>CPU 缓存预热任务正在进行中（{jobStateLabel(latestPrep.state)}），完成后后续 GPU 运行将直连 Drive 内网并发恢复。</>
                ) : (
                  <>最近一次 CPU 预热已完成（{jobStateLabel(latestPrep.state)}）。</>
                )}
              </span>
              {onOpenJob && (
                <button type="button" className="button secondary small" onClick={() => onOpenJob(latestPrep.id, projectId)}>
                  查看任务
                </button>
              )}
            </div>
          )}

          {status.items.length > 0 && (
            <ul className={styles.cacheList}>
              {status.items.map((item) => (
                <li key={item.target} className={styles.cacheRow}>
                  <span className={styles.cacheFile}>
                    <strong title={item.target}>{item.filename}</strong>
                    <small className="muted">{item.target}{item.size ? ` · ${formatBytes(item.size)}` : ''}</small>
                  </span>
                  <span className={item.cached ? styles.cacheOk : styles.cacheMiss}>
                    {item.cached ? <><Check size={13} aria-hidden />Drive 已缓存</> : '未缓存'}
                  </span>
                </li>
              ))}
            </ul>
          )}

          {status.can_prepare && (
            <div className={styles.cacheActions}>
              <button
                type="button"
                className="button secondary small"
                disabled={submitting || prepActive}
                onClick={() => void triggerPrep()}
              >
                <CloudDownload size={14} aria-hidden />
                {submitting
                  ? '正在提交 CPU 预热…'
                  : prepActive
                    ? '预热任务进行中…'
                    : missingCount > 0
                      ? `CPU 补齐剩余 ${missingCount} 个文件（${formatBytes(missingBytes)}）`
                      : !status.env_portable
                        ? 'CPU 构建通用环境快照（加速冷启动）'
                        : '重新校验并补齐缓存'}
              </button>
              <span className="muted small">使用廉价 CPU 容器预热（约 0.07 CU/h），不占 GPU；后续开机走 6 并发分片直拉本地 SSD。</span>
            </div>
          )}
        </>
      )}
    </div>
  );
}
