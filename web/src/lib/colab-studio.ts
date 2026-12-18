import type { GpuAccount, GpuInstance } from '../components/AccountDirectory';
import type { RuntimeChoice } from '../pages/CreatePage';
import { isColabAccountQueryable, isColabAccountUsable, resolveGpuCheckRequest } from './colab-check';
import { parameterKey, parameterList } from './ui-helpers';
import type { GalleryAsset, GpuJob, GpuSettings, GpuWorkflow, Provider } from './gpu-api';
import { keepaliveLabel, sharedGpu, sharedState } from './shared-instance';
import { instanceIdentity, instanceReusable } from './instance-submission';

export type ColabRuntimeTone = 'warm' | 'busy' | 'ready' | 'attention' | 'mock';

export interface ColabRuntimeSummary {
  tone: ColabRuntimeTone;
  pillLabel: string;
  pillSub: string;
  liveInstances: GpuInstance[];
  reusableInstances: GpuInstance[];
  primaryInstance: GpuInstance | null;
  activeAccount: GpuAccount | null;
  usableAccounts: GpuAccount[];
  needsDriveAccount: GpuAccount | null;
  needsAllocationAccount: GpuAccount | null;
}

export interface ColabPipelineStep {
  key: 'allocate' | 'restore' | 'sample' | 'upload';
  label: string;
  status: 'done' | 'active' | 'pending';
}

const LIVE_INSTANCE_STATES = new Set([
  'requested',
  'allocating',
  'warming',
  'draining',
  'ready',
  'busy',
  'retained_idle',
  'releasing',
]);

function isColabConnected(account: GpuAccount): boolean {
  return account.authorization?.colab?.connected === true
    || account.colab?.status === 'connected'
    || account.colab_status === 'connected';
}

function isDriveConnected(account: GpuAccount): boolean {
  return account.authorization?.drive?.connected === true
    || account.drive?.status === 'connected'
    || account.drive_status === 'connected';
}

export function isAccountBudgetMissing(account: GpuAccount): boolean {
  if (typeof account.budget === 'number') return !Number.isFinite(account.budget);
  if (account.budget && typeof account.budget === 'object') return Object.keys(account.budget).length === 0;
  return account.budget_limit == null;
}

/** Pick Colab automatically whenever real GPU is enabled and a usable account exists. */
export function resolveDefaultProvider(
  settings: { real_enabled?: boolean; offline_mode?: boolean } | null,
  accounts: GpuAccount[],
  selectedAccountId: string | null | undefined,
): Provider {
  const decision = resolveGpuCheckRequest(settings, accounts, selectedAccountId || null, true);
  return decision.provider === 'colab' ? 'colab' : 'mock';
}

/** Extract a concise GPU accelerator label (e.g. A100, L4, T4) for status pills. */
export function shortGpuName(record?: {
  gpu_reported?: string | null;
  runtime_spec_requested?: { accelerator?: string; variant?: string } | Record<string, unknown> | null;
  provider?: string | null;
  prep?: boolean | null;
} | null): string {
  if (!record) return 'Colab GPU';
  if (record.provider === 'mock') return '模拟';
  if (record.prep) return 'CPU';
  const reported = typeof record.gpu_reported === 'string' ? record.gpu_reported.trim() : '';
  if (reported) {
    const known = reported.match(/\b(A100|H100|G4|L4|T4|V100|P100)\b/i);
    if (known) return known[1].toUpperCase();
    return reported.replace(/^(NVIDIA|Tesla)\s+/i, '');
  }
  const spec = record.runtime_spec_requested as Record<string, unknown> | null | undefined;
  const accelerator = typeof spec?.accelerator === 'string' ? spec.accelerator.trim().toUpperCase() : '';
  if (accelerator && accelerator !== 'NONE') return accelerator;
  const variant = typeof spec?.variant === 'string' ? spec.variant.trim().toUpperCase() : '';
  if (variant.includes('CPU')) return 'CPU';
  return 'Colab GPU';
}

