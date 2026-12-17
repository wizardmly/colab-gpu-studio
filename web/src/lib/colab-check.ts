import type { ComputeSpec } from './gpu-api';
import type { FailureRetryMode, GpuSpecKey } from './v020-types';

export function normalizeRetryMax(mode: FailureRetryMode, rawMax: unknown): number {
  if (mode === 'none') return 0;
  const parsed = rawMax === undefined || rawMax === null ? 5 : Number(rawMax);
  if (!Number.isFinite(parsed)) return 5;
  return parsed < 0 ? -1 : Math.max(0, Math.min(1000, Math.floor(parsed)));
}

export interface GpuSpecOption {
  id: string;
  key: GpuSpecKey;
  label: string;
  source: 'live' | 'preset';
}

export const DEFAULT_COLAB_GPU_SPECS: GpuSpecKey[] = [
  { variant: 'VARIANT_GPU', accelerator: 'L4', shape: 'SHAPE_STANDARD' },
  { variant: 'VARIANT_GPU', accelerator: 'T4', shape: 'SHAPE_HIGHMEM' },
  { variant: 'VARIANT_GPU', accelerator: 'T4', shape: 'SHAPE_STANDARD' },
  { variant: 'VARIANT_GPU', accelerator: 'A100', shape: 'SHAPE_STANDARD' },
  { variant: 'VARIANT_GPU', accelerator: 'A100', shape: 'SHAPE_HIGHMEM' },
  { variant: 'VARIANT_GPU', accelerator: 'G4', shape: 'SHAPE_STANDARD' },
  { variant: 'VARIANT_GPU', accelerator: 'H100', shape: 'SHAPE_STANDARD' },
];

const GPU_SPEC_HINTS: Record<string, string> = {
  'L4:SHAPE_STANDARD': '24GB 显存 · 性价比推荐',
  'T4:SHAPE_HIGHMEM': '16GB 显存 / 51GB 内存',
  'T4:SHAPE_STANDARD': '16GB 显存 / 13GB 内存',
  'A100:SHAPE_STANDARD': '40GB 显存',
  'A100:SHAPE_HIGHMEM': '80GB 显存',
  'G4:SHAPE_STANDARD': 'RTX PRO 6000 · 96GB 显存',
  'H100:SHAPE_STANDARD': '80GB 显存 · 旗舰算力',
};

export function normalizeGpuSpecKey(raw: unknown): GpuSpecKey | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  const inner = obj.key && typeof obj.key === 'object' && !Array.isArray(obj.key)
    ? (obj.key as Record<string, unknown>)
    : obj;
  const variant = String(inner.variant || 'VARIANT_GPU').trim().toUpperCase();
  if (variant !== 'VARIANT_GPU' && variant !== 'GPU') return null;
  const accelerator = String(inner.accelerator || '').trim().toUpperCase();
  if (!accelerator || accelerator === 'NONE') return null;
  const rawShape = String(inner.shape || 'SHAPE_STANDARD').trim().toUpperCase();
  const shape: GpuSpecKey['shape'] = rawShape.includes('HIGH') ? 'SHAPE_HIGHMEM' : 'SHAPE_STANDARD';
  return { variant: 'VARIANT_GPU', accelerator, shape };
}

export function gpuSpecKeyId(key: GpuSpecKey | null | undefined): string {
  if (!key) return '';
  return `${key.accelerator.toUpperCase()}:${key.shape}`;
}

export function formatGpuSpecLabel(key: GpuSpecKey | null | undefined, compact = false): string {
  if (!key) return '指定 GPU';
  const accel = key.accelerator.toUpperCase();
  const shapeLabel = key.shape === 'SHAPE_HIGHMEM' ? '高内存' : '标准内存';
  if (compact) return `${accel} · ${shapeLabel}`;
  const hint = GPU_SPEC_HINTS[gpuSpecKeyId(key)];
  return hint ? `${accel} · ${shapeLabel}（${hint}）` : `${accel} · ${shapeLabel}`;
}

