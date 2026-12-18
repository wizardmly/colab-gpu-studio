import type { SharedInstanceFields } from './v020-types';

export type InstanceChoice = {
  accountId?: string | null;
  instanceId?: string | null;
  queueMode?: 'queue' | 'new_instance';
};

export type InstanceSnapshot = SharedInstanceFields & {
  provider?: string;
  id?: string;
  instance_id?: string;
  state?: string | null;
  account_id?: string | null;
  current_job_id?: string | null;
  instance_label?: string | null;
  label?: string | null;
  gpu_reported?: string | null;
  manual_stop_requested?: boolean;
  runtime_deleted?: boolean;
};

export type SubmissionDecision = {
  ok: boolean;
  allocation: 'auto' | 'existing' | 'reuse_instance';
  accountId: string | null;
  instanceId: string | null;
  queueMode: 'queue' | 'new_instance';
  message: string;
  machineLabel: string;
};

const REUSABLE = new Set(['ready', 'retained_idle']);
const QUEUEABLE = new Set(['requested', 'allocating', 'preparing', 'loading', 'ready', 'busy', 'running', 'retained_idle']);

export function canManageInstance(instance: SharedInstanceFields, isAdmin: boolean): boolean {
  return instance.can_manage !== false && (!instance.is_shared || isAdmin === true);
}

export function instancePollInterval(instances: InstanceSnapshot[]) {
  return instances.some(item => item.is_shared && ['requested', 'allocating', 'warming', 'draining', 'releasing'].includes(item.state || ''))
    ? 3000 : 5000;
}

export function instanceIdentity(instance: InstanceSnapshot): string {
  return instance.id || instance.instance_id || '';
}

export function instanceReusable(instance: InstanceSnapshot | null | undefined): boolean {
  if (!instance) return false;
  const state = String(instance.state || '').toLowerCase();
  if (!REUSABLE.has(state)) return false;
  if (instance.busy || instance.current_job_id) return false;
  return true;
}

export function instanceQueueable(instance: InstanceSnapshot | null | undefined): boolean {
  if (!instance) return false;
  if (instance.manual_stop_requested || instance.runtime_deleted) return false;
  const state = String(instance.state || '').toLowerCase();
  if (instance.is_shared) {
    return ['ready', 'retained_idle', 'busy', 'warming'].includes(state)
      && !instance.dirty_state && (instance.keepalive_policy?.remaining_seconds ?? Infinity) > 0;
  }
  return QUEUEABLE.has(state);
}

export function instanceMachineLabel(instance: InstanceSnapshot | null | undefined): string {
  if (!instance) return '未选择';
  const name = instance.instance_label || instance.label || instanceIdentity(instance).slice(0, 8) || '机器';
  const gpu = instance.gpu_reported ? ` · ${instance.gpu_reported}` : '';
  const state = instance.state ? ` · ${instance.state}` : '';
  return `${name}${gpu}${state}`;
}

/**
 * A stale or released machine must not be submitted, and must not be silently
 * replaced by another account. A live busy machine may be locked for serial
 * queue handoff unless the user explicitly requested a new machine.
 */
export function resolveInstanceSubmission(choice: InstanceChoice, instances: InstanceSnapshot[]): SubmissionDecision {
  const accountId = choice.accountId || null;
  const queueMode: 'queue' | 'new_instance' = choice.queueMode === 'new_instance' ? 'new_instance' : 'queue';
  if (queueMode === 'new_instance') {
    return {
      ok: true,
      allocation: 'auto',
      accountId,
      instanceId: null,
      queueMode,
      message: '',
      machineLabel: '新开机器',
    };
  }
  const instanceId = choice.instanceId || null;
  if (!instanceId) {
    return {
      ok: true,
      allocation: 'auto',
      accountId,
      instanceId: null,
      queueMode,
      message: '',
      machineLabel: '自动分配',
    };
  }
  const selected = instances.find((instance) => instanceIdentity(instance) === instanceId) || null;
  if (instanceQueueable(selected) && selected) {
    // Mock pool IDs are not UUIDs and cannot be sent as job account pins.
    const owner = selected.is_shared && selected.provider === 'mock' ? null : selected.account_id || null;
    if (accountId && owner && accountId !== owner) {
      return {
        ok: false,
        allocation: 'auto',
        accountId,
        instanceId: null,
        queueMode,
        machineLabel: instanceMachineLabel(selected),
        message: '所选机器不属于当前账号。这次没有提交任务，也没有改用其他账号。请改选这台机器对应的账号，或清空机器后重新确认。',
      };
    }
    return {
      ok: true,
      allocation: selected.is_shared ? 'reuse_instance' : 'existing',
      accountId: selected.is_shared ? owner : accountId || owner,
      instanceId,
      queueMode,
      message: '',
      machineLabel: instanceMachineLabel(selected),
    };
  }
  const keptAccount = accountId || selected?.account_id || null;
  return {
    ok: false,
    allocation: 'auto',
    accountId: keptAccount,
    instanceId: null,
    queueMode,
    machineLabel: selected ? instanceMachineLabel(selected) : '已失效的机器',
    message: keptAccount
      ? '所选 GPU 机器已释放或不能复用。这次没有提交任务，也没有换账号。请再点一次确认，按当前账号自动分配机器，或另选一台可用机器。'
      : '所选 GPU 机器已释放或不能复用。这次没有提交任务。请先选定账号，或再点一次确认后按已授权账号自动分配。',
  };
}