/** Derive topbar pill and studio contextual banners from live accounts and Colab VMs. */
export function describeColabRuntime({
  runtime,
  settings,
  accounts,
  instances,
  runtimeChoice,
}: {
  runtime: Provider;
  settings: GpuSettings | null;
  accounts: GpuAccount[];
  instances: GpuInstance[];
  runtimeChoice: Pick<RuntimeChoice, 'accountId' | 'instanceId'>;
}): ColabRuntimeSummary {
  const liveInstances = instances.filter(
    (item) => (item.is_shared || item.provider !== 'mock') && LIVE_INSTANCE_STATES.has(String(item.state || '').toLowerCase()),
  );
  const reusableInstances = liveInstances.filter((item) => instanceReusable(item));
  const pinnedInstance = runtimeChoice.instanceId
    ? liveInstances.find((item) => instanceIdentity(item) === runtimeChoice.instanceId) || null
    : null;
  const shared = liveInstances.filter(item => item.is_shared && item.state !== 'releasing');
  const primaryInstance = pinnedInstance
    || shared.find(instanceReusable) || shared[0]
    || liveInstances.find((item) => String(item.state || '').toLowerCase() === 'busy')
    || reusableInstances[0]
    || liveInstances[0]
    || null;

  const requiresDrive = settings?.storage === 'drive';
  const usableAccounts = accounts.filter(
    (account) => isColabAccountUsable(account) && (!requiresDrive || isDriveConnected(account)),
  );
  const needsDriveAccount = requiresDrive
    ? accounts.find((account) => account.enabled !== false && isColabConnected(account) && !isDriveConnected(account)) || null
    : null;
  const needsAllocationAccount = accounts.find(
    (account) => account.enabled !== false
      && isColabConnected(account)
      && (!requiresDrive || isDriveConnected(account))
      && (account.allow_allocation !== true || isAccountBudgetMissing(account)),
  ) || null;
  const activeAccount = (runtimeChoice.accountId
    ? accounts.find((account) => account.account_id === runtimeChoice.accountId)
    : undefined)
    || usableAccounts[0]
    || accounts.find((account) => isColabAccountQueryable(account))
    || null;

  const realAvailable = Boolean(settings?.real_enabled) && settings?.offline_mode !== true;

  if (primaryInstance?.is_shared) {
    const inst = primaryInstance;
    const queue = inst.queue_depth ? `（排队 ${inst.queue_depth}）` : '';
    return {
      tone: instanceReusable(inst) ? 'warm' : 'busy',
      pillLabel: `共享热机 · ${sharedGpu(inst)} · ${sharedState(inst)}${queue}`,
      pillSub: `已预热 ${inst.warmup?.warmed_workflows?.length || 0} 项 · ${keepaliveLabel(inst)}`,
      liveInstances, reusableInstances, primaryInstance, activeAccount, usableAccounts, needsDriveAccount, needsAllocationAccount,
    };
  }

  if (!realAvailable) {
    return {
      tone: 'mock',
      pillLabel: '离线模拟',
      pillSub: '不扣 CU',
      liveInstances,
      reusableInstances,
      primaryInstance,
      activeAccount,
      usableAccounts,
      needsDriveAccount,
      needsAllocationAccount,
    };
  }

  if (runtime === 'mock' && usableAccounts.length > 0) {
    return {
      tone: 'mock',
      pillLabel: '离线模拟',
      pillSub: '不扣 CU',
      liveInstances,
      reusableInstances,
      primaryInstance,
      activeAccount,
      usableAccounts,
      needsDriveAccount,
      needsAllocationAccount,
    };
  }

  if (usableAccounts.length === 0) {
    if (needsAllocationAccount) {
      return {
        tone: 'attention',
        pillLabel: '需开启分配',
        pillSub: needsAllocationAccount.alias || 'Google 账号',
        liveInstances,
        reusableInstances,
        primaryInstance,
        activeAccount,
        usableAccounts,
        needsDriveAccount,
        needsAllocationAccount,
      };
    }
    if (needsDriveAccount) {
      return {
        tone: 'attention',
        pillLabel: '需连接云盘',
        pillSub: needsDriveAccount.alias || 'Google Drive',
        liveInstances,
        reusableInstances,
        primaryInstance,
        activeAccount,
        usableAccounts,
        needsDriveAccount,
        needsAllocationAccount,
      };
    }
    return {
      tone: 'attention',
      pillLabel: '连接 Colab',
      pillSub: runtime === 'mock' ? '当前为模拟' : '未授权账号',
      liveInstances,
      reusableInstances,
      primaryInstance,
      activeAccount,
      usableAccounts,
      needsDriveAccount,
      needsAllocationAccount,
    };
  }

  const accountAlias = (primaryInstance?.account_id
    && accounts.find((account) => account.account_id === primaryInstance.account_id)?.alias)
    || primaryInstance?.account_alias_snapshot
    || activeAccount?.alias
    || 'Colab 账号';

  if (primaryInstance) {
    const state = String(primaryInstance.state || '').toLowerCase();
    const gpu = shortGpuName(primaryInstance);
    if (state === 'requested' || state === 'allocating') {
      return {
        tone: 'busy',
        pillLabel: '分配 GPU…',
        pillSub: accountAlias,
        liveInstances,
        reusableInstances,
        primaryInstance,
        activeAccount,
        usableAccounts,
        needsDriveAccount,
        needsAllocationAccount,
      };
    }
    if (state === 'busy') {
      return {
        tone: 'busy',
        pillLabel: `${gpu} 运行中`,
        pillSub: accountAlias,
        liveInstances,
        reusableInstances,
        primaryInstance,
        activeAccount,
        usableAccounts,
        needsDriveAccount,
        needsAllocationAccount,
      };
    }
    if (state === 'ready' || state === 'retained_idle') {
      return {
        tone: 'warm',
        pillLabel: `${gpu} 热机就绪`,
        pillSub: accountAlias,
        liveInstances,
        reusableInstances,
        primaryInstance,
        activeAccount,
        usableAccounts,
        needsDriveAccount,
        needsAllocationAccount,
      };
    }
  }

  return {
    tone: 'ready',
    pillLabel: 'Colab 就绪',
    pillSub: accountAlias,
    liveInstances,
    reusableInstances,
    primaryInstance,
    activeAccount,
    usableAccounts,
    needsDriveAccount,
    needsAllocationAccount,
  };
}

