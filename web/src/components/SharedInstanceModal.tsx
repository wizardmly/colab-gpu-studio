import { useRef, useState, type FormEvent } from 'react';
import { X } from 'lucide-react';
import {
  ApiError, apiMessage, createSharedInstance, stopGpuInstance, triggerSharedWarmup,
  updateSharedKeepalive, updateSharedSharing, type GpuUsage, type GpuModel, type GpuWorkflow, type Provider, type UserProfile,
} from '../lib/gpu-api';
import { DEFAULT_COLAB_GPU_SPECS, formatGpuSpecLabel, gpuSpecKeyId, isColabAccountUsable } from '../lib/colab-check';
import { canManageInstance, instanceIdentity } from '../lib/instance-submission';
import { sharedWorkflow, sharingLabels } from '../lib/shared-instance';
import { keyId } from '../lib/ui-helpers';
import type { KeepaliveRequest, SharingScope, WarmupMode } from '../lib/v020-types';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { useDialogDismiss } from './ui';
import styles from './v020.module.css';

const titles = {
  create: '申请共享保活机器', keepalive: '调整保活', sharing: '修改共享范围',
  warmup: '增量预热', stop: '停止释放共享机器',
};
export type SharedAction = keyof typeof titles;
export interface SharedResources {
  isAdmin?: boolean;
  users?: UserProfile[];
  accounts?: GpuAccount[];
  workflows?: GpuWorkflow[];
  models?: GpuModel[];
  provider?: Provider;
  snapshots?: NonNullable<GpuUsage['ccu']>['snapshots'];
}

const errors: Record<string, string> = {
  SHARED_INSTANCE_LIMIT_REACHED: '已达共享机器或并发实例上限，请先释放空闲机器。',
  SHARED_INSTANCE_DRAINING: '实例已开始排空，无法再修改。',
  SHARED_INSTANCE_BUSY_CONFIRM_REQUIRED: '已有任务开始运行，请重新打开停止确认。',
  INSTANCE_CONFLICT: '实例状态已变化，请核对最新状态后重试。',
  ACCOUNT_UNAVAILABLE: '算力账号不可用，请检查授权与余额或更换账号。',
  GOOGLE_NOT_CONNECTED: 'Google 授权已失效，请重新连接账号。',
  IDEMPOTENCY_CONFLICT: '本次操作与先前请求冲突，请刷新后重试。',
  REAL_GPU_DISABLED: '真实 GPU 未启用。',
};

function toggle(items: string[], id: string) {
  return items.includes(id) ? items.filter(item => item !== id) : [...items, id];
}

