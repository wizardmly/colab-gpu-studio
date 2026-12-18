import { sharedGpu, sharedIncompatibility, sharedState, type SharedWorkflow } from '../lib/shared-instance';
import { isColabAccountUsable } from '../lib/colab-check';
import { lifecycleLabels } from './ColabRuntimeBar';
import type { ReactNode } from 'react';
import { RuntimePolicyFields } from './RuntimePolicyFields';
import type { ComputeSpec, Provider } from '../lib/gpu-api';
import { instanceIdentity, instanceMachineLabel, instanceQueueable, instanceReusable } from '../lib/instance-submission';
import type { FailureRetryMode, GpuSelectionMode, GpuSpecKey } from '../lib/v020-types';
import type { GpuAccount, GpuInstance } from './AccountDirectory';
import { formatInstanceTime } from '../lib/instance-time';
import { gpuLabel } from '../lib/gpu-label';
import styles from './v020.module.css';

export type RuntimeLifecycle = 'save' | 'batch' | 'smart' | 'retain';

export interface RuntimeSelectionValue {
  accountId: string | null;
  instanceId: string | null;
  lifecycle: RuntimeLifecycle;
  retainIdleMinutes: number;
  gpuSelection?: GpuSelectionMode;
  requestedSpec?: GpuSpecKey | null;
  queueMode?: 'queue' | 'new_instance';
  failureRetry?: FailureRetryMode;
  failureRetryMax?: number;
}

export interface RuntimeSelectionProps {
  value: RuntimeSelectionValue;
  accounts: GpuAccount[];
  instances: GpuInstance[];
  provider: Provider;
  workflow?: SharedWorkflow;
  specs?: ComputeSpec[];
  loadingCheck?: boolean;
  onCheckGpu?: () => void;
  onChange: (value: RuntimeSelectionValue) => void;
  idPrefix?: string;
  retryTimeout?: ReactNode;
}

function accountStatus(account: GpuAccount): string {
  return account.status || 'unknown';
}

function instanceId(instance: GpuInstance): string {
  return instanceIdentity(instance);
}

export function isAccountSelectable(account: GpuAccount): boolean {
  return accountStatus(account) === 'connected' && isColabAccountUsable(account)
    && account.disabled !== true && account.authorized !== false && account.connected !== false
    && account.provider !== 'mock' && !account.is_mock && account.canAssign !== false;
}

function instanceLabel(instance: GpuInstance): string {
  const cutoff = instance.hard_deadline_at || instance.idle_deadline_at;
  return `${instance.instance_label || instance.label || instanceId(instance)} · ${gpuLabel(instance)} · ${instance.state || '状态未知'}${cutoff ? ` · 截止 ${formatInstanceTime(cutoff)}` : ''}`;
}