/** Detect and clean Google OAuth callback query marker so refreshes return to Creation. */
export function parseOAuthReturnLocation(
  search: string,
  pathname = '/',
  hash = '',
): { justConnected: boolean; cleanUrl: string } {
  const params = new URLSearchParams(search);
  const justConnected = params.get('google') === 'connected';
  if (!justConnected) {
    return { justConnected: false, cleanUrl: `${pathname}${search}${hash}` };
  }
  params.delete('google');
  const nextQuery = params.toString();
  const nextHash = hash === '#google-accounts' ? '' : hash;
  return {
    justConnected: true,
    cleanUrl: `${pathname}${nextQuery ? `?${nextQuery}` : ''}${nextHash}`,
  };
}

/** Build the 4-stage Colab execution progress bar for active jobs on the stage. */
export function colabPipelineSteps(job: Pick<GpuJob, 'state' | 'stage' | 'awaiting_prep'>): ColabPipelineStep[] {
  const state = String(job.state || '').toLowerCase();
  const stage = String(job.stage || '').toLowerCase();
  const warmReuse = stage === 'warm_reuse';

  let activeIndex = 0;
  let allDone = false;

  if (state === 'completed' || state === 'succeeded') {
    allDone = true;
  } else if (stage === 'upload' || state === 'uploading') {
    activeIndex = 3;
  } else if (stage === 'sampling' || state === 'running') {
    activeIndex = 2;
  } else if (
    warmReuse
    || ['restore_env', 'restore_weights', 'restore_runtime', 'restore_loras', 'comfy_start', 'start_comfy'].includes(stage)
    || state === 'preparing'
    || state === 'loading'
  ) {
    activeIndex = 1;
  } else {
    activeIndex = 0;
  }

  const definitions: Array<{ key: ColabPipelineStep['key']; label: string }> = [
    { key: 'allocate', label: job.awaiting_prep ? '准备共享缓存' : '申请 GPU' },
    { key: 'restore', label: warmReuse ? '热机秒复用' : '恢复环境与模型' },
    { key: 'sample', label: 'ComfyUI 采样' },
    { key: 'upload', label: '回传云盘' },
  ];

  return definitions.map((step, index) => ({
    ...step,
    status: allDone || index < activeIndex ? 'done' : index === activeIndex ? 'active' : 'pending',
  }));
}

export interface VideoDurationPreset {
  seconds: number;
  frames: number;
  label: string;
}

const DURATION_SECONDS_CANDIDATES = [3, 5, 8, 10, 15] as const;

/** Derive default task max runtime from the selected workflow manifest within server cap. */
export function resolveDefaultMaxRuntime(manifestMaxMinutes: unknown, runtimeCap: number): number {
  const cap = Math.max(1, Number.isFinite(runtimeCap) && runtimeCap > 0 ? Math.round(runtimeCap) : 30);
  const parsed = Number(manifestMaxMinutes);
  if (Number.isFinite(parsed) && parsed > 0) {
    return Math.max(1, Math.min(Math.round(parsed), cap));
  }
  return Math.min(30, cap);
}

/** Snap friendly second presets (3s..15s) to the workflow's discrete frame step grid. */
export function videoDurationPresets(
  min: number,
  max: number,
  step: number,
  fps = 24,
): VideoDurationPreset[] {
  const safeMin = Math.max(1, Math.round(min));
  const safeMax = Math.max(safeMin, Math.round(max));
  const safeStep = step > 1 ? Math.round(step) : 1;
  const seen = new Set<number>();
  const presets: VideoDurationPreset[] = [];
  for (const seconds of DURATION_SECONDS_CANDIDATES) {
    const target = seconds * fps;
    let frames = safeMin + Math.round((target - safeMin) / safeStep) * safeStep;
    if (frames < safeMin) frames = safeMin;
    if (frames > safeMax || seen.has(frames)) continue;
    seen.add(frames);
    presets.push({ seconds, frames, label: `${seconds}秒` });
  }
  return presets;
}

