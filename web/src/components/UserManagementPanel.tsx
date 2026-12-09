import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { KeyRound, Plus, RefreshCw, Shield, Square, Trash2, UserCheck, UserX, Users } from 'lucide-react';
import {
  apiMessage,
  createAdminUser,
  deleteAdminUser,
  getAdminComputeOverview,
  listAdminUsers,
  resetAdminUserPassword,
  stopAdminUserJobs,
  updateAdminUser,
  type AdminComputeOverview,
  type AdminUserRecord,
  type ComputePolicy,
} from '../lib/gpu-api';
import type { GpuAccount } from './AccountDirectory';
import { Card } from './ui';
import { cuNumber } from '../lib/ui-helpers';
import styles from '../gpu.module.css';

interface PolicyDraft {
  allow_real_gpu: boolean;
  account_access: 'all' | 'assigned' | 'none';
  allowed_account_ids: string[];
  daily_units: string;
  monthly_units: string;
  max_job_units: string;
  max_runtime_minutes: string;
  max_concurrent_instances: string;
}

function emptyPolicyDraft(): PolicyDraft {
  return {
    allow_real_gpu: true,
    account_access: 'assigned',
    allowed_account_ids: [],
    daily_units: '',
    monthly_units: '',
    max_job_units: '',
    max_runtime_minutes: '',
    max_concurrent_instances: '1',
  };
}

function draftFromPolicy(policy?: ComputePolicy): PolicyDraft {
  return {
    allow_real_gpu: policy?.allow_real_gpu !== false,
    account_access: policy?.account_access || 'assigned',
    allowed_account_ids: [...(policy?.allowed_account_ids || [])],
    daily_units: policy?.daily_units == null ? '' : String(policy.daily_units),
    monthly_units: policy?.monthly_units == null ? '' : String(policy.monthly_units),
    max_job_units: policy?.max_job_units == null ? '' : String(policy.max_job_units),
    max_runtime_minutes: policy?.max_runtime_minutes == null ? '' : String(policy.max_runtime_minutes),
    max_concurrent_instances: policy?.max_concurrent_instances == null ? '' : String(policy.max_concurrent_instances),
  };
}

function parseOptionalNumber(raw: string): number | null {
  const text = raw.trim();
  if (!text) return null;
  const num = Number(text);
  if (!Number.isFinite(num)) throw new Error('算力配额必须是有效数字。');
  return num;
}

function toPolicyPayload(draft: PolicyDraft, isSuperAdmin: boolean): Partial<ComputePolicy> {
  return {
    allow_real_gpu: isSuperAdmin ? true : draft.allow_real_gpu,
    account_access: isSuperAdmin ? 'all' : draft.allow_real_gpu ? draft.account_access : 'none',
    allowed_account_ids: draft.allowed_account_ids,
    daily_units: parseOptionalNumber(draft.daily_units),
    monthly_units: parseOptionalNumber(draft.monthly_units),
    max_job_units: parseOptionalNumber(draft.max_job_units),
    max_runtime_minutes: parseOptionalNumber(draft.max_runtime_minutes),
    max_concurrent_instances: parseOptionalNumber(draft.max_concurrent_instances),
  };
}

function accountAccessLabel(policy?: ComputePolicy, accounts: GpuAccount[] = []): string {
  if (!policy || policy.allow_real_gpu === false || policy.account_access === 'none') return '仅离线模拟（关闭真实 GPU）';
  if (policy.account_access === 'all') return `全部可用 Google 账号池（共 ${accounts.length} 个）`;
  const ids = policy.allowed_account_ids || [];
  if (!ids.length) return '指定账号（尚未分配）';
  const names = ids.map((id) => accounts.find((a) => a.account_id === id)?.alias || id.slice(0, 8));
  return `指定账号：${names.join('、')}`;
}