export function buildGpuSpecOptions(
  specs?: ComputeSpec[],
  selected?: GpuSpecKey | null,
): GpuSpecOption[] {
  const liveSpecs = rankColabGpuSpecs(specs || []);
  const options: GpuSpecOption[] = [];
  const seen = new Set<string>();

  if (liveSpecs.length > 0) {
    for (const spec of liveSpecs) {
      const normalized = normalizeGpuSpecKey(spec.key);
      if (!normalized) continue;
      const id = gpuSpecKeyId(normalized);
      if (seen.has(id)) continue;
      seen.add(id);
      options.push({
        id,
        key: normalized,
        label: `${formatGpuSpecLabel(normalized)} · 有申请资格`,
        source: 'live',
      });
    }
  } else {
    for (const key of DEFAULT_COLAB_GPU_SPECS) {
      const id = gpuSpecKeyId(key);
      if (seen.has(id)) continue;
      seen.add(id);
      options.push({
        id,
        key,
        label: formatGpuSpecLabel(key),
        source: 'preset',
      });
    }
  }

  const normalizedSelected = normalizeGpuSpecKey(selected);
  if (normalizedSelected) {
    const id = gpuSpecKeyId(normalizedSelected);
    if (!seen.has(id)) {
      options.push({
        id,
        key: normalizedSelected,
        label: formatGpuSpecLabel(normalizedSelected),
        source: 'preset',
      });
    }
  }
  return options;
}

type ColabAccount = {
  account_id: string;
  enabled?: boolean;
  status?: string;
  allow_allocation?: boolean;
  authorization?: { colab?: { connected?: boolean } };
  colab?: { connected?: boolean; status?: string };
  colab_status?: string;
};

export type GpuCheckRequest =
  | { provider: 'colab'; accountId: string }
  | { provider: 'mock'; accountId: null; reason: 'offline' | 'real_disabled' | 'account_unavailable' };

function colabConnected(account: ColabAccount): boolean {
  return account.authorization?.colab?.connected === true
    || account.colab?.connected === true
    || account.colab?.status === 'connected'
    || account.colab_status === 'connected';
}

/** A connected, enabled identity can perform a read-only spec query. */
export function isColabAccountQueryable(account: ColabAccount): boolean {
  // `status` can describe the account's other OAuth/Drive state.  The Colab
  // discovery endpoint is read-only, so allocation permission and that pool
  // status must not turn a connected Colab account into a mock result.
  return account.enabled !== false && colabConnected(account);
}

/** A real job/smoke also needs the explicit account-pool allocation switch. */
export function isColabAccountUsable(account: ColabAccount): boolean {
  return isColabAccountQueryable(account) && account.allow_allocation === true;
}

/**
 * Resolve the exact provider/account pair for a Colab request.
 * The legacy owner-wide settings.google slot is intentionally not consulted:
 * account-pool OAuth and Colab CLI credentials are account-scoped.
 */
export function resolveGpuCheckRequest(
  settings: { real_enabled?: boolean; offline_mode?: boolean } | null,
  accounts: ColabAccount[],
  selectedAccountId: string | null,
  requireAllocation = false,
): GpuCheckRequest {
  if (settings?.offline_mode === true) {
    return { provider: 'mock', accountId: null, reason: 'offline' };
  }
  if (settings?.real_enabled !== true) {
    return { provider: 'mock', accountId: null, reason: 'real_disabled' };
  }

  const predicate = requireAllocation ? isColabAccountUsable : isColabAccountQueryable;
  const account = selectedAccountId
    ? accounts.find((item) => item.account_id === selectedAccountId)
    : accounts.find(predicate);
  if (!account || !predicate(account)) {
    return { provider: 'mock', accountId: null, reason: 'account_unavailable' };
  }
  return { provider: 'colab', accountId: account.account_id };
}

/** Keep eligible configurations in machine-list order, or match one exact key. */
export function rankColabGpuSpecs(
  specs: ComputeSpec[],
  requestedKey?: Record<string, unknown> | null,
): ComputeSpec[] {
  const keyString = (key: Record<string, unknown>) => JSON.stringify(
    Object.keys(key).sort().map((name) => [name, key[name]]),
  );
  const requested = requestedKey ? keyString(requestedKey) : null;
  const seen = new Set<string>();
  return specs.filter((spec) => {
    if (spec.eligible !== true || !spec.key || typeof spec.key !== 'object' || Array.isArray(spec.key)) return false;
    const key = spec.key as Record<string, unknown>;
    if (key.variant !== 'VARIANT_GPU' && key.variant !== 'GPU') return false;
    const identity = keyString(key);
    if ((requested !== null && identity !== requested) || seen.has(identity)) return false;
    seen.add(identity);
    return true;
  });
}

export function selectEligibleColabGpuSpec(
  specs: ComputeSpec[],
  fallbackKey?: Record<string, unknown> | null,
): ComputeSpec | null {
  return rankColabGpuSpecs(specs, fallbackKey)[0] || null;
}
