import { useDialogDismiss } from './ui';
import { useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown, RefreshCw, Square, Timer, Wrench } from 'lucide-react';
import { ApiError, apiMessage, getGpuInstance, hideSharedHistory, setInstanceRetention, stopInstance } from '../lib/gpu-api';
import type { GpuInstance } from './AccountDirectory';
import { SharedInstanceModal, type SharedAction, type SharedResources } from './SharedInstanceModal';
import { canManageInstance, instanceQueueable, instanceReusable } from '../lib/instance-submission';
import { bootFailed, bootSummary, keepaliveLabel, releaseConfirmed, sharedGpu, sharedHistory, sharedReason, sharedState, sharingLabels } from '../lib/shared-instance';
import { InstanceWorkbench } from './InstanceWorkbench';
import { formatInstanceTime as formatTime } from '../lib/instance-time';
import { gpuLabel } from '../lib/gpu-label';
import styles from './v020.module.css';

type Filter = 'current' | 'active' | 'retained' | 'history';
type Action = 'retain' | 'unretain' | 'stop';
const historyPageSize = 5;
const historyBatchSize = 500;
type Detail = GpuInstance & {
  jobs?: Array<Record<string, unknown>>;
  events?: Array<Record<string, unknown>>;
};

const emptyMessages: Record<Filter, { title: string; description: string }> = {
  current: { title: '当前没有实例', description: '提交任务后，服务端分配的实例会显示在这里。' },
  active: { title: '当前没有活动实例', description: '分配中、运行中和保留中的实例会显示在这里。' },
  retained: { title: '当前没有保留实例', description: '已保留且可继续使用的机器会显示在这里。' },
  history: { title: '还没有历史实例', description: '实例确认释放后，会保存在这里。' },
};

export interface InstanceCenterProps extends SharedResources {
  instances?: GpuInstance[];
  onContinue?: (instance: GpuInstance) => void;
  onOpenWorkbench?: (instance: GpuInstance) => void;
  onRefresh?: () => void | Promise<void>;
}

let keySequence = 0;
function newIdempotencyKey(prefix: string): string {
  keySequence += 1;
  return `${prefix}-${Date.now().toString(36)}-${keySequence.toString(36)}`;
}

function instanceId(instance: Pick<GpuInstance, 'id' | 'instance_id'>): string {
  return instance.id || instance.instance_id || '';
}

function normalizedInstance(instance: GpuInstance): GpuInstance {
  const id = instanceId(instance);
  return { ...instance, id, instance_id: instance.instance_id || id };
}

function shortId(value?: string | null): string {
  const raw = String(value || '').trim();
  if (!raw) return '—';
  return raw.length > 14 ? `#${raw.slice(0, 8)}` : raw;
}

function label(instance: GpuInstance): string {
  const id = instanceId(instance);
  return instance.instance_label || instance.label || (id ? `实例 ${shortId(id)}` : '未命名实例');
}

function stateLabel(value?: string): string {
  return ({
    requested: '请求中', allocating: '分配中', ready: '就绪', busy: '运行中',
    retained_idle: '保留空闲', releasing: '释放中', deleted: '已释放',
    unknown: '未知', cleanup_pending: '待清理', quarantined: '已隔离',
  } as Record<string, string>)[String(value || '')] || value || '状态未知';
}

function isHistory(instance: GpuInstance): boolean {
  return String(instance.state || '').toLowerCase() === 'deleted';
}

function isActive(instance: GpuInstance): boolean {
  return ['requested', 'allocating', 'ready', 'busy', 'retained_idle', 'releasing'].includes(String(instance.state || '').toLowerCase());
}

function isRetained(instance: GpuInstance): boolean {
  const state = String(instance.state || '').toLowerCase();
  return isActive(instance) && state !== 'releasing' && (
    state === 'retained_idle'
    || instance.retention_mode === 'retain'
    || instance.retention_mode === 'smart'
    || instance.retained_until != null
  );
}

function clampIdleMinutes(value: number): number {
  return Math.max(0, Math.min(30, Math.trunc(value) || 0));
}