/** Assign one or more uploaded/selected asset IDs into open parameter slots (or a specific slot). */
export function fillAssetSlots(
  slotKeys: string[],
  currentParams: Record<string, unknown>,
  newAssetIds: string[],
  targetKey?: string,
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...currentParams };
  if (!slotKeys.length || !newAssetIds.length) return next;
  const queue = [...newAssetIds];
  if (targetKey && slotKeys.includes(targetKey)) {
    next[targetKey] = queue.shift();
  }
  for (const assetId of queue) {
    const emptyKey = slotKeys.find((key) => next[key] === undefined || next[key] === null || next[key] === '');
    if (emptyKey) {
      next[emptyKey] = assetId;
    } else {
      break;
    }
  }
  return next;
}

/** Remove an asset from a slot, optionally compacting numbered ref_* slots forward. */
export function removeAndCompactAssetSlot(
  slotKeys: string[],
  currentParams: Record<string, unknown>,
  removeKey: string,
  compact: boolean,
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...currentParams };
  if (!compact) {
    next[removeKey] = '';
    return next;
  }
  const remaining = slotKeys
    .filter((key) => key !== removeKey)
    .map((key) => next[key])
    .filter((value) => value !== undefined && value !== null && value !== '');
  slotKeys.forEach((key, index) => {
    next[key] = remaining[index] ?? '';
  });
  return next;
}

/** Merge project uploaded assets and completed gallery outputs without duplicates, newest first. */
export function mergeProjectReferenceAssets(
  referenceImages: GalleryAsset[],
  galleryOutputs: GalleryAsset[],
  projectId: string,
): GalleryAsset[] {
  if (!projectId) return [];
  const seen = new Set<string>();
  const combined: GalleryAsset[] = [];
  for (const asset of [...galleryOutputs, ...referenceImages]) {
    if (!asset?.id || seen.has(asset.id)) continue;
    if (asset.project_id && asset.project_id !== projectId) continue;
    if (asset.mock || asset.metadata?.mock === true) continue;
    if (!/^(image|video|audio)\//.test(String(asset.mime || ''))) continue;
    seen.add(asset.id);
    combined.push(asset);
  }
  combined.sort((a, b) => String(b.created_at ?? '').localeCompare(String(a.created_at ?? '')));
  return combined;
}

export function swapReferenceTags(prompt: string, a: number, b: number) {
  return prompt.replace(/<Picture (\d+)>|@图(\d+)/g, (tag, native, short) => {
    const index = Number(native ?? short);
    const next = index === a ? b : index === b ? a : index;
    return tag.replace(/\d+/, String(next));
  });
}

export type VideoSlot = 'first_frame' | 'ref_1';

export function videoTarget(workflows: GpuWorkflow[], slot: VideoSlot) {
  const candidates = workflows.filter(wf => wf.state === 'published'
    && parameterList(wf.manifest ?? null).some((p, i) => parameterKey(p, i) === slot && p.type === 'image'));
  return candidates.find(wf => wf.active) ?? candidates[0];
}

/** Drop stale references from saved workflows before counting free video slots. */
export function cleanVideoDraft(draft: Record<string, unknown>, imageIds: Set<string>) {
  const next = { ...draft };
  const refs = Object.keys(draft).filter(key => /^ref_\d+$/.test(key)).sort((a, b) => Number(a.slice(4)) - Number(b.slice(4)));
  const keep: string[] = [];
  for (const key of refs) {
    const id = draft[key];
    if (typeof id === 'string' && imageIds.has(id)) keep.push(id);
    next[key] = '';
  }
  keep.forEach((id, index) => { next[`ref_${index + 1}`] = id; });
  for (const key of ['first_frame', 'last_frame']) {
    if (draft[key] && !imageIds.has(String(draft[key]))) next[key] = '';
  }
  return next;
}

/** A batch either fits as a whole or leaves the draft untouched. */
export function prefillVideo(wf: GpuWorkflow, slot: VideoSlot, draft: Record<string, unknown>, ids: string[]) {
  if (slot === 'first_frame') return { ...draft, first_frame: ids[0] };
  const keys = parameterList(wf.manifest ?? null).map(parameterKey).filter(k => /^ref_[1-6]$/.test(k)).sort();
  const additions = [...new Set(ids)].filter(id => !keys.some(k => draft[k] === id));
  if (keys.filter(k => !draft[k]).length < additions.length) return null;
  return fillAssetSlots(keys, draft, additions);
}