export function SharedInstanceModal({
  isAdmin, action, instance, users = [], models = [], workflows = [], accounts = [], provider = 'colab',
  snapshots, onClose, onSaved, onConflict,
}: SharedResources & {
  action: SharedAction;
  instance?: GpuInstance;
  onClose: () => void;
  onSaved: (id: string) => void;
  onConflict?: () => void;
}) {
  const retry = action === 'create' ? instance : undefined;
  const [account, setAccount] = useState(retry?.provision_spec?.requested_account_id || '');
  const [gpu, setGpu] = useState(gpuSpecKeyId(retry?.provision_spec?.requested_spec));
  const [label, setLabel] = useState(retry?.instance_label || '');
  const initialRetries = retry ? retry.boot?.max_retries ?? 0 : -1;
  const [retryMode, setRetryMode] = useState(initialRetries > 5 ? 'custom' : String(initialRetries));
  const [customRetries, setCustomRetries] = useState(String(initialRetries < 0 ? 10 : initialRetries));
  const retries = retryMode === 'custom' ? Number(customRetries) : Number(retryMode);
  const [scope, setScope] = useState<SharingScope>(instance?.sharing_scope || 'all_enabled');
  const [ids, setIds] = useState(instance?.shared_user_ids || []);
  const [search, setSearch] = useState('');
  const [warmup, setWarmup] = useState<WarmupMode>(action === 'warmup' ? 'selected'
    : retry?.warmup?.mode === 'selected' || retry?.warmup?.mode === 'none' ? retry.warmup.mode : 'all_published');
  const [keys, setKeys] = useState<string[]>(retry?.warmup?.mode === 'selected' ? retry.warmup.requested_workflows || [] : []);
  const policy = instance?.keepalive_policy;
  const [unlimited, setUnlimited] = useState(policy?.mode === 'unlimited');
  const originalMinutes = policy?.max_minutes ?? 0;
  const [minutes, setMinutes] = useState(String(originalMinutes || 240));
  const [extend, setExtend] = useState(0);
  const [force, setForce] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const pending = useRef(false);
  const attempt = useRef({ payload: '', key: '' });
  const dismiss = useDialogDismiss(true, saving, onClose);
  const creating = action === 'create';
  if (isAdmin !== true || (!creating && (!instance?.is_shared || !canManageInstance(instance, isAdmin)))) return null;
  const busy = Boolean(instance?.busy || instance?.current_job_id || instance?.state === 'busy');
  const stopping = action === 'stop';
  const published = new Map(workflows.filter(w => w.state === 'published').map(w => [w.workflow_key, w]));
  const members = users.filter(u => u.id !== 'owner' && u.role !== 'admin'
    && [u.username, u.display_name].join(' ').toLowerCase().includes(search.trim().toLowerCase()));
  const usable = accounts.filter(a => a.provider !== 'mock' && isColabAccountUsable(a));
  const missingAccount = account && !usable.some(a => a.account_id === account);
  const validation = missingAccount ? '原账号不可用，请重新选择账号。'
    : creating && retryMode === 'custom' && (!customRetries || !Number.isInteger(retries) || retries < 0 || retries > 1000)
    ? '自定义重试次数须为 0–1000 的整数。'
    : creating && gpu && !DEFAULT_COLAB_GPU_SPECS.some(s => gpuSpecKeyId(s) === gpu) ? '原规格不可用，请重新选卡。'
    : creating && warmup === 'selected' && keys.some(key => !published.has(key)) ? '原工作流已失效，请切换预热范围后重新选择。'
    : (creating || action === 'keepalive') && !unlimited && !extend
    && (!Number.isInteger(Number(minutes)) || Number(minutes) < 30 || Number(minutes) > 720)
    ? '保活时长须为 30–720 分钟的整数。'
    : (creating || action === 'sharing') && scope === 'selected_users' && !ids.length ? '请至少选择一位子用户。'
    : (creating || action === 'warmup') && warmup === 'selected' && !keys.length ? '请至少选择一个已发布工作流。'
    : stopping && busy && force && !confirmed ? '请确认中止在途任务。' : '';

  async function save(event: FormEvent) {
    event.preventDefault();
    if (pending.current || validation) return;
    pending.current = true;
    setSaving(true);
    setError('');
    const id = instance ? instanceIdentity(instance) : '';
    const version = { expected_version: instance?.version };
    const sharing = { sharing_scope: scope, shared_user_ids: scope === 'selected_users' ? ids : [] };
    const duration: KeepaliveRequest = unlimited ? { keepalive_mode: 'unlimited' }
      : { keepalive_mode: 'timed', ...(extend ? { extend_minutes: extend } : { keepalive_minutes: Number(minutes) }) };
    const spec = DEFAULT_COLAB_GPU_SPECS.find(item => gpuSpecKeyId(item) === gpu);
    // Preserve a key across uncertain network retries of the exact same operation.
    function key(body: unknown) {
      const payload = JSON.stringify([id, action, body]);
      if (attempt.current.payload !== payload) attempt.current = { payload, key: keyId() };
      return attempt.current.key;
    }
    try {
      let result;
      if (creating) {
        const body = {
          ...sharing, ...duration, provider, account_id: account || null,
          boot_retries: retries,
          ...(retry ? { retry_of: id } : {}),
          gpu_selection: spec ? 'specific' as const : 'auto' as const, requested_spec: spec,
          warmup_mode: warmup, warmup_workflows: warmup === 'selected' ? keys : [],
          instance_label: label.trim() || undefined,
        };
        result = await createSharedInstance(body, key(body));
      } else if (action === 'keepalive') {
        const body = { ...duration, ...version };
        result = await updateSharedKeepalive(id, body, key(body));
      } else if (action === 'sharing') {
        const body = { ...sharing, ...version };
        result = await updateSharedSharing(id, body, key(body));
      } else if (action === 'warmup') {
        if (warmup === 'none') return;
        const body = { warmup_mode: warmup, warmup_workflows: warmup === 'selected' ? keys : [], ...version };
        result = await triggerSharedWarmup(id, body, key(body));
      } else {
        const body = busy && !force ? { stop_mode: 'graceful' as const }
          : { stop_mode: 'force' as const, ...(busy && confirmed ? { force_interrupt_active_job: true } : {}) };
        result = await stopGpuInstance(id, key(body), body);
      }
      onSaved(instanceIdentity(result));
    } catch (cause) {
      setError(cause instanceof ApiError && errors[cause.code] || apiMessage(cause));
      if (cause instanceof ApiError && cause.status === 409) onConflict?.();
    } finally {
      pending.current = false;
      setSaving(false);
    }
  }

  return <div className={styles.sheetBackdrop} onClick={dismiss}>
    <form className={`${styles.sheet} ${styles.sharedSheet}`} role="dialog" aria-modal="true" aria-label={titles[action]} onSubmit={save}>
      <div className={styles.cardTop}>
        <h3>{titles[action]}</h3>
        <button type="button" className={styles.iconButton} onClick={onClose} disabled={saving} aria-label="关闭"><X size={16} /></button>
      </div>
      {retry ? <strong>重新申请将创建新实例，请核对配置后确认。</strong>
        : instance && <strong>{instance.instance_label || instanceIdentity(instance)}</strong>}
      <fieldset disabled={saving}>
        {creating && <>
          <label>实例名称（可选）<input maxLength={64} placeholder="共享保活机器" value={label} onChange={e => setLabel(e.target.value)} /></label>
          {provider === 'mock' ? <p className={styles.muted}>离线模拟 · 不扣 CU</p> : <label>Google 账号
            <select value={account} onChange={e => setAccount(e.target.value)}>
              <option value="">自动选择健康账号</option>
              {missingAccount && <option disabled value={account}>原账号不可用</option>}
              {usable.map(a => {
                const balance = snapshots?.[a.account_id]?.balance;
                return <option key={a.account_id} value={a.account_id}>{a.alias}{balance != null && ` · 余额 ${balance} CU${snapshots?.[a.account_id]?.stale ? "（旧值）" : ""}`}</option>;
              })}
            </select>
          </label>}
          <label>GPU 规格<select value={gpu} onChange={e => setGpu(e.target.value)}>
            <option value="">自动选卡</option>
            {DEFAULT_COLAB_GPU_SPECS.map(s => <option key={gpuSpecKeyId(s)} value={gpuSpecKeyId(s)}>{formatGpuSpecLabel(s)}</option>)}
          </select></label>
          <label>开机额外重试次数<select value={retryMode} onChange={e => setRetryMode(e.target.value)}>
            <option value="-1">无限重试（默认，直到成功或手动停止）</option>
            {[0, 1, 2, 3, 4, 5].map(n => <option key={n} value={n}>{n ? `${n} 次` : '0 次（不额外重试）'}</option>)}
            <option value="custom">自定义次数（0–1000）</option>
          </select></label>
          {retryMode === 'custom' && <label>自定义重试次数（0–1000）
            <input type="number" name="boot_retries" min={0} max={1000} step={1} required
              value={customRetries} onChange={e => setCustomRetries(e.target.value)} />
          </label>}
          <p className={styles.muted}>按顺序尝试候选卡和账号后，仅明确容量不足时额外重试，间隔从 10 秒递增至 120 秒。等待期间占用名额，仍受预算和授权限制。结果不明时不会再次开机。</p>
        </>}
        {(creating || action === 'warmup') && <label>{creating ? '开机预热' : '预热范围'}
          <select value={warmup} onChange={e => { setKeys(keys.filter(key => published.has(key))); setWarmup(e.target.value as WarmupMode); }}>
            <option value="all_published">预热全部已发布工作流</option>
            <option value="selected">指定工作流</option>
            {creating && <option value="none">不预热</option>}
          </select>
        </label>}
        {warmup === 'selected' && <div className={styles.sharedList} role="group" aria-label="选择工作流">
          {[...published].map(([id, w]) => {
            const profile = sharedWorkflow(w, models).manifest?.resource_profile as Record<string, number> | undefined;
            return <label key={id}><input type="checkbox" checked={keys.includes(id)} onChange={() => setKeys(toggle(keys, id))} />
              {w.title || w.manifest?.title || id}{profile?.min_vram_gb ? ` · 显存 ${profile.min_vram_gb} GB` : ''}
              {profile?.weights_gb ? ` · 权重 ${profile.weights_gb} GB` : ''}
              {profile?.disk_gb ? ` · 磁盘 ${profile.disk_gb} GB` : ''}
            </label>;
          })}
          {!published.size && '暂无已发布工作流'}
        </div>}
        {(creating || action === 'keepalive') && <>
          <label className={styles.sharedCheck}><input type="checkbox" checked={unlimited} onChange={e => { setUnlimited(e.target.checked); setExtend(0); }} />
            不限时（手动停止）</label>
          {unlimited ? <p className={styles.muted}>持续消耗算力，仍受账号预算和余额限制。</p> : <>
            <div className={styles.cardActions}>
              {[60, 120, 240, 480, 720].map(m => <button type="button" className={styles.filterButton} key={m}
                aria-pressed={!extend && Number(minutes) === m} onClick={() => { setMinutes(String(m)); setExtend(0); }}>{m}m{m === 240 && ' 推荐'}</button>)}
              {action === 'keepalive' && originalMinutes > 0 && [60, 120].map(m => <button type="button" key={m}
                className={styles.filterButton} aria-pressed={extend === m} disabled={originalMinutes + m > 720}
                onClick={() => { setExtend(m); setMinutes(String(originalMinutes + m)); }}>+{m}m</button>)}
            </div>
            <label>保活总时长（分钟，从就绪起算）<input type="number" min={30} max={720} required value={minutes}
              onChange={e => { setMinutes(e.target.value); setExtend(0); }} /></label>
          </>}
        </>}
        {(creating || action === 'sharing') && <>
          <label>共享范围<select value={scope} onChange={e => setScope(e.target.value as SharingScope)}>
            {Object.entries(sharingLabels).map(([id, text]) => <option key={id} value={id}>{text}</option>)}
          </select></label>
          {scope === 'selected_users' && <>
            <input type="search" aria-label="搜索子用户" placeholder={`搜索子用户 · 已选 ${ids.length} 人`} value={search} onChange={e => setSearch(e.target.value)} />
            <div className={styles.sharedList}>
              {members.map(u => <label key={u.id}><input type="checkbox" checked={ids.includes(u.id)}
                disabled={u.enabled === false && !ids.includes(u.id)} onChange={() => setIds(toggle(ids, u.id))} />
                {u.display_name || u.username} · {u.username} · {u.enabled === false ? '已停用' :
                  (u.effective_limits?.allow_real_gpu ?? u.compute_policy?.allow_real_gpu) ? '允许真实 GPU' : '未开通真实 GPU'}
              </label>)}
              {!members.length && '没有匹配的子用户'}
            </div>
          </>}
        </>}
        {stopping && (busy ? <>
          <label className={styles.sharedCheck}><input type="radio" name="stop" checked={!force} onChange={() => { setForce(false); setConfirmed(false); }} />
            等待当前任务完成后自动释放（排空模式，推荐）</label>
          <label className={styles.sharedCheck}><input type="radio" name="stop" checked={force} onChange={() => setForce(true)} />
            强制中止在途任务并立即释放</label>
          {force && <label className={`${styles.sharedCheck} ${styles.error}`}><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
            确认中止当前任务，未保存的进度将丢失</label>}
        </> : <p>确认立即停止并释放这台共享机器？正在进行的预热也会停止。</p>)}
      </fieldset>
      {(error || validation) && <p className={styles.error} role="alert">{error || validation}</p>}
      <div className={styles.sheetActions}>
        <button type="button" className={styles.buttonSecondary} disabled={saving} onClick={onClose}>取消</button>
        <button type="submit" className={stopping && (!busy || force) ? styles.buttonDanger : styles.button} disabled={saving || !!validation}>
          {saving ? '提交中…' : creating ? '确认申请' : stopping ? busy && !force ? '确认排空' : '确认停止释放' : action === 'warmup' ? '开始预热' : '保存修改'}
        </button>
      </div>
    </form>
  </div>;
}