export function RuntimeSelection({
  value,
  accounts,
  instances,
  provider, workflow,
  specs,
  loadingCheck,
  onCheckGpu,
  onChange,
  retryTimeout,
  idPrefix = 'runtime',
}: RuntimeSelectionProps) {
  const retainId = idPrefix === 'runtime' ? 'retain-idle-minutes' : `${idPrefix}-retain-idle-minutes`;
  const queueMode = value.queueMode === 'new_instance' ? 'new_instance' : 'queue';
  const selectedAccount = accounts.find((account) => account.account_id === value.accountId);
  const shared = instances.filter(item => item.is_shared && item.provider === provider
    && (instanceQueueable(item) || instanceId(item) === value.instanceId));
  const sameAccount = instances.filter(instance => !instance.is_shared && (!value.accountId || instance.account_id === value.accountId));
  const queueableInstances = sameAccount.filter((instance) => instanceQueueable(instance));
  const staleInstance = value.instanceId ? sameAccount.find((instance) => instanceId(instance) === value.instanceId && !instanceQueueable(instance)) : undefined;
  const candidateInstances = staleInstance ? [...queueableInstances, staleInstance] : queueableInstances;
  const selectedInstance = [...shared, ...candidateInstances].find((instance) => instanceId(instance) === value.instanceId);
  const hasAccounts = accounts.some(isAccountSelectable);
  const accountReason = hasAccounts ? '' : shared.length && queueMode === 'queue' ? '共享热机可直接使用，无需指定账号。'
    : !accounts.length ? '尚未加载账号。' : '暂无可调度账号，请联系管理员完成授权并加入自动调度池。';
  const sharedOnly = selectedInstance?.is_shared || (!hasAccounts && !candidateInstances.length && shared.length > 0 && queueMode === 'queue');
  const sharedReason = selectedInstance?.is_shared ? sharedIncompatibility(selectedInstance, workflow) : '';
  const instanceReason = sharedReason || (queueMode !== 'new_instance' && value.instanceId && (!selectedInstance || !instanceQueueable(selectedInstance))
    ? '所选机器已释放或不能复用。提交前会停下来，不会静默改用其他账号。'
    : '');

  function update(patch: Partial<RuntimeSelectionValue>) {
    onChange({ ...value, ...patch });
  }

  function changeAccount(accountId: string) {
    update({ accountId: accountId || null, instanceId: null });
  }

  const accountField = (
    <div className={styles.selectionRow}>
      <label htmlFor={`${idPrefix}-account`}>账号
        <select id={`${idPrefix}-account`} value={value.accountId || ''} onChange={(event) => changeAccount(event.target.value)} disabled={!hasAccounts}>
          <option value="">自动选择已启用账号</option>
          {value.accountId && !selectedAccount && <option value={value.accountId} disabled>原账号已不可用</option>}
          {accounts.map(account => {
            const selectable = isAccountSelectable(account);
            return <option key={account.account_id} value={account.account_id} disabled={!selectable}>
              {account.alias || account.account_id} · {selectable ? '可用' : '不可用'}
            </option>;
          })}
        </select>
      </label>
      {accountReason && <span className={styles.selectionHint}>{accountReason}</span>}
    </div>
  );
  const advanced = (
    <>
      <div className={styles.selectionRow}>
        <label htmlFor={`${idPrefix}-queue-mode`}>并发与排队策略
          <select
            id={`${idPrefix}-queue-mode`}
            value={queueMode}
            onChange={(event) => {
              const next = event.target.value === 'new_instance' ? 'new_instance' : 'queue';
              update({ queueMode: next, ...(next === 'new_instance' ? { instanceId: null } : {}) });
            }}
          >
            <option value="queue">按机型串行排队 · 自动接力热机（默认）</option>
            <option value="new_instance">新开机器并行跑（不等前序任务）</option>
          </select>
        </label>
        <span className={styles.selectionHint}>
          {queueMode === 'new_instance'
            ? '当前账号有任务时也会尝试新开一台 VM 并行执行。'
            : '机器忙碌时自动排队，前一个任务完成后接着运行。'}
        </span>
      </div>
      <div className={styles.selectionRow}>
        <label htmlFor={`${idPrefix}-instance`}>机器
          <select
            id={`${idPrefix}-instance`}
            value={queueMode === 'new_instance' ? '' : (value.instanceId || '')}
            onChange={(event) => {
              const id = event.target.value;
              const machine = shared.find(item => instanceId(item) === id);
              update({ instanceId: id || null, queueMode: 'queue',
                ...(machine ? { accountId: machine.account_id || null } : {}) });
            }}
            disabled={queueMode === 'new_instance' || (!shared.length && !candidateInstances.length && Boolean(value.accountId))}
          >
            <option value="">自动分配兼容机器</option>
            {shared.length > 0 && <optgroup label="团队共享保活热机">
              {shared.map(inst => {
                const reason = sharedIncompatibility(inst, workflow);
                const hit = inst.warmup?.warmed_workflows?.includes(workflow?.workflow_key || '');
                return <option key={instanceId(inst)} value={instanceId(inst)} disabled={!!reason || !instanceQueueable(inst)}>
                  {inst.instance_label || instanceId(inst).slice(0, 8)} · {sharedGpu(inst)} · {sharedState(inst)} · {hit ? '已预热' : '未预热'} · {reason || '兼容'}
                </option>;
              })}
            </optgroup>}
            {candidateInstances.map((instance) => {
              const qOk = instanceQueueable(instance);
              const rOk = instanceReusable(instance);
              return (
                <option key={instanceId(instance)} value={instanceId(instance)} disabled={!qOk}>
                  {!qOk
                    ? `${instanceMachineLabel(instance)} · 不能复用`
                    : rOk
                      ? `${instanceLabel(instance)} · 空闲可立即复用`
                      : `${instanceLabel(instance)} · 运行中（选定后排队接力）`}
                </option>
              );
            })}
          </select>
        </label>
        {selectedAccount && <span className={styles.selectionHint}>当前账号：{selectedAccount.alias}。指定机器时不会静默切换到其他账号。</span>}
        {provider === 'colab' && selectedInstance && !instanceReason && (
          <span className={styles.selectionHint}>已锁定这台机器的 GPU。要更改 GPU 配置，请先选择「自动分配兼容机器」。</span>
        )}
        {instanceReason && <span className={styles.selectionHint}>{instanceReason}</span>}
      </div>
      {sharedOnly ? <span className={styles.selectionHint}>共享热机由管理员统一保活。</span> : <>
      <div className={styles.selectionRow}>
        <label htmlFor={`${idPrefix}-lifecycle`}>任务完成后的策略
          <select id={`${idPrefix}-lifecycle`} value={value.lifecycle} onChange={(event) => update({ lifecycle: event.target.value as RuntimeLifecycle })}>
            {(Object.keys(lifecycleLabels) as RuntimeLifecycle[]).map((lifecycle) => <option key={lifecycle} value={lifecycle}>{lifecycleLabels[lifecycle]}</option>)}
          </select>
        </label>
      </div>
      {(value.lifecycle === 'smart' || value.lifecycle === 'retain') && <div className={styles.selectionRow}>
        <label htmlFor={retainId}>空闲保留时间（分钟）
          <input id={retainId} type="number" min={1} max={30} step={1} value={value.retainIdleMinutes} onChange={(event) => update({ retainIdleMinutes: Math.max(1, Math.min(30, Number(event.target.value) || 1)) })} />
        </label>
        <p className={styles.cuHint}>保留期间仍累计估算 CU，达到服务器时限后自动释放。</p>
      </div>}
      </>}
      {provider === 'colab' && (
        <RuntimePolicyFields value={value} onChange={onChange} idPrefix={idPrefix}
          specs={specs} loadingCheck={loadingCheck} onCheckGpu={onCheckGpu} />
      )}
    </>
  );

  const showAccount = accounts.length > 1 || Boolean(value.accountId && (!selectedAccount || !isAccountSelectable(selectedAccount)));
  if (retryTimeout) return (
    <section className={styles.selection} aria-label="重试运行设置">
      {showAccount && accountField}
      <details className="foldable">
        <summary>更多运行设置（默认沿用上次）</summary>
        <div className="foldContent">
          {!showAccount && accountField}
          {advanced}
          {retryTimeout}
        </div>
      </details>
    </section>
  );

  return (
    <section className={styles.selection} aria-label="运行选择">
      <div className={styles.selectionPanel}>
        <h3>选择账号与机器</h3>
        {accountField}
        {advanced}
        {provider === 'mock' && <p className={styles.selectionHint}>离线模拟仅供预览，不会启动真实 GPU 或消耗 CU。</p>}
      </div>
    </section>
  );
}
