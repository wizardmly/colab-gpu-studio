import type { GpuInstance } from '../components/AccountDirectory';
import type { GpuManifest, GpuModel, GpuWorkflow, Provider } from './gpu-api';
import type { GpuSpecKey, SharingScope } from './v020-types';
import { instanceIdentity, instanceQueueable, instanceReusable } from './instance-submission';

export const sharingLabels: Record<SharingScope, string> = {
  all_enabled: '全部已启用子用户',
  account_assigned: '仅已分配该账号的子用户',
  selected_users: '指定子用户',
};

// Same tiers and usable GiB as api/app/gpu/sharing.py. Prefer measured memory.
const capabilities: Record<string, [number, number, number]> = {
  'T4:STANDARD': [1, 15, 12.7], 'T4:HIGHMEM': [2, 15, 51],
  'L4:STANDARD': [3, 22.5, 53], 'A100:STANDARD': [4, 40, 83],
  'A100:HIGHMEM': [5, 80, 167], 'G4:STANDARD': [5, 96, 160], 'H100:STANDARD': [6, 80, 167],
};

function specKey(value: unknown) {
  const spec = ((value as { key?: unknown })?.key ?? value) as Partial<GpuSpecKey> | undefined;
  return `${String(spec?.accelerator || '').toUpperCase()}:${String(spec?.shape || 'STANDARD').toUpperCase().replace(/^SHAPE_/, '')}`;
}

function actualKey(instance: GpuInstance) {
  const spec = instance.runtime_spec_reported;
  return specKey(spec && Object.keys(spec).length ? spec : instance.runtime_spec_requested);
}

export function sharedGpu(instance: GpuInstance) {
  const [gpu, shape] = actualKey(instance).split(':');
  if (!gpu) return instance.gpu_reported || 'GPU 待确认';
  return shape === 'HIGHMEM' ? (gpu === 'A100' ? 'A100 80G' : gpu + ' 高内存') : gpu;
}

export interface SharedWorkflow {
  workflow_key: string;
  manifest?: GpuManifest | null;
}

// Admission takes the model's resource profile first and the workflow manifest as fallback.
export function sharedWorkflow(workflow: GpuWorkflow, models: GpuModel[], schema?: GpuManifest | null): SharedWorkflow {
  const manifest = { ...workflow.manifest, ...schema };
  const profile = models.find(model => model.model_id === workflow.model_id)?.resource_profile;
  if (profile && typeof profile === 'object' && Object.keys(profile).length) manifest.resource_profile = profile;
  return { workflow_key: workflow.workflow_key, manifest };
}

export function sharedIncompatibility(instance: GpuInstance, workflow?: SharedWorkflow, specific?: GpuSpecKey | null) {
  const key = actualKey(instance);
  if (!capabilities[key]) return 'GPU 规格未知';
  const [tier, vram, ram] = capabilities[key];
  const gpu = key.split(':')[0];
  const manifest = workflow?.manifest;
  const profile = (manifest?.resource_profile || {}) as Record<string, unknown>;
  const allowed = Array.isArray(manifest?.compatible_accelerators) && manifest.compatible_accelerators.length
    ? manifest.compatible_accelerators : profile.compatible_accelerators;
  const base = manifest?.compute_spec;
  if (base && typeof base === 'object' && Object.keys(base).length) {
    const required = specKey(base);
    if (!capabilities[required]) return '工作流规格未知';
    if (tier < capabilities[required][0] && (required.includes('HIGHMEM') || required.startsWith(gpu + ':')
      || !Array.isArray(allowed) || !allowed.includes(gpu))) return 'GPU 规格、显存或内存不足';
  }
  if (specific && (specific.accelerator.toUpperCase() !== gpu || tier < (capabilities[specKey(specific)]?.[0] ?? Infinity))) {
    return '与指定 GPU 规格不符';
  }
  const hw = instance.hardware_profile;
  const mb = hw?.vram_total_mb ?? vram * 1024;
  if (mb < Number(profile.min_vram_mb || 0) || Number((mb / 1024).toFixed(1)) < Number(profile.min_vram_gb || 0) - 1.5
      || (hw?.ram_total_mb ?? ram * 1024) < Number(profile.min_ram_gb || 0) * 1024) return '显存或内存不足';
  if (!instance.warmup?.warmed_workflows?.includes(workflow?.workflow_key || '')
      && (hw?.disk_free_gb ?? Infinity) < Number(profile.disk_gb || 0)) return '可用磁盘不足';
  return '';
}

const reasons: Record<string, string> = {
  NO_RUNTIMES: '暂无可分配的运行时', CAPACITY_UNAVAILABLE: '当前机型容量不足',
  ACCELERATOR_UNAVAILABLE: '所选加速卡不可用，请更换规格',
  QUOTA_DENIED: '账号配额不足', QUOTA_DENIED_REQUESTED_VARIANTS: '该机型配额不足',
  QUOTA_EXCEEDED_USAGE_TIME: '账号使用时长已达上限', GCE_QUOTA_EXCEEDED: '算力配额已用尽',
  DENYLISTED: '账号受到限制，请检查账号状态', credentials_invalid: '账号授权异常，请重新连接',
  account_revoked: '账号不可用，请检查授权和分配权限', ccu_depleted: '账号余额不足',
  real_disabled: '真实算力未启用或费率缺失', budget_exhausted: '账号或全局预算不足',
  allocation_unknown: '分配结果未确认，已禁止自动重试', allocation_failed: '提供方分配失败',
  probe_failed: '运行时检查失败', warmup_failed: '预热执行失败', boot_failed: '开机未完成',
  boot_timeout: '已达开机时间上限', remote_reclaimed: '远端已回收', heartbeat_failed: '心跳检查失败',
  lost_job: '任务关联丢失', purge_failed: '环境清理失败', manual_stop: '管理员停止',
  keepalive_expired: '保活到期',
};

