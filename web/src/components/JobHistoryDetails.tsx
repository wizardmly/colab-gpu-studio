import { useState } from 'react';
import { localLog } from '../lib/job-detail-copy';
import { formatInstanceTime } from '../lib/instance-time';
import { terminalStates } from '../lib/ui-helpers';
import { timingRows, type TimingDetail } from '../lib/job-history';
import { jobStageLabel, jobStateLabel } from '../lib/job-stage-rows';
import type { GpuJob, RuntimeLogSnapshot } from '../lib/gpu-api';
import styles from '../gpu.module.css';

export interface JobHistoryDetailRecord {
  state?: string;
  stage?: string | null;
  timings?: Record<string, number>;
  timing_details?: Record<string, TimingDetail>;
  logs?: Array<{ id?: string; state?: string; created_at?: string; message?: string }>;
  events?: Array<{ id?: string; state?: string; created_at?: string; message?: string }>;
  prep?: boolean;
  awaiting_prep?: boolean;
  cache_prep?: GpuJob;
  runtime_logs?: RuntimeLogSnapshot;
  poll_retry_count?: number;
  mcp_rate_limited?: boolean;
  poll_retry_at?: number;
  poll_last_error?: string | null;
}

export function JobHistoryDetails({ job, live = false, onOpenJob }: { job: JobHistoryDetailRecord; live?: boolean; onOpenJob?: (jobId: string) => void }) {
  const rows = timingRows(job);
  const logs = job.logs || job.events || [];
  const awaitingPrep = job.state === 'waiting_for_capacity' && job.awaiting_prep === true;
  const cachePrep = awaitingPrep ? job.cache_prep : undefined;
  const logJob = cachePrep || job;
  const runtimeLogs = logJob.runtime_logs;
  const active = !terminalStates.has(String(job.state)) && (live || !!job.state);
  const runtimeLive = active && !terminalStates.has(String(logJob.state));
  const [selected, setSelected] = useState<'worker' | 'comfyui'>();
  const tab = selected || (!runtimeLogs?.worker && runtimeLogs?.comfyui ? 'comfyui' : 'worker');
  const expanded = active || ['failed', 'failed_final', 'blocked'].includes(String(job.state));
  const collectedAt = runtimeLogs?.collected_at ? new Date(runtimeLogs.collected_at * 1000).toLocaleString() : null;
  const retryAt = logJob.poll_retry_at ? new Date(logJob.poll_retry_at * 1000).toLocaleTimeString() : null;
  return (
    <>
      {runtimeLive && job.stage && <p className="muted small">当前阶段：{jobStageLabel(job.stage)}</p>}
      <details className="foldable" open={expanded}>
        <summary>{awaitingPrep || logJob.prep ? '缓存准备运行日志' : '模型与 ComfyUI 运行日志'}</summary>
        <div className="foldContent" aria-label="运行时日志">
          {cachePrep && <>
            <p className="muted small">CPU 缓存任务 {cachePrep.id.slice(0, 8)} · {jobStateLabel(cachePrep.state)}{cachePrep.stage ? ` · ${jobStageLabel(cachePrep.stage)}` : ''}</p>
            {cachePrep.error_message && <p className="status error" role="status">{localLog(cachePrep.error_message)}</p>}
            {onOpenJob && <button className="button secondary small" type="button" onClick={() => onOpenJob(cachePrep.id)}>打开 CPU 缓存任务</button>}
          </>}
          <p className="muted small">
            {collectedAt ? `最近读取 ${collectedAt}` : active ? '等待运行时日志回传' : '尚无运行日志记录'}
          </p>
          {runtimeLive && logJob.mcp_rate_limited ? (
            <p className="status" role="status">Colab 请求限流{retryAt ? `，${retryAt} 后再试` : '，正在等待重试'}</p>
          ) : logJob.poll_last_error && (
            <p className="status error" role="status">{runtimeLive ? `状态查询正在重试（${logJob.poll_retry_count || 0}/5）` : '最近状态查询错误'} · {localLog(logJob.poll_last_error)}</p>
          )}
          <div className={styles.chipRow} role="group" aria-label="选择日志">
            {(['worker', 'comfyui'] as const).map(key => (
              <button key={key} type="button" className={styles.chip} aria-pressed={tab === key}
                data-active={tab === key} onClick={() => setSelected(key)}>{key === 'worker' ? '模型与环境' : 'ComfyUI'}</button>
            ))}
          </div>
          {(runtimeLogs?.worker || runtimeLogs?.comfyui) && <pre key={tab} className={styles.diagnostics} tabIndex={0}
            aria-label={tab === 'worker' ? '模型与环境日志' : 'ComfyUI 日志'}>{localLog(runtimeLogs[tab] || '暂无日志', runtimeLogs.collected_at)}</pre>}
          {!runtimeLogs?.worker && !runtimeLogs?.comfyui && <p className="muted small">{awaitingPrep && !cachePrep ? '关联的 CPU 缓存任务记录暂不可用，请稍后刷新。' : logJob.prep ? '模型下载、缓存上传和环境安装输出会显示在这里。' : '模型准备及 ComfyUI 输出会显示在这里。'}</p>}
          {collectedAt && <p className="muted small">显示各日志文件的最近内容，连接中断期间保留上次读取结果。</p>}
        </div>
      </details>
      {rows.length ? (
        <details className="foldable">
          <summary>各阶段耗时</summary>
          <div className="foldContent">
            <dl className={styles.kv}>
              {rows.map((row) => (
                <div key={row.key} style={{ display: 'contents' }}>
                  <dt>{row.label}</dt>
                  <dd>{row.value} <span className="muted small">· {row.source}</span></dd>
                </div>
              ))}
            </dl>
            <p className="muted small">各阶段独立计时且可能重叠，相加不等于总等待时长。</p>
          </div>
        </details>
      ) : null}
      {logs.length ? (
        <details className="foldable">
          <summary>任务状态事件</summary>
          <div className="foldContent">
            {logs.map((log, index) => (
              <p key={log.id || index} className="muted small">
                {log.created_at ? `${formatInstanceTime(log.created_at)} · ` : ''}{localLog(log.message || '', log.created_at) || (log.state ? jobStateLabel(log.state) : '状态事件')}
              </p>
            ))}
          </div>
        </details>
      ) : null}
    </>
  );
}
