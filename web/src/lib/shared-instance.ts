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

export function sharedState(inst: GpuInstance) {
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
