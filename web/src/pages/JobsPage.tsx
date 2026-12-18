import { AudioPlayButton } from '../components/AudioTrackCard';
import { workflowCategory } from '../lib/workflow-copy';
import { JobCancelButton, waitingStates } from '../components/JobCancelButton';
import { useDialogDismiss } from '../components/ui';
import { useState, useMemo, useEffect, useId, useRef } from 'react';
import { Zap, Search, RefreshCw, Image as ImageIcon, Music, Film, Loader, ChevronDown, ChevronRight, Check, Square, RotateCcw, Archive, ArchiveRestore } from 'lucide-react';
import { describeJob, sourceId } from '../lib/gallery';
import { errorSummary } from '../lib/job-detail-copy';
import { LazyVideoTile } from './GalleryPage';
import { apiMessage, assetUrl, type GalleryAsset, type GpuWorkflow, type GpuJob } from '../lib/gpu-api';
import styles from '../gpu.module.css';
import { formatDateTime, jobSize, progressPercent, readableState, terminalStates } from '../lib/ui-helpers';
import { jobStageLabel, jobStateLabel } from '../lib/job-stage-rows';
import { canRetainJobInstance, gpuLabel } from '../lib/gpu-label';

const RUNNING = ['preparing', 'loading', 'running', 'uploading', 'cleaning_up', 'cleanup_pending'];
const DONE = ['completed', 'succeeded'];
const FAILED = ['failed', 'failed_final', 'blocked'];

const PRIMARY_FILTERS = ['all', 'running', 'completed', 'failed'];
const deletableStates = new Set(['completed', 'failed', 'cancelled']);
const MAX_DELETE_JOBS = 200;
export const canDeleteJob = (job: GpuJob) => deletableStates.has(job.state || '');

export type JobDeletion = {
  ids: string[];
  projectId: string;
  outputCount: number;
  archivedCount?: number;
  protectedCount?: number;
};

function linkedOutputs(ids: string[], projectId: string, gallery: GalleryAsset[]) {
  const sources = new Set(ids);
  return gallery.filter(asset => {
    // Explicitly null sources are uploads. Only legacy records omit the field.
    const source = 'source_job_id' in asset ? asset.source_job_id : asset.gpu_job_id;
    return asset.project_id === projectId && source && sources.has(source);
  });
}

export function jobDeletion(jobs: GpuJob[], gallery: GalleryAsset[], galleryProjectId?: string): JobDeletion {
  const projectId = jobs[0].project_id;
  const ids = jobs.map(job => job.id);
  const outputs = new Set(linkedOutputs(ids, projectId, gallery).map(asset => asset.id));
  // Job snapshots can outlive individually deleted assets. Trust a current gallery
  // and use the recorded output IDs while it loads or for cross-project history.
  if (!galleryProjectId || galleryProjectId !== projectId) {
    for (const job of jobs) for (const id of job.output_asset_ids || []) outputs.add(id);
  }
  return { ids, projectId, outputCount: outputs.size };
}