export function InstanceCenter({ instances = [], onContinue, onOpenWorkbench, onRefresh, ...resources }: InstanceCenterProps) {
  const isAdmin = resources.isAdmin === true;
  const [modal, setModal] = useState<{ action: SharedAction; instance?: GpuInstance } | null>(null);
  const [highlight, setHighlight] = useState('');
  const shared = instances.filter(item => item.is_shared && !isHistory(item))
    .sort((a, b) => Number(instanceId(b) === highlight) - Number(instanceId(a) === highlight));
  const [historyView, setHistoryView] = useState<'history' | 'review' | null>(null);
  const [historyLimit, setHistoryLimit] = useState(historyPageSize);
  const [hidden, setHidden] = useState(new Set<string>());
  const [dismissIds, setDismissIds] = useState<string[]>([]);
  const [hiding, setHiding] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const closeHistoryDialog = () => { setDismissIds([]); setHistoryError(''); };
  const dismissHistoryBackdrop = useDialogDismiss(isAdmin && dismissIds.length > 0, hiding, closeHistoryDialog);
  const allHistory = isAdmin ? sharedHistory(instances) : [];
  const isHidden = (item: GpuInstance) => item.shared_history_hidden || hidden.has(instanceId(item));
  const history = allHistory.filter(item => !isHidden(item));
  const review = allHistory.filter(item => !releaseConfirmed(item));
  const hasHistory = history.length > 0 || review.length > 0;
  const displayed = historyView === 'review' ? review : history;
  const highlighted = isAdmin && highlight ? instances.find(item => item.is_shared && instanceId(item) === highlight) : null;
  const targetId = modal?.instance && instanceId(modal.instance);
  const target = shared.find(item => instanceId(item) === targetId);
  const [filter, setFilter] = useState<Filter>('current');
  const [selectedId, setSelectedId] = useState('');
  const [detail, setDetail] = useState<Detail | null>(null);
  const [workbench, setWorkbench] = useState<GpuInstance | null>(null);
  const currentWorkbench = workbench ? instances.find((item) => instanceId(item) === instanceId(workbench)) || workbench : null;
  const [confirm, setConfirm] = useState<{ action: Action; id: string } | null>(null);
  const [retainMinutes, setRetainMinutes] = useState(15);
  const [busy, setBusy] = useState<string | null>(null);
  const [status, setStatus] = useState('');
  const [error, setError] = useState('');
  const dismissBackdrop = useDialogDismiss(Boolean(confirm), Boolean(busy), () => { setConfirm(null); setError(''); });
  const keyRef = useRef<Record<string, string>>({});

  const rows = useMemo(() => {
    const seen = new Set<string>();
    return instances.map(normalizedInstance).filter((item) => {
      const id = instanceId(item);
      if (item.is_shared || !id || seen.has(id)) return false;
      seen.add(id);
      return true;
    });
  }, [instances]);

  useEffect(() => {
    if (selectedId && !rows.some((item) => instanceId(item) === selectedId)) {
      setSelectedId(''); setDetail(null);
    }
  }, [rows, selectedId]);

  const currentCount = rows.filter((instance) => !isHistory(instance)).length;
  const retainedCount = rows.filter(isRetained).length;
  const historyCount = rows.length - currentCount;
  const filtered = rows.filter((instance) => {
    if (filter === 'active') return isActive(instance);
    if (filter === 'retained') return isRetained(instance);
    if (filter === 'history') return isHistory(instance);
    return !isHistory(instance);
  });

  function keyFor(action: Action, id: string) {
    const operation = `${action}:${id}`;
    return keyRef.current[operation] ||= newIdempotencyKey(`instance-${action}`);
  }

  function clearKey(action: Action, id: string) { delete keyRef.current[`${action}:${id}`]; }

  async function openDetail(instance: GpuInstance) {
    const id = instanceId(instance);
    if (!id) return;
    setSelectedId(id); setDetail(null); setError(''); setStatus('正在读取实例详情…');
    try {
      const result = normalizedInstance(await getGpuInstance(id) as unknown as GpuInstance) as Detail;
      setDetail(result);
      setStatus('实例详情已刷新。');
    } catch (cause) {
      setError(apiMessage(cause)); setStatus('详情读取未确认，请重试。');
    }
  }

  function updateAfterWrite(result: GpuInstance, message: string) {
    const next = normalizedInstance(result);
    const id = instanceId(next);
    setDetail((current) => current && instanceId(current) === id ? { ...current, ...next } : current);
    setStatus(message);
    setError('');
    // The parent is the authoritative list owner. The returned row is applied
    // only after the server confirms the write; refresh then reconciles it.
    onRefresh?.();
  }

  async function submitAction() {
    if (!confirm || busy) return;
    const { action, id } = confirm;
    const instance = rows.find((row) => instanceId(row) === id);
    if (!instance || !canManageInstance(instance, isAdmin)) {
      setError('实例已不在列表中，请刷新后重新选择。');
      setConfirm(null);
      onRefresh?.();
      return;
    }
    setBusy(`${action}:${id}`); setError(''); setStatus('正在等待服务端确认…');
    try {
      if (action !== 'stop') {
        const version = typeof instance.version === 'number' && Number.isFinite(instance.version) ? instance.version : 0;
        const result = await setInstanceRetention(id, {
          retention_mode: action === 'retain' ? 'retain' : 'save',
          idle_minutes: action === 'retain' ? clampIdleMinutes(retainMinutes) : 0,
          expected_version: version,
        }, keyFor(action, id)) as unknown as GpuInstance;
        clearKey(action, id);
        updateAfterWrite(result, action === 'retain'
          ? '实例已确认进入保留策略。'
          : '已取消保留策略：若任务正在运行，完成后将自动释放机器；若当前空闲将立即进入释放。');
      } else {
        const result = await stopInstance(id, keyFor(action, id)) as unknown as GpuInstance;
        clearKey(action, id);
        updateAfterWrite(result, '已确认停止请求；实例仍需等待远端释放完成。');
      }
      setConfirm(null);
    } catch (cause) {
      setError(apiMessage(cause));
      if (action !== 'stop' && cause instanceof ApiError && cause.status === 409) {
        clearKey(action, id);
        setStatus('正在刷新实例列表…');
        await onRefresh?.();
        setStatus('请核对最新实例状态后重试。');
      } else {
        setStatus('操作尚未确认，直接重试不会重复扣费或重复创建。');
      }
    } finally { setBusy(null); }
  }

  function chooseWorkbench(instance: GpuInstance) {
    onOpenWorkbench?.(instance);
    setWorkbench(normalizedInstance(instance));
  }

  function bootProgress(instance: GpuInstance) {
    const boot = instance.boot;
    if (!boot || !isAdmin || !instance.can_manage) return null;
    return <p className={styles.muted}>
      {bootSummary(boot)}
      {instance.state === 'requested' && boot.last_error && ` · ${sharedReason(instance)}`}
      {instance.state === 'requested' && boot.next_retry_at != null &&
        ` · 第 ${(boot.retries_used || 0) + 1} 次重试不早于 ${formatTime(boot.next_retry_at)}`}
    </p>;
  }

  function toggleHistory(view: 'history' | 'review') {
    setHistoryView(historyView === view ? null : view);
    setHistoryLimit(historyPageSize);
  }

  async function dismissHistory() {
    if (hiding || !dismissIds.length) return;
    setHiding(true);
    setHistoryError('');
    try {
      await hideSharedHistory(dismissIds);
      setHidden(previous => new Set([...previous, ...dismissIds]));
      if (dismissIds.includes(highlight)) setHighlight('');
      closeHistoryDialog();
      onRefresh?.();
    } catch (cause) {
      setHistoryError(apiMessage(cause));
    } finally {
      setHiding(false);
    }
  }

  function historyCard(instance: GpuInstance) {
    const failed = bootFailed(instance);
    return <article key={instanceId(instance)} className={styles.instanceCard}>
      <div className={styles.cardTop}>
        <strong>{sharedGpu(instance)} · {label(instance)}</strong>
        <span className={failed ? styles.error : styles.badge}>{sharedState(instance)}</span>
      </div>
      <p>{sharedReason(instance)} · {instance.account_alias_snapshot || shortId(instance.account_id)}</p>
      {bootProgress(instance)}
      <div className={styles.cardActions}>
        <small>{formatTime(instance.deletion_confirmed_at || instance.created_at)} · {shortId(instanceId(instance))}</small>
        {instance.boot?.retried_by ? <span>已重新申请 {shortId(instance.boot.retried_by)}</span>
          : failed && !releaseConfirmed(instance) ? <span>缺少释放确认，暂不可重新申请</span>
          : failed && instance.can_retry === true && instance.provider === (resources.provider || 'colab') &&
            <button type="button" className={styles.buttonSecondary} onClick={() => setModal({ action: 'create', instance })}>重新申请</button>}
        {!isHidden(instance) && <button type="button" className={styles.debugLink} disabled={hiding}
          onClick={() => setDismissIds([instanceId(instance)])}>从历史移除</button>}
      </div>
    </article>;
  }

  if (workbench && canManageInstance(currentWorkbench || workbench, isAdmin)) {
    return <div className={styles.center}>
      <InstanceWorkbench instance={currentWorkbench || workbench} onBack={() => setWorkbench(null)} onQueued={() => onRefresh?.()} />
    </div>;
  }

  return <section className={styles.center} aria-label="实例中心">
    <div className={styles.sectionHeader}>
      <h2>实例中心</h2>
      {isAdmin && <button type="button" className={styles.button} onClick={() => setModal({ action: 'create' })}>申请共享保活机器</button>}
      <button type="button" className={styles.iconButton} aria-label="刷新实例" onClick={onRefresh}><RefreshCw size={18} aria-hidden /></button>
    </div>
    {(status || (highlight && isAdmin)) && <p className={styles.status} role="status">
      {status || (highlighted ? `${label(highlighted)} · ${sharedState(highlighted)}` : '正在同步共享机器状态…')}
    </p>}
    {error && <p className={styles.error} role="alert">{error}</p>}
    {shared.length > 0 && <section className={styles.instanceMeta} aria-label="共享实例">
      <strong>{isAdmin ? '共享保活算力' : '团队共享保活热机（只读）'}</strong>
      {shared.map(instance => {
        const id = instanceId(instance);
        const manage = canManageInstance(instance, isAdmin);
        const editable = ['requested', 'allocating', 'warming', 'ready', 'retained_idle', 'busy'].includes(instance.state || '');
        const hw = instance.hardware_profile;
        const warm = instance.warmup;
        const progress = Math.round(Math.min(1, Math.max(0, warm?.progress || 0)) * 100);
        const warmed = warm?.warmed_workflows || [];
        const scope = instance.sharing_scope;
        return <article key={id} className={styles.instanceCard} data-highlight={highlight === id}>
          <div className={styles.cardTop}>
            <div className={styles.minWidth}><h3>{sharedGpu(instance)} · {label(instance)}</h3>
              {manage && <p className={styles.muted}>{instance.account_alias_snapshot || (instance.provider === 'mock' ? '模拟账号' : shortId(instance.account_id))}
                {scope && ` · ${scope === 'selected_users' ? '已选 ' + (instance.shared_user_ids?.length || 0) + ' 人' : sharingLabels[scope]}`}</p>}
            </div>
            <span className={`${styles.badge} ${instanceReusable(instance) ? styles.good : ''}`}>{sharedState(instance)}</span>
          </div>
          <div className={styles.cardActions}>
            <strong>{keepaliveLabel(instance)}</strong><span>排队 {instance.queue_depth || 0}</span>
            {hw?.gpu_name && <span>{hw.gpu_name}</span>}
            {hw?.vram_total_mb != null && <span>显存 {(hw.vram_total_mb / 1024).toFixed(1)} GB</span>}
            {hw?.ram_total_mb != null && <span>内存 {(hw.ram_total_mb / 1024).toFixed(1)} GB</span>}
          </div>
          {manage && ['requested', 'allocating', 'warming', 'releasing'].includes(instance.state || '') && bootProgress(instance)}
          {manage && instance.state === 'releasing' &&
            <p className={styles.warmWarning}>{sharedReason(instance)} · 正在确认远端释放，请勿重复申请。</p>}
          {manage && instanceReusable(instance) && ['failed', 'partial'].includes(warm?.state || '') &&
            <p className={styles.warmWarning}>机器已就绪，预热{warm?.state === 'partial' ? '部分完成' : '失败'}，可使用增量预热。</p>}
          {instance.state === 'warming' && <div>
            <span>预热 {progress}% · {warm?.current_workflow_key || '准备环境'} {warm?.current_stage === 'env_setup' ? '配置环境' : warm?.current_stage}</span>
            <progress aria-label="预热进度" max={100} value={progress} />
          </div>}
          <div className={styles.cardActions}>
            <span className={styles.muted}>已预热 {warmed.length} 项</span>
            {warmed.map(key => <span className={`${styles.badge} ${styles.good}`} key={key}>{key}</span>)}
            {warm?.items?.filter(item => /failed|skip/.test(item.state)).map(item =>
              <span className={styles.warmWarning} key={item.workflow_key} title={item.reason || item.error_message || item.state}>
                {item.workflow_key} · {item.state === 'failed' ? '失败' : '跳过'}
              </span>)}
          </div>
          <div className={styles.cardActions}>
            {manage ? <>
              {editable && <>
                <button type="button" className={styles.buttonSecondary} onClick={() => setModal({ action: 'keepalive', instance })}>调整保活</button>
                <button type="button" className={styles.buttonSecondary} onClick={() => setModal({ action: 'sharing', instance })}>共享范围</button>
                <button type="button" className={styles.buttonSecondary} disabled={!instanceReusable(instance)} onClick={() => setModal({ action: 'warmup', instance })}>增量预热</button>
              </>}
              <button type="button" className={styles.debugLink} onClick={() => chooseWorkbench(instance)}><Wrench size={15} />实例调试面板</button>
              {instance.state !== 'releasing' && <button type="button" className={styles.buttonDanger} onClick={() => setModal({ action: 'stop', instance })}>停止释放</button>}
            </> : <button type="button" className={styles.buttonSecondary} disabled={!instanceQueueable(instance) || !onContinue}
              onClick={() => onContinue?.(instance)}>去创作并锁定此机</button>}
          </div>
        </article>;
      })}
    </section>}
    {hasHistory && <section className={styles.instanceMeta} aria-label="共享机器历史">
      <div className={styles.cardActions}>
        <button type="button" className={styles.debugLink} disabled={hiding || !history.length}
          aria-expanded={historyView === 'history'} onClick={() => toggleHistory('history')}>
          <ChevronDown size={15} aria-hidden />共享机器历史（{history.length}）
        </button>
        {review.length > 0 && <button type="button" className={styles.debugLink} disabled={hiding}
          aria-expanded={historyView === 'review'} onClick={() => toggleHistory('review')}>
          <span className={styles.warmWarning}>待核查（{review.length}）</span>
        </button>}
        {history.length > 0 && <button type="button" className={styles.debugLink} disabled={hiding}
          onClick={() => setDismissIds(history.slice(0, historyBatchSize).map(instanceId))}>
          清理历史（{Math.min(history.length, historyBatchSize)}）
        </button>}
      </div>
      {dismissIds.length > 0 && <div className={styles.sheetBackdrop} onClick={dismissHistoryBackdrop}>
        <div className={styles.sheet} role="dialog" aria-modal="true" aria-labelledby="history-confirm-title">
          <h3 id="history-confirm-title">确认从历史移除 {dismissIds.length} 条记录？</h3>
          {dismissIds.length === 1 && <span>实例 {shortId(dismissIds[0])}</span>}
          <p className={styles.muted}>仅隐藏共享机器历史，不停机，不删除任务或账单。释放未确认的记录仍可在“待核查”查看。</p>
          {historyError && <p className={styles.error} role="alert">{historyError}</p>}
          <div className={styles.sheetActions}>
            <button type="button" className={styles.buttonSecondary} disabled={hiding} onClick={closeHistoryDialog}>取消清理</button>
            <button type="button" className={styles.button} disabled={hiding} onClick={dismissHistory}>确认移除</button>
          </div>
        </div>
      </div>}
      {historyView === 'review' && review.length > 0 && <p className={styles.warmWarning}>以下机器缺少释放确认，请核查原租约和提供方记录。</p>}
      {historyView && displayed.slice(0, historyLimit).map(historyCard)}
      {historyView && displayed.length > historyLimit && <button type="button" className={styles.buttonSecondary}
        onClick={() => setHistoryLimit(historyLimit + historyPageSize)}>查看更多（剩余 {displayed.length - historyLimit} 条）</button>}
    </section>}
    {isAdmin && modal && (modal.action === 'create' || (target && canManageInstance(target, isAdmin))) &&
      <SharedInstanceModal {...resources} action={modal.action} instance={target || modal.instance}
        key={modal.action === 'stop' ? target?.current_job_id || target?.state : modal.action}
        onClose={() => setModal(null)} onConflict={onRefresh}
        onSaved={id => { setHighlight(id); setModal(null); setError(''); setStatus(''); onRefresh?.(); }} />}
    {(rows.length > 0 || !shared.length) && <>
    {isAdmin && (hasHistory || shared.length > 0) && <strong>个人实例</strong>}
    <div className={styles.toolbar}>
      <div className={styles.filterGroup} role="group" aria-label="实例筛选">
        {([
          ['current', '当前', currentCount], ['active', '活动', rows.filter(isActive).length],
          ['retained', '保留', retainedCount], ['history', '历史', historyCount],
        ] as const).map(([value, text, count]) => (
          <button key={value} type="button" className={styles.filterButton} data-count={count}
            aria-label={`${text} ${count}`} aria-pressed={filter === value} onClick={() => setFilter(value)}>{text}</button>
        ))}
      </div>
    </div>
    {!filtered.length ? <div className={styles.empty}>
      <strong>{emptyMessages[filter].title}</strong>
      <span>{emptyMessages[filter].description}</span>
      {filter === 'current' && historyCount > 0 && <button type="button" className={styles.buttonSecondary} onClick={() => setFilter('history')}>查看历史实例</button>}
    </div> : <div className={styles.instanceMeta}>
      {filtered.map((instance) => {
        const id = instanceId(instance);
        const isSelected = selectedId === id;
        const canMutate = canManageInstance(instance, isAdmin) && isActive(instance) && String(instance.state || '').toLowerCase() !== 'releasing';
        const currentTask = instance.current_job_id ? shortId(instance.current_job_id) : '空闲';
        return <article className={styles.instanceCard} key={id}>
          <div className={styles.cardTop}><div className={styles.minWidth}><h3 title={id}>{label(instance)}</h3><p className={styles.muted}>{instance.account_alias_snapshot || (instance.account_id ? `账号 ${shortId(instance.account_id)}` : '账号未确认')} · {instance.provider || '运行时未确认'}</p></div><span className={`${styles.badge} ${instance.state === 'ready' || instance.state === 'busy' || instance.state === 'retained_idle' ? styles.good : ''}`}>{stateLabel(instance.state)}</span></div>
          <div className={styles.detailGrid}>
            <div className={styles.metaCell}><span>GPU</span><b>{gpuLabel(instance)}</b></div>
            <div className={styles.metaCell}><span>实例 ID</span><b title={id}>{shortId(id)}</b></div>
            <div className={styles.metaCell}><span>当前任务</span><b title={instance.current_job_id || ''}>{isHistory(instance) ? '已结束' : currentTask}</b></div>
            <div className={styles.metaCell}><span>保留截止</span><b>{formatTime(instance.retained_until || instance.idle_deadline_at)}</b></div>
          </div>
          <div className={styles.cardActions}>
            <button type="button" className={styles.buttonSecondary} onClick={() => void openDetail(instance)}><ChevronDown size={15} aria-hidden />{isSelected ? '刷新详情' : '查看详情'}</button>
            {onContinue && canMutate && <button type="button" className={styles.buttonSecondary} onClick={() => onContinue(instance)}>续用</button>}
            {canManageInstance(instance, isAdmin) && onOpenWorkbench && <button type="button" className={styles.debugLink} onClick={() => chooseWorkbench(instance)}><Wrench size={15} aria-hidden />{canMutate ? '实例调试面板（高级）' : '查看调试历史'}</button>}
            {canMutate && <button type="button" className={styles.buttonSecondary} disabled={busy === `retain:${id}`} onClick={() => setConfirm({ action: 'retain', id })}><Timer size={15} aria-hidden />{isRetained(instance) && '延长'}保留</button>}
            {canMutate && isRetained(instance) && <button type="button" className={styles.buttonSecondary} disabled={busy === `unretain:${id}`} onClick={() => setConfirm({ action: 'unretain', id })}>取消保留</button>}
            {canMutate && <button type="button" className={styles.buttonDanger} disabled={busy === `stop:${id}`} onClick={() => setConfirm({ action: 'stop', id })}><Square size={14} aria-hidden />停止</button>}
          </div>
          {isSelected && detail && <div className={styles.detailPanel} aria-label={`${label(instance)}详情`}>
            <div className={styles.detailHeader}><strong>实例详情</strong><span className={styles.muted}>版本 {String(detail.version ?? '—')} · 创建于 {formatTime(detail.created_at)}</span></div>
            <div className={styles.jobList}>{(detail.jobs || []).map((job, index) => <div className={styles.jobItem} key={String(job.id || index)}><b>{String(job.title || job.workflow_key || '任务')} · {shortId(String(job.id || ''))}</b><span>{stateLabel(String(job.state || '状态未知'))} · {formatTime(typeof job.created_at === 'string' ? job.created_at : null)}</span></div>)}</div>
            {!detail.jobs?.length && <p className={styles.muted}>暂无关联任务。</p>}
            <div className={styles.eventList}>{(detail.events || []).slice(-5).map((event, index) => <div className={styles.eventItem} key={String(event.id || index)}><b>{String(event.message || event.event_type || event.state || '事件')}</b><span>{formatTime(typeof event.created_at === 'string' ? event.created_at : null)}</span></div>)}</div>
            {!detail.events?.length && <p className={styles.muted}>暂无实例事件。</p>}
          </div>}
        </article>;
      })}
    </div>}
    </>}
    {confirm && <div className={styles.sheetBackdrop} role="presentation" onClick={dismissBackdrop}><div className={styles.sheet} role="dialog" aria-modal="true" aria-labelledby="instance-confirm-title"><h3 id="instance-confirm-title">{confirm.action === 'stop' ? '确认停止实例？' : confirm.action === 'unretain' ? '确认取消保留实例？' : '确认保留实例？'}</h3><p className={styles.muted}>{confirm.action === 'stop' ? '停止请求提交后，实例进入释放中，远端释放完成后显示为已释放。' : confirm.action === 'unretain' ? '取消保留不会中断当前运行中的任务：运行结束后将按默认策略释放机器；若机器当前处于空闲保留，则会立即进入释放。' : '实例会保持可续用状态，并按服务端策略在空闲后释放。'}</p>{confirm.action === 'retain' && <label className={styles.field}>空闲保留分钟数<input type="number" min={0} max={30} value={retainMinutes} onChange={(event) => setRetainMinutes(clampIdleMinutes(Number(event.target.value)))} /></label>}{error && <p className={styles.error} role="alert">{error}</p>}<div className={styles.sheetActions}><button type="button" className={styles.buttonSecondary} disabled={Boolean(busy)} onClick={() => { setConfirm(null); setError(''); }}>取消</button><button type="button" className={confirm.action === 'stop' ? styles.buttonDanger : styles.button} disabled={Boolean(busy)} onClick={() => void submitAction()}>{busy ? '提交中…' : confirm.action === 'stop' ? '确认停止' : confirm.action === 'unretain' ? '确认取消保留' : '确认保留'}</button></div></div></div>}
  </section>;
}