export function sharedReason(inst: GpuInstance) {
  const code = inst.release_reason === 'manual_stop' ? 'manual_stop'
    : inst.error_code || inst.release_reason || inst.boot?.last_error;
  return code && Object.prototype.hasOwnProperty.call(reasons, code) ? reasons[code] : '原因未记录';
}

export function bootSummary(boot: NonNullable<GpuInstance['boot']>) {
  const limit = boot.max_retries === -1 ? '无限' : boot.max_retries ?? 0;
  return `已尝试 ${boot.attempts || 0} 次 · 额外重试 ${boot.retries_used || 0}/${limit}`;
}

export function bootFailed(inst: GpuInstance) {
  return inst.state === 'deleted' && !inst.keepalive_policy?.started_at
    && !!(inst.error_code || inst.release_reason)
    && !['manual_stop', 'keepalive_expired'].includes(inst.release_reason || '');
}

export function sharedHistory(instances: GpuInstance[]) {
  return instances.filter(item => item.is_shared && item.can_manage && item.state === 'deleted')
    .sort((a, b) => (b.created_at || '').localeCompare(a.created_at || ''));
}

export function releaseConfirmed(inst: GpuInstance) {
  // Older servers only issue can_retry=true after checking release evidence.
  return inst.release_confirmed ?? inst.can_retry === true;
}

export function sharedState(inst: GpuInstance) {
  if (inst.state === 'deleted' && !releaseConfirmed(inst)) {
    return bootFailed(inst) ? '开机失败 · 释放未确认' : '释放未确认';
  }
  if (bootFailed(inst)) return '开机失败 · 已释放';
  if (inst.state === 'requested' && inst.boot?.next_retry_at) return '等待重试';
  if (inst.state === 'releasing' && inst.error_code) return '开机失败 · 待确认释放';
  const states: Record<string, string> = {
    requested: '请求开机', allocating: '开机中', warming: '预热中', draining: '排空释放中',
    busy: '忙碌中', ready: '空闲就绪', retained_idle: '空闲就绪', releasing: '释放中',
    cleanup_pending: '待清理', quarantined: '已隔离', deleted: '已释放',
  };
  return inst.busy && inst.state !== 'draining' && inst.state !== 'releasing' ? '忙碌中' : states[inst.state || ''] || '状态未知';
}

export function keepaliveLabel(inst: GpuInstance) {
  const policy = inst.keepalive_policy;
  if (policy?.mode === 'unlimited') return '不限时';
  const seconds = policy?.remaining_seconds ?? (policy?.deadline_at != null
    ? Math.max(0, policy.deadline_at - Date.now() / 1000) : null);
  if (seconds == null) return policy?.max_minutes ? `就绪后 ${policy.max_minutes}m` : '待计时';
  const m = Math.ceil(seconds / 60);
  if (m <= 0) return '保活已到期';
  return `剩余 ${m >= 60 ? Math.floor(m / 60) + 'h' : ''}${m % 60 ? m % 60 + 'm' : ''}`;
}

export function sharedCandidate(instances: GpuInstance[], provider: Provider, workflow: SharedWorkflow | undefined,
  choice: { queueMode?: string; accountId?: string | null; instanceId?: string | null; gpuSelection?: string; requestedSpec?: GpuSpecKey | null }) {
  if (!workflow || choice.queueMode === 'new_instance') return;
  const specific = choice.gpuSelection === 'specific' && !choice.instanceId ? choice.requestedSpec : null;
  const warmed = (inst: GpuInstance) => Number(inst.warmup?.warmed_workflows?.includes(workflow.workflow_key) || false);
  const remaining = (inst: GpuInstance) => inst.keepalive_policy?.remaining_seconds ?? Infinity;
  return instances.filter(inst => inst.is_shared && inst.provider === provider && instanceQueueable(inst)
    && (choice.instanceId ? instanceIdentity(inst) === choice.instanceId : !choice.accountId || inst.account_id === choice.accountId)
    && !sharedIncompatibility(inst, workflow, specific))
    .sort((a, b) => Number(canAutoReuse(b)) - Number(canAutoReuse(a)) || Number(instanceReusable(b)) - Number(instanceReusable(a)) || warmed(b) - warmed(a)
      || capabilities[actualKey(a)][0] - capabilities[actualKey(b)][0] || remaining(b) - remaining(a))[0];
}

// Admission defaults for automatic scheduling. Server settings may override the queue limit.
const defaultQueueLimit = 8;
const defaultJobSeconds = 600;
export function canAutoReuse(inst: GpuInstance) {
  const seconds = inst.keepalive_policy?.remaining_seconds ?? Infinity;
  const depth = inst.queue_depth || 0;
  return instanceReusable(inst) ? seconds >= defaultJobSeconds
    : depth < defaultQueueLimit && seconds >= Math.max(900, (depth + 1) * defaultJobSeconds);
}