export function DeleteJobsDialog({ target, gallery, galleryProjectId, onClose, onConfirm }: {
  target: JobDeletion;
  gallery: GalleryAsset[];
  galleryProjectId?: string;
  onClose: () => void;
  onConfirm: (deleteOutputs: boolean) => Promise<void>;
}) {
  const [checkedCount, setCheckedCount] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(false);
  const close = () => { if (!pending.current) onClose(); };
  const dismiss = useDialogDismiss(true, busy, close);
  useEffect(() => {
    setCheckedCount(0);
    setError('');
  }, [target]);
  const batch = target.archivedCount !== undefined;
  const title = batch ? `永久删除 ${target.ids.length} 条已归档任务` : '永久删除任务';
  const protectedCount = target.protectedCount ?? 0;
  const eligibleCount = (target.archivedCount ?? 0) - protectedCount;
  const outputCount = useMemo(() => {
    const count = linkedOutputs(target.ids, target.projectId, gallery).length;
    return galleryProjectId && galleryProjectId === target.projectId ? count : Math.max(target.outputCount, count);
  }, [gallery, galleryProjectId, target]);
  const deleteOutputs = outputCount > 0 && checkedCount === outputCount;

  async function submit() {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      await onConfirm(deleteOutputs);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  return <div className={styles.dialogBackdrop} role="presentation" onClick={dismiss}>
    <section className={`${styles.dialog} ${styles.deleteDialog}`} role="dialog" aria-modal="true" aria-label={title}>
      <h2>{title}</h2>
      <p className="muted small">{target.archivedCount === undefined
        ? `任务编号 · ${target.ids[0].slice(0, 8)}`
        : eligibleCount > target.ids.length
          ? `共 ${eligibleCount} 条可删，每次最多删除 ${MAX_DELETE_JOBS} 条。本次将删除最早的 ${target.ids.length} 条可删任务。`
          : '包含当前项目中所有可删除的已归档任务，包括搜索结果以外的任务。'}</p>
      {protectedCount > 0 && <p className="muted small">
        {`另有 ${protectedCount} 条受保护归档任务（如仍关联实例或工作流试跑记录）将保留，本次仅删除 ${target.ids.length} 条可删记录。`}
      </p>}
      <p>将永久删除任务记录与运行日志，此操作不可撤销。已统计的 CU 用量记录不会受影响。</p>
      {outputCount > 0 && <label className={styles.deleteOutputs}>
        <input type="checkbox" checked={deleteOutputs} disabled={busy}
          onChange={event => setCheckedCount(event.target.checked ? outputCount : 0)} />
        <span>{batch ? '同时删除关联生成的' : '同时删除该任务生成的'} {outputCount} 件作品
          <small>仅删除本站记录与本地缓存，不会删除你上传的参考素材或 Google Drive 文件。</small>
        </span>
      </label>}
      {error && <p className="status error" role="alert">{error}</p>}
      <div className="actions">
        <button autoFocus className="button secondary" type="button" disabled={busy} onClick={close}>取消</button>
        <button className="button danger" type="button" disabled={busy} onClick={() => void submit()}>
          {busy ? '删除中…' : deleteOutputs ? `删除任务和 ${outputCount} 件作品` : '删除任务'}
        </button>
      </div>
    </section>
  </div>;
}

function jobCategory(job: GpuJob, workflows: GpuWorkflow[]) {
  return workflowCategory(workflows.find(w => w.workflow_key === job.workflow_key
    && String(w.workflow_version) === String(job.workflow_version)) ?? { workflow_key: job.workflow_key || '' });
}

export function indexOutputs(assets: GalleryAsset[], workflows: GpuWorkflow[] = []) {
  const byJob = new Map<string, GalleryAsset>();
  const byId = new Map(assets.map(asset => [asset.id, asset]));
  for (const asset of assets) {
    const id = sourceId(asset);
    if (id && !byJob.has(id)) byJob.set(id, asset);
  }
  return (job: GpuJob): GalleryAsset | undefined => {
    const id = job.output_asset_ids?.[0];
    const asset = byId.get(id || '') || byJob.get(job.id);
    if (asset || !id) return asset;
    // The gallery may still be refreshing when a job finishes.
    return { id, project_id: job.project_id, source_job_id: job.id, preview_pending: true,
      mime: { image: 'image/png', video: 'video/mp4', audio: 'audio/mpeg' }[jobCategory(job, workflows)] };
  };
}

export function JobCover({ asset, onOpen }: { asset: GalleryAsset; onOpen: () => void }) {
  if (asset.mime.startsWith('audio/')) return <div className={styles.jobThumb}>
    <AudioPlayButton asset={asset} className={styles.playMusic} />
    <button type="button" className={styles.openMusic} onClick={onOpen} aria-label="打开作品"><Music size={14} /></button>
  </div>;
  const video = asset.mime.startsWith('video/');
  const archived = asset.storage_location === 'drive_only' || asset.local_cached === false;
  return <button type="button" className={styles.jobThumb} onClick={onOpen} aria-label="打开作品">
    {asset.preview_pending && !video ? <ImageIcon size={20} /> : video ? archived || asset.preview_pending
      ? <span>{archived ? <>云盘归档<br /></> : null}点击播放</span>
      : <LazyVideoTile src={assetUrl(asset) + '#t=0.1'} ariaLabel="视频封面" />
      : <img src={assetUrl(asset, true)} alt="" loading="lazy" />}
  </button>;
}

export function TasksPanel({
  isAdmin = false, workflows = [], gallery = [], galleryProjectId, onOpen, onRandom, submitting, onDelete,
  jobs, error, refreshing, onRefresh, onCancel, onRetry, onDetail, onRetain, onCancelRetain, onInstance, onArchive, onRelease,
}: {
  isAdmin?: boolean;
  workflows?: GpuWorkflow[];
  gallery?: GalleryAsset[];
  galleryProjectId?: string;
  onOpen?: (asset: GalleryAsset) => void;
  onRandom?: (job: GpuJob) => void;
  submitting?: boolean;
  onDelete?: (target: JobDeletion) => void;
  jobs: GpuJob[];
  error: string;
  refreshing: boolean;
  onRefresh: () => void;
  onCancel: (id: string) => void;
  onRetry: (id: string) => void;
  onDetail: (job: GpuJob) => void;
  onRetain?: (job: GpuJob) => void;
  onCancelRetain?: (job: GpuJob) => void;
  onInstance?: (job: GpuJob) => void;
  onArchive?: (job: GpuJob, archived: boolean) => Promise<unknown>;
  onRelease?: (job: GpuJob) => Promise<unknown>;
}) {
  const [filter, setFilter] = useState('all');
  const [statusMenuOpen, setStatusMenuOpen] = useState(false);
  const statusMenuId = useId();
  const statusFilterRef = useRef<HTMLDivElement>(null);
  const statusTriggerRef = useRef<HTMLButtonElement>(null);
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(30);
  const [busy, setBusy] = useState('');
  const [actionError, setActionError] = useState('');
  const [status, setStatus] = useState('');
  const [releaseTarget, setReleaseTarget] = useState<GpuJob | null>(null);

  const closeRelease = () => {
    setReleaseTarget(null);
    setActionError('');
  };
  const dismissRelease = useDialogDismiss(Boolean(releaseTarget), Boolean(busy), closeRelease);

  const stateOf = (job: GpuJob) => String(job.state || 'queued').toLowerCase();
  const isActive = (job: GpuJob) => !terminalStates.has(stateOf(job));
  const uniqueJobs = useMemo(() => {
    const seen = new Set<string>();
    return jobs.filter((job, index) => {
      const key = String(job.id || job.job_id || `job-${index}`);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }, [jobs]);

  const [repeatId, setRepeatId] = useState('');
  const deletableArchived = useMemo(() => {
    const evidence = new Set(workflows.filter(w => w.smoke_test_passed && w.smoke_test_kind === 'real')
      .map(w => w.smoke_job_id));
    return uniqueJobs.filter(job => {
      if (!job.archived_at || !canDeleteJob(job) || job.deletion_blocked || evidence.has(job.id)) return false;
      if (job.workflow_smoke && job.smoke_accepted) return false;
      return job.runtime_deleted || job.instance_state === 'deleted' || !(job.instance_id || job.instance_state);
    });
  }, [uniqueJobs, workflows]);
  const output = useMemo(() => indexOutputs(gallery, workflows), [gallery, workflows]);
  const descriptions = useMemo(() => new Map(uniqueJobs.map(job => [job.id, describeJob(job, workflows)])), [uniqueJobs, workflows]);
  const counts = useMemo(() => ({
    all: uniqueJobs.filter((job) => !job.archived_at).length,
    running: uniqueJobs.filter((job) => !job.archived_at && isActive(job)).length,
    completed: uniqueJobs.filter((job) => !job.archived_at && DONE.includes(stateOf(job))).length,
    failed: uniqueJobs.filter(job => !job.archived_at && FAILED.includes(stateOf(job))).length,
    archived: uniqueJobs.filter((job) => job.archived_at).length,
  }), [uniqueJobs]);

  const usesExtraFilter = !PRIMARY_FILTERS.includes(filter);
  const extraStates = new Set(uniqueJobs.filter((job) => !job.archived_at).map(stateOf));
  if (usesExtraFilter) extraStates.add(filter);
  const statusOptions = [
    { value: 'archived', label: `已归档 ${counts.archived}` },
    ...Array.from(extraStates)
      .filter((state) => state !== 'archived' && !PRIMARY_FILTERS.includes(state))
      .map((state) => ({ value: state, label: jobStateLabel(state) })),
  ];
  const selectedStatus = statusOptions.find((option) => option.value === filter);

  useEffect(() => {
    if (!statusMenuOpen) return;
    const dismissOutside = (event: PointerEvent) => {
      if (!statusFilterRef.current?.contains(event.target as Node)) setStatusMenuOpen(false);
    };
    document.addEventListener('pointerdown', dismissOutside, true);
    return () => document.removeEventListener('pointerdown', dismissOutside, true);
  }, [statusMenuOpen]);

  const filtered = uniqueJobs.filter((job) => {
    const s = stateOf(job);
    if (Boolean(job.archived_at) !== (filter === 'archived')) return false;
    if (filter === 'running' && !isActive(job)) return false;
    if (filter === 'completed' && !DONE.includes(s)) return false;
    if (usesExtraFilter && filter !== 'archived' && s !== filter) return false;
    if (filter === 'failed' && !FAILED.includes(s)) return false;
    const info = descriptions.get(job.id);
    return [job.workflow_key, job.id, job.job_id, info?.title, info?.prompt]
      .some(text => text?.toLowerCase().includes(query.trim().toLowerCase()));
  });

  const chip = (value: string, label: string) => (
    <button type="button" className={styles.chip} data-active={filter === value} aria-pressed={filter === value} onClick={() => setFilter(value)}>{label}</button>
  );

  function closeStatusMenu() {
    setStatusMenuOpen(false);
    statusTriggerRef.current?.focus();
  }

  async function archive(job: GpuJob) {
    if (!onArchive || busy) return;
    setBusy(job.id); setActionError(''); setStatus('');
    try {
      await onArchive(job, !job.archived_at);
      setStatus(job.archived_at ? '任务已恢复到任务列表。' : '任务已归档，可在“已归档”中查看和恢复。');
    } catch (cause) {
      setActionError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  async function release() {
    if (!releaseTarget || !onRelease || busy) return;
    setBusy(releaseTarget.id); setActionError(''); setStatus('');
    try {
      await onRelease(releaseTarget);
      setReleaseTarget(null);
      setStatus('已提交实例释放请求，远端状态由服务端持续核查。');
    } catch (cause) {
      setActionError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  return (
    <div className={styles.stack}>
      <div className={styles.pageTitle}>
        <h2><Zap size={20} strokeWidth={1.6} aria-hidden />任务队列</h2>
        <button className="button secondary small" type="button" onClick={onRefresh}>
          <RefreshCw size={14} strokeWidth={1.8} aria-hidden className={refreshing ? styles.spin : undefined} />{refreshing ? '刷新中' : '刷新'}
        </button>
      </div>

      {error && <p className="status error" role="alert">{error}</p>}
      {actionError && !releaseTarget && <p className="status error" role="alert">{actionError}</p>}
      {status && <p className="status" role="status">{status}</p>}

      <div className={styles.browseToolbar}>
      <label className={styles.searchBox}>
        <Search size={17} strokeWidth={1.6} aria-hidden />
        <input aria-label="搜索任务" placeholder="搜索工作流、提示词或任务编号" value={query} onChange={(e) => { setQuery(e.target.value); setLimit(30); }} />
      </label>

      <div className={styles.filterBar}>
        <div className={styles.chipRow}>
          {chip('all', `全部 ${counts.all}`)}
          {chip('running', `进行中 ${counts.running}`)}
          {chip('completed', `已完成 ${counts.completed}`)}
          {chip('failed', `失败 ${counts.failed}`)}
        </div>
        <div className={styles.statusFilter} ref={statusFilterRef}
          onBlur={(event) => {
            if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setStatusMenuOpen(false);
          }}
          onKeyDown={(event) => {
            if (statusMenuOpen && event.key === 'Escape') {
              event.stopPropagation();
              closeStatusMenu();
            }
          }}
        >
          <button type="button" className={styles.chip} ref={statusTriggerRef}
            data-active={usesExtraFilter} aria-expanded={statusMenuOpen} aria-controls={statusMenuId}
            onClick={() => setStatusMenuOpen((open) => !open)}
          >
            {selectedStatus?.label ?? '更多状态'}
            <ChevronDown size={14} aria-hidden />
          </button>
          <div id={statusMenuId} role="group" aria-label="按状态筛选" className={styles.statusMenu} hidden={!statusMenuOpen}>
            {statusOptions.map(({ value, label }) => (
              <button key={value} type="button" className={styles.statusOption} aria-pressed={filter === value}
                onClick={() => { setFilter(value); setLimit(30); closeStatusMenu(); }}
              >
                <span>{label}</span>
                {filter === value && <Check size={15} aria-hidden />}
              </button>
            ))}
          </div>
        </div>
      </div>
      </div>

      {filter === 'archived' && counts.archived > 0 && onDelete && <>
        <button type="button" className={`button danger small ${styles.clearArchived}`}
          disabled={Boolean(busy) || submitting || deletableArchived.length === 0}
          onClick={() => onDelete({
            ...jobDeletion(deletableArchived.slice(-MAX_DELETE_JOBS), gallery, galleryProjectId),
            archivedCount: counts.archived,
            protectedCount: counts.archived - deletableArchived.length,
          })}>{`清空已归档（${counts.archived}）`}</button>
        {!deletableArchived.length && <p role="status" className="muted small">
          {`${counts.archived} 条受保护归档任务将保留，请检查关联实例或工作流试跑记录。`}
        </p>}
      </>}

      {counts.running > 0 && filter !== 'running' && (
        <button type="button" className={styles.banner} onClick={() => setFilter('running')}>
          <Loader size={16} strokeWidth={1.6} aria-hidden className={styles.spin} />
          <span><strong>{counts.running} 个任务</strong>正在排队或运行</span>
          <ChevronRight size={16} strokeWidth={1.6} aria-hidden />
        </button>
      )}

      {filtered.length ? (
        <div className={styles.jobList}>
          {filtered.slice(0, limit).map((job, index) => {
            const jobKey = String(job.id || job.job_id || `job-${index}`);
            const s = stateOf(job);
            const pct = progressPercent(job.progress);
            const done = DONE.includes(s);
            const running = RUNNING.includes(s);
            const failed = FAILED.includes(s);
            const canAdjustTimeout = job.provider === 'colab' && job.error_code === 'gpu_timeout'
              && !job.prep && Boolean(job.resolved_params || job.params);
            const waiting = waitingStates.has(s);
            const awaitingPrep = s === 'waiting_for_capacity' && job.awaiting_prep === true;
            const info = descriptions.get(job.id)!;
            const asset = done ? output(job) : undefined;
            const category = info.category;
            const audio = asset ? asset.mime.startsWith('audio/') : category === 'audio';
            const video = asset ? asset.mime.startsWith('video/') : category === 'video';
            const size = jobSize(job);
            const err = job.error_message || job.error;
            const instanceId = String(job.instance_id || '');
            const sharedReadOnly = job.shared_instance && !isAdmin;
            const accountSnapshot = sharedReadOnly ? '' : String(job.account_alias_snapshot || job.account_id || '');
            const machineInfo = [
              accountSnapshot,
              String(job.instance_label || instanceId.slice(0, 8)),
              awaitingPrep ? 'CPU 准备缓存' : gpuLabel(job),
              instanceId ? readableState(String(job.instance_state || '未知')) : awaitingPrep ? '缓存完成后申请 GPU' : terminalStates.has(s) ? '未分配机器' : '等待分配机器',
            ].filter(Boolean).map((part, i) => <span key={i}>{part}</span>);
            const liveInstance = !job.shared_instance && canRetainJobInstance(job);
            const retained = liveInstance && (
              job.instance_state === 'retained_idle'
              || job.retention_mode === 'retain'
              || job.retention_mode === 'smart'
              || Boolean(job.retained_until)
            );
            const retainedCutoff = job.retained_until || job.idle_deadline_at;
            const retainedTitle = retainedCutoff
              ? `已保留至 ${formatDateTime(String(retainedCutoff))}，点击取消保留`
              : (!terminalStates.has(s)
                ? '已开启保留，点击取消保留（当前任务跑完后自动释放机器）'
                : '已开启保留，点击取消保留并释放空闲机器');

            return (
              <article className={styles.jobCard} key={jobKey}>
                <div className={styles.jobTop}>
                  {asset ? <JobCover asset={asset} onOpen={() => onOpen?.(asset)} /> : <div className={styles.jobThumb}>
                    {audio ? <Music size={22} /> : video ? <Film size={22} strokeWidth={1.4} aria-hidden /> : <ImageIcon size={22} strokeWidth={1.4} aria-hidden />}
                  </div>}
                  <div className={styles.jobInfo}>
                    <div className={styles.jobTitleRow}>
                      <strong title={job.workflow_key || job.id}>{info.title}</strong>
                      <span className={`pill ${done ? 'solid' : failed ? 'danger' : ''}`}>{jobStateLabel(job.state, job)}</span>
                    </div>
                    {info.prompt && <p className={styles.jobPrompt} title={info.prompt}>{info.prompt}</p>}
                    <p className="muted small">
                      {[formatDateTime(job.created_at), audio ? '音乐' : video ? '视频' : '图片', size, job.provider === 'mock' ? '模拟' : job.provider === 'colab' ? 'Colab' : ''].filter(Boolean).join(' · ')}
                    </p>
                    {job.shared_instance && <span className="pill">{job.queue_state === 'waiting_shared_instance' && waiting ? '共享热机排队中' : '运行于共享热机'}</span>}
                    {instanceId && !sharedReadOnly ? <button type="button" className={`${styles.linkButton} ${styles.jobMachine}`} onClick={() => onInstance?.(job)}>{machineInfo}</button>
                      : <p className={styles.jobMachine}>{machineInfo}</p>}
                  </div>
                </div>

                {(running || waiting) && (
                  <div className={styles.progressBlock}>
                    <div className={styles.progressText}>
                      <span>{job.queue_state === 'waiting_shared_instance' ? '等待共享热机接力' : awaitingPrep ? '等待 CPU 缓存准备完成' : running ? (job.stage ? jobStageLabel(job.stage) : pct !== null ? `生成中 ${pct}%` : '生成中…') : (job.queue_message || '排队等待中')}</span>
                    </div>
                    <div className={styles.progress} data-indeterminate={pct === null}><span style={pct !== null ? { width: `${pct}%` } : undefined} /></div>
                  </div>
                )}

                {err && <div className={`status error ${styles.jobError}`} role="alert">
                  <span>{errorSummary(err)}</span>
                  <button className={styles.linkButton} type="button" onClick={() => onDetail(job)}>点详情看完整日志</button>
                </div>}

                <div className={styles.cardActions}>
                  {asset && <button data-slot="open" className="button small" type="button" onClick={() => onOpen?.(asset)}>查看作品</button>}
                  {done && !job.prep && !job.workflow_smoke && <button data-slot="again" className="button secondary small" type="button"
                    aria-expanded={repeatId === job.id} onClick={() => setRepeatId(repeatId === job.id ? '' : job.id)}>再来一次</button>}
                  <button className="button secondary small" data-slot="detail" type="button" onClick={() => onDetail(job)}>详情</button>
                  {liveInstance && !retained && onRetain && <button className="button secondary small" type="button" onClick={() => onRetain(job)}>保留这台机器</button>}
                  {retained && (onCancelRetain || onRetain) && (
                    <button
                      className={`button secondary small ${styles.retainedBtn}`}
                      type="button"
                      title={retainedTitle}
                      onClick={() => (onCancelRetain ? onCancelRetain(job) : onRetain?.(job))}
                    >
                      <Check size={13} strokeWidth={2} aria-hidden />
                      已保留 · 取消保留
                    </button>
                  )}
                  {!terminalStates.has(s) ? (
                    <JobCancelButton job={job} onCancel={onCancel} />
                  ) : !done && (!job.prep || failed) ? (
                    <button data-slot="retry" className="button secondary small" type="button" disabled={Boolean(busy)} onClick={() => onRetry(job.id)}>
                      <RotateCcw size={13} strokeWidth={1.8} aria-hidden />{job.prep ? '重试预热' : canAdjustTimeout ? '调整参数' : '重试'}
                    </button>
                  ) : null}
                  {terminalStates.has(s) && onArchive && <button data-slot="archive" className="button secondary small" type="button" disabled={Boolean(busy)} onClick={() => void archive(job)}>
                    {job.archived_at ? <ArchiveRestore size={13} aria-hidden /> : <Archive size={13} aria-hidden />}{job.archived_at ? '恢复到列表' : '归档'}
                  </button>}
                  {canDeleteJob(job) && onDelete && <button data-slot="delete" className="button danger small"
                    type="button" disabled={Boolean(busy) || submitting} onClick={() => onDelete(jobDeletion([job], gallery, galleryProjectId))}>删除</button>}
                  {!job.shared_instance && terminalStates.has(s) && instanceId && !job.runtime_deleted && job.instance_state !== 'deleted' && onRelease && <button
                    className="button danger small" type="button" disabled={Boolean(busy) || job.instance_state === 'releasing'}
                    onClick={() => { setActionError(''); setReleaseTarget(job); }}
                  ><Square size={13} aria-hidden />{job.instance_state === 'releasing' ? '释放中' : '释放关联实例'}</button>}
                </div>
                {repeatId === job.id && done && <div className={styles.repeatActions}>
                  <span className="muted small">沿用本次参数，提交新任务</span>
                  {info.seed && <button className="button small" type="button" disabled={submitting} onClick={() => { setRepeatId(''); onRandom?.(job); }}>
                    {audio ? '换随机种子再生成一首' : video ? '换随机种子再生成视频' : '换随机种子再来一张'}
                  </button>}
                  <button className="button secondary small" type="button" disabled={submitting} onClick={() => { setRepeatId(''); onRetry(job.id); }}>
                    {info.seed ? '复现同种子' : '按原参数生成'}
                  </button>
                </div>}
              </article>
            );
          })}
        </div>
      ) : (
        <div className="empty">
          <strong>{filter === 'archived' ? '没有已归档任务' : uniqueJobs.length ? '当前筛选没有任务' : '还没有任务'}</strong>
          <span>{filter === 'archived' ? '已结束任务归档后会显示在这里。' : counts.archived > 0 ? '在状态菜单中选择“已归档”查看历史任务。' : '在「创作」里点「立即生成」，任务会出现在这里。'}</span>
        </div>
      )}

      {filtered.length > limit && (
        <button className="button secondary block" type="button" onClick={() => setLimit(limit + 30)}>加载更多任务</button>
      )}
      {releaseTarget && <div className={styles.dialogBackdrop} role="presentation" onClick={dismissRelease}>
        <section className={styles.dialog} role="dialog" aria-modal="true" aria-label="确认释放关联实例">
          <h2>释放关联实例？</h2>
          <p>实例 {String(releaseTarget.instance_label || releaseTarget.instance_id)} 释放后，该机器上正在运行的任务会停止。服务端会核查远端状态，确认释放后更新记录。</p>
          {actionError && <p className="status error" role="alert">{actionError}</p>}
          <div className="actions">
            <button className="button secondary" type="button" disabled={Boolean(busy)} onClick={closeRelease}>取消</button>
            <button className="button danger" type="button" disabled={Boolean(busy)} onClick={() => void release()}>{busy ? '提交中…' : '确认释放'}</button>
          </div>
        </section>
      </div>}
    </div>
  );
}