export function UserManagementPanel({ accounts = [] }: { accounts?: GpuAccount[] }) {
  const [users, setUsers] = useState<AdminUserRecord[]>([]);
  const [overview, setOverview] = useState<AdminComputeOverview | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const [showCreate, setShowCreate] = useState(false);
  const [newUsername, setNewUsername] = useState('');
  const [newDisplayName, setNewDisplayName] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newPolicy, setNewPolicy] = useState<PolicyDraft>(() => emptyPolicyDraft());

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editDisplayName, setEditDisplayName] = useState('');
  const [editPolicy, setEditPolicy] = useState<PolicyDraft>(() => emptyPolicyDraft());

  const [resetId, setResetId] = useState<string | null>(null);
  const [resetPasswordText, setResetPasswordText] = useState('');
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const [userList, ov] = await Promise.all([listAdminUsers(), getAdminComputeOverview()]);
      setUsers(userList);
      setOverview(ov);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  function toggleAccount(draft: PolicyDraft, setDraft: (next: PolicyDraft) => void, accountId: string) {
    const exists = draft.allowed_account_ids.includes(accountId);
    const nextIds = exists
      ? draft.allowed_account_ids.filter((id) => id !== accountId)
      : [...draft.allowed_account_ids, accountId];
    setDraft({ ...draft, allowed_account_ids: nextIds });
  }

  async function handleCreate(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy('create');
    setError('');
    setNotice('');
    try {
      const created = await createAdminUser({
        username: newUsername.trim(),
        display_name: newDisplayName.trim() || newUsername.trim(),
        password: newPassword,
        enabled: true,
        compute_policy: toPolicyPayload(newPolicy, false),
      });
      setUsers((curr) => [...curr, created]);
      setNewUsername('');
      setNewDisplayName('');
      setNewPassword('');
      setNewPolicy(emptyPolicyDraft());
      setShowCreate(false);
      setNotice(`已创建用户「${created.username}」，并为其自动初始化独立默认项目。`);
      void getAdminComputeOverview().then(setOverview).catch(() => undefined);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  function startEdit(user: AdminUserRecord) {
    setEditingId(user.id);
    setEditDisplayName(user.display_name || user.username);
    setEditPolicy(draftFromPolicy(user.compute_policy));
    setResetId(null);
    setConfirmDeleteId(null);
    setError('');
    setNotice('');
  }

  async function handleSaveEdit(user: AdminUserRecord, event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(`edit:${user.id}`);
    setError('');
    setNotice('');
    try {
      const updated = await updateAdminUser(user.id, {
        display_name: editDisplayName.trim() || user.username,
        compute_policy: toPolicyPayload(editPolicy, Boolean(user.is_super_admin)),
      });
      setUsers((curr) => curr.map((item) => (item.id === user.id ? updated : item)));
      setEditingId(null);
      setNotice(`已更新用户「${updated.username}」的算力资源分配。`);
      void getAdminComputeOverview().then(setOverview).catch(() => undefined);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  async function handleToggleEnabled(user: AdminUserRecord) {
    if (busy || user.is_super_admin) return;
    setBusy(`toggle:${user.id}`);
    setError('');
    setNotice('');
    try {
      const nextEnabled = user.enabled === false;
      const updated = await updateAdminUser(user.id, { enabled: nextEnabled });
      setUsers((curr) => curr.map((item) => (item.id === user.id ? updated : item)));
      setNotice(nextEnabled ? `已重新启用用户「${user.username}」。` : `已停用用户「${user.username}」并立即吊销其登录态。`);
      void getAdminComputeOverview().then(setOverview).catch(() => undefined);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  async function handleResetPassword(user: AdminUserRecord, event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(`reset:${user.id}`);
    setError('');
    setNotice('');
    try {
      await resetAdminUserPassword(user.id, resetPasswordText);
      setResetId(null);
      setResetPasswordText('');
      setNotice(`已重置用户「${user.username}」的登录密码，旧会话已全部失效。`);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  async function handleStopUserJobs(user: AdminUserRecord) {
    if (busy) return;
    setBusy(`stop:${user.id}`);
    setError('');
    setNotice('');
    try {
      const res = await stopAdminUserJobs(user.id);
      setNotice(`已取消用户「${user.username}」的 ${res.cancelled} 个进行中任务。`);
      await refresh();
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  async function handleDeleteUser(user: AdminUserRecord) {
    if (busy || user.is_super_admin) return;
    setBusy(`delete:${user.id}`);
    setError('');
    setNotice('');
    try {
      await deleteAdminUser(user.id);
      setUsers((curr) => curr.filter((item) => item.id !== user.id));
      setConfirmDeleteId(null);
      setNotice(`已删除用户「${user.username}」。`);
      void getAdminComputeOverview().then(setOverview).catch(() => undefined);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy('');
    }
  }

  function renderPolicyFields(draft: PolicyDraft, setDraft: (next: PolicyDraft) => void, isSuperAdmin: boolean) {
    return (
      <div className={styles.stack}>
        {!isSuperAdmin && (
          <>
            <label style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <input
                type="checkbox"
                checked={draft.allow_real_gpu}
                onChange={(e) => setDraft({
                  ...draft,
                  allow_real_gpu: e.target.checked,
                  account_access: e.target.checked ? (draft.account_access === 'none' ? 'assigned' : draft.account_access) : 'none',
                })}
              />
              <span>允许申请真实 Colab GPU 算力</span>
            </label>

            {draft.allow_real_gpu && (
              <div className="field">
                <label>Google 账号池分配方式</label>
                <select
                  value={draft.account_access}
                  onChange={(e) => setDraft({ ...draft, account_access: e.target.value as 'all' | 'assigned' | 'none' })}
                >
                  <option value="assigned">仅限下方勾选的指定 Google 账号</option>
                  <option value="all">允许使用全部已启用的 Google 账号池</option>
                  <option value="none">暂不分配 Google 账号（仅离线模拟）</option>
                </select>
              </div>
            )}

            {draft.allow_real_gpu && draft.account_access === 'assigned' && (
              <div className="field">
                <label>可使用的 Google 账号（用户各自独立申请实例，互不共享机器）</label>
                {accounts.length === 0 ? (
                  <p className="muted small">暂未接入 Google 账号，请先在「Google 账号设置」连接账号后再分配。</p>
                ) : (
                  <div style={{ display: 'grid', gap: 6 }}>
                    {accounts.map((acct) => {
                      const checked = draft.allowed_account_ids.includes(acct.account_id);
                      const colabOk = Boolean(acct.authorization?.colab?.connected);
                      const driveOk = Boolean(acct.authorization?.drive?.connected);
                      return (
                        <label
                          key={acct.account_id}
                          style={{
                            display: 'flex',
                            alignItems: 'center',
                            justifyContent: 'space-between',
                            gap: 8,
                            padding: '6px 10px',
                            border: '1px solid var(--line)',
                            borderRadius: 'var(--r-sm)',
                            background: 'var(--bg)',
                          }}
                        >
                          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={() => toggleAccount(draft, setDraft, acct.account_id)}
                            />
                            <strong>{acct.alias}</strong>
                          </span>
                          <small className="muted">
                            {colabOk ? 'Colab 已连' : 'Colab 未连'} · {driveOk ? 'Drive 已连' : 'Drive 未连'}
                            {acct.allow_allocation ? '' : ' · 未开启分配'}
                          </small>
                        </label>
                      );
                    })}
                  </div>
                )}
              </div>
            )}
          </>
        )}

        <div className={styles.grid2}>
          <div className="field">
            <label>每日 CU 配额上限（留空用全局 {overview?.global_limits?.daily_units ?? '-'}）</label>
            <input
              type="number"
              min="0"
              step="0.5"
              placeholder="沿用全局"
              value={draft.daily_units}
              onChange={(e) => setDraft({ ...draft, daily_units: e.target.value })}
            />
          </div>
          <div className="field">
            <label>每月 CU 配额上限（留空用全局 {overview?.global_limits?.monthly_units ?? '-'}）</label>
            <input
              type="number"
              min="0"
              step="1"
              placeholder="沿用全局"
              value={draft.monthly_units}
              onChange={(e) => setDraft({ ...draft, monthly_units: e.target.value })}
            />
          </div>
          <div className="field">
            <label>单任务 CU 上限（留空用全局 {overview?.global_limits?.max_job_units ?? '-'}）</label>
            <input
              type="number"
              min="0.1"
              step="0.5"
              placeholder="沿用全局"
              value={draft.max_job_units}
              onChange={(e) => setDraft({ ...draft, max_job_units: e.target.value })}
            />
          </div>
          <div className="field">
            <label>单任务最长分钟（留空用全局 {overview?.global_limits?.max_runtime_minutes ?? '-'}）</label>
            <input
              type="number"
              min="1"
              max="1440"
              step="1"
              placeholder="沿用全局"
              value={draft.max_runtime_minutes}
              onChange={(e) => setDraft({ ...draft, max_runtime_minutes: e.target.value })}
            />
          </div>
        </div>
        <div className="field">
          <label>并发 GPU 实例上限（留空不单独限制）</label>
          <input
            type="number"
            min="1"
            max="100"
            step="1"
            placeholder="例如：1"
            value={draft.max_concurrent_instances}
            onChange={(e) => setDraft({ ...draft, max_concurrent_instances: e.target.value })}
          />
        </div>
      </div>
    );
  }

  return (
    <div className={styles.stack}>
      <Card
        icon={<Shield size={17} strokeWidth={1.6} aria-hidden />}
        title="多用户算力池总览"
        aside={(
          <button type="button" className="button secondary small" disabled={loading} onClick={() => void refresh()}>
            <RefreshCw size={13} aria-hidden />{loading ? '刷新中…' : '刷新'}
          </button>
        )}
      >
        <div className={styles.grid2}>
          <div className={styles.statBox}>
            <small className="muted">启用用户 / 总用户</small>
            <strong>{overview ? `${overview.enabled_users} / ${overview.total_users}` : '—'}</strong>
          </div>
          <div className={styles.statBox}>
            <small className="muted">可分配 Google 账号</small>
            <strong>{overview ? `${overview.allocatable_accounts} / ${overview.total_accounts}` : '—'}</strong>
          </div>
          <div className={styles.statBox}>
            <small className="muted">全站活跃 GPU 实例</small>
            <strong>{overview ? overview.active_instances : '—'}</strong>
          </div>
          <div className={styles.statBox}>
            <small className="muted">全站进行中任务</small>
            <strong>{overview ? overview.active_jobs : '—'}</strong>
          </div>
        </div>
        <p className="muted small">
          用户之间严格隔离项目、提示词、素材、作品、任务与运行实例；已发布模型、工作流与 Drive 模型缓存全站共享，每个用户仅使用管理员分配给其的 Google 账号与算力配额。
        </p>
      </Card>

      <Card
        icon={<Users size={17} strokeWidth={1.6} aria-hidden />}
        title="用户管理与算力资源分配"
        aside={(
          <button
            type="button"
            className="button small"
            onClick={() => {
              setShowCreate((curr) => !curr);
              setError('');
              setNotice('');
            }}
          >
            <Plus size={14} aria-hidden />{showCreate ? '收起表单' : '新建用户'}
          </button>
        )}
      >
        {error && <p className="status error" role="alert">{error}</p>}
        {notice && <p className="status" role="status">{notice}</p>}

        {showCreate && (
          <form
            className={styles.stack}
            onSubmit={handleCreate}
            style={{
              padding: 12,
              border: '1px solid var(--line-strong)',
              borderRadius: 'var(--r-md)',
              background: 'var(--card-2)',
            }}
          >
            <strong>创建独立用户账号</strong>
            <div className={styles.grid2}>
              <div className="field">
                <label htmlFor="new-user-username">用户名（登录凭证）</label>
                <input
                  id="new-user-username"
                  required
                  minLength={2}
                  maxLength={64}
                  placeholder="例如：alice"
                  value={newUsername}
                  onChange={(e) => setNewUsername(e.target.value)}
                />
              </div>
              <div className="field">
                <label htmlFor="new-user-display">显示名称</label>
                <input
                  id="new-user-display"
                  maxLength={80}
                  placeholder="例如：Alice"
                  value={newDisplayName}
                  onChange={(e) => setNewDisplayName(e.target.value)}
                />
              </div>
            </div>
            <div className="field">
              <label htmlFor="new-user-password">初始密码（至少 6 位）</label>
              <input
                id="new-user-password"
                type="password"
                required
                minLength={6}
                maxLength={1024}
                placeholder="请输入初始登录密码"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
              />
            </div>

            {renderPolicyFields(newPolicy, setNewPolicy, false)}

            <div className="actions">
              <button type="button" className="button secondary small" onClick={() => setShowCreate(false)}>取消</button>
              <button type="submit" className="button small" disabled={busy === 'create'}>
                {busy === 'create' ? '创建中…' : '确认创建用户'}
              </button>
            </div>
          </form>
        )}

        <div className={styles.stack}>
          {users.map((user) => {
            const isEditing = editingId === user.id;
            const isResetting = resetId === user.id;
            const isConfirmDelete = confirmDeleteId === user.id;
            const policy = user.compute_policy;
            return (
              <article
                key={user.id}
                className={styles.stack}
                style={{
                  padding: 12,
                  border: '1px solid var(--line)',
                  borderRadius: 'var(--r-md)',
                  background: 'var(--bg)',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8, flexWrap: 'wrap' }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                    <strong>{user.display_name || user.username}</strong>
                    <span className="muted small">@{user.username}</span>
                    <span className={`pill ${user.is_super_admin ? 'solid' : ''}`}>
                      {user.is_super_admin ? '超级管理员' : '普通用户'}
                    </span>
                    <span className="pill" data-state={user.enabled === false ? 'failed' : 'active'}>
                      {user.enabled === false ? '已停用' : '启用中'}
                    </span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <button
                      type="button"
                      className="button secondary small"
                      onClick={() => (isEditing ? setEditingId(null) : startEdit(user))}
                    >
                      {isEditing ? '收起编辑' : '配额与账号'}
                    </button>
                    <button
                      type="button"
                      className="button secondary small"
                      onClick={() => {
                        setResetId(isResetting ? null : user.id);
                        setResetPasswordText('');
                        setEditingId(null);
                      }}
                    >
                      <KeyRound size={13} aria-hidden />重置密码
                    </button>
                    {!user.is_super_admin && (
                      <button
                        type="button"
                        className="button secondary small"
                        disabled={busy === `toggle:${user.id}`}
                        onClick={() => void handleToggleEnabled(user)}
                      >
                        {user.enabled === false ? <><UserCheck size={13} aria-hidden />启用</> : <><UserX size={13} aria-hidden />停用</>}
                      </button>
                    )}
                    {user.stats.active_jobs > 0 && (
                      <button
                        type="button"
                        className="button danger small"
                        disabled={busy === `stop:${user.id}`}
                        onClick={() => void handleStopUserJobs(user)}
                      >
                        <Square size={12} aria-hidden />停止其任务 ({user.stats.active_jobs})
                      </button>
                    )}
                    {!user.is_super_admin && (
                      <button
                        type="button"
                        className="button ghost small"
                        onClick={() => setConfirmDeleteId(isConfirmDelete ? null : user.id)}
                      >
                        <Trash2 size={13} aria-hidden />删除
                      </button>
                    )}
                  </div>
                </div>

                <div className="muted small" style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                  <span>账号分配：{accountAccessLabel(policy, accounts)}</span>
                  <span>日/月上限：{policy?.daily_units ?? '全局'} / {policy?.monthly_units ?? '全局'} CU</span>
                  <span>单任务上限：{policy?.max_job_units ?? '全局'} CU · {policy?.max_runtime_minutes ?? '全局'} 分钟</span>
                  <span>并发实例上限：{policy?.max_concurrent_instances ?? '不限'}</span>
                </div>

                <div className="muted small" style={{ display: 'flex', gap: 14, flexWrap: 'wrap' }}>
                  <span>项目数：{user.stats.project_count}</span>
                  <span>活跃实例：{user.stats.active_instances}</span>
                  <span>进行中任务：{user.stats.active_jobs}</span>
                  <span>今日估算：{cuNumber(user.stats.daily_estimated_units)} CU</span>
                  <span>本月估算：{cuNumber(user.stats.monthly_estimated_units)} CU</span>
                </div>

                {isEditing && (
                  <form
                    className={styles.stack}
                    onSubmit={(e) => void handleSaveEdit(user, e)}
                    style={{ paddingTop: 10, borderTop: '1px solid var(--line)' }}
                  >
                    <div className="field">
                      <label>显示名称</label>
                      <input
                        maxLength={80}
                        value={editDisplayName}
                        onChange={(e) => setEditDisplayName(e.target.value)}
                      />
                    </div>
                    {renderPolicyFields(editPolicy, setEditPolicy, Boolean(user.is_super_admin))}
                    <div className="actions">
                      <button type="button" className="button secondary small" onClick={() => setEditingId(null)}>取消</button>
                      <button type="submit" className="button small" disabled={busy === `edit:${user.id}`}>
                        {busy === `edit:${user.id}` ? '保存中…' : '保存分配'}
                      </button>
                    </div>
                  </form>
                )}

                {isResetting && (
                  <form
                    className={styles.stack}
                    onSubmit={(e) => void handleResetPassword(user, e)}
                    style={{ paddingTop: 10, borderTop: '1px solid var(--line)' }}
                  >
                    <div className="field">
                      <label>为「{user.username}」设置新密码（至少 6 位，保存后旧登录立即失效）</label>
                      <input
                        type="password"
                        required
                        minLength={6}
                        maxLength={1024}
                        placeholder="输入新密码"
                        value={resetPasswordText}
                        onChange={(e) => setResetPasswordText(e.target.value)}
                      />
                    </div>
                    <div className="actions">
                      <button type="button" className="button secondary small" onClick={() => setResetId(null)}>取消</button>
                      <button type="submit" className="button small" disabled={busy === `reset:${user.id}`}>
                        {busy === `reset:${user.id}` ? '重置中…' : '确认重置密码'}
                      </button>
                    </div>
                  </form>
                )}

                {isConfirmDelete && (
                  <div
                    className={styles.stack}
                    style={{ paddingTop: 10, borderTop: '1px solid var(--danger-line)' }}
                  >
                    <p className="small" style={{ color: 'var(--danger)' }}>
                      确认删除用户「{user.username}」？删除后该用户无法再登录（若有进行中任务或活跃实例需先停止释放）。
                    </p>
                    <div className="actions">
                      <button type="button" className="button secondary small" onClick={() => setConfirmDeleteId(null)}>取消</button>
                      <button
                        type="button"
                        className="button danger small"
                        disabled={busy === `delete:${user.id}`}
                        onClick={() => void handleDeleteUser(user)}
                      >
                        {busy === `delete:${user.id}` ? '删除中…' : '确认删除'}
                      </button>
                    </div>
                  </div>
                )}
              </article>
            );
          })}
          {!loading && users.length === 0 && <p className="muted small">暂无用户记录。</p>}
        </div>
      </Card>
    </div>
  );
}
