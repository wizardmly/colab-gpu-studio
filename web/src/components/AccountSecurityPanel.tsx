import { useState, type FormEvent } from 'react';
import { Eye, EyeOff, KeyRound, ShieldCheck, LogOut } from 'lucide-react';
import { BudgetSummary } from './CuBudget';
import { Quota } from './Meter';
import { apiMessage, type GpuUsage, changeOwnPassword, type UserProfile } from '../lib/gpu-api';
import { Card } from './ui';
import styles from '../gpu.module.css';

export function AccountSecurityPanel({
  currentUser, usage,
  onUserUpdated,
  onLogout,
}: {
  usage?: GpuUsage | null;
  currentUser: UserProfile | null;
  onLogout?: () => void;
  onUserUpdated?: (user: UserProfile) => void;
}) {
  const [confirmLogout, setConfirmLogout] = useState(false);
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [visible, setVisible] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    if (busy) return;
    setError('');
    setNotice('');
    if (newPassword.length < 6) {
      setError('新密码长度至少为 6 位。');
      return;
    }
    if (newPassword !== confirmPassword) {
      setError('两次输入的新密码不一致。');
      return;
    }
    setBusy(true);
    try {
      const updated = await changeOwnPassword(currentPassword, newPassword);
      setVisible({});
      setCurrentPassword('');
      setNewPassword('');
      setConfirmPassword('');
      setNotice('密码已更新，其他设备上的旧登录态已自动失效。');
      onUserUpdated?.(updated);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  const limits = currentUser?.effective_limits;

  return (
    <div className={styles.stack}>
      <Card
        className={styles.securityCard}
        icon={<ShieldCheck size={17} strokeWidth={1.6} aria-hidden />}
        title="当前登录账号"
        aside={
          <span className="pill">
            {currentUser?.is_super_admin || currentUser?.role === 'admin' ? '超级管理员' : '普通用户'}
          </span>
        }
      >
        <dl className={`${styles.kv} ${styles.securityRows}`}>
          <dt>用户名</dt><dd>{currentUser?.username || '—'}</dd>
          <dt>显示名称</dt><dd>{currentUser?.display_name || currentUser?.username || '—'}</dd>
          <dt>真实 GPU 权限</dt><dd>{limits?.allow_real_gpu === false ? '已关闭（仅离线模拟）' : '已开放'}</dd>
          <dt>个人有效配额</dt>
          <dd className={styles.stack}>
            <Quota label="近 24 小时预估" used={usage?.daily_estimated_units} limit={usage ? usage.daily_limit : limits?.daily_units} />
            <Quota label="近 31 天预估" used={usage?.monthly_estimated_units} limit={usage ? usage.monthly_limit : limits?.monthly_units} />
          </dd>
          <dt>单任务上限</dt>
          <dd>{limits?.max_job_units ?? '—'} CU · 最长 {limits?.max_runtime_minutes ?? '—'} 分钟</dd>
          <dt>并发实例上限</dt>
          <dd>{limits?.max_concurrent_instances ? `${limits.max_concurrent_instances} 台` : '按可用账号池自动分配'}</dd>
        </dl>
        {currentUser?.role === 'admin' && currentUser.id === 'owner' && <BudgetSummary usage={usage} />}
        <p className="muted small">
          您的项目、素材、作品、任务与 GPU 运行实例均与其他用户完全隔离；模型与已发布工作流由管理员统一维护并共享使用。
        </p>
      </Card>

      <Card icon={<KeyRound size={17} strokeWidth={1.6} aria-hidden />} title="修改登录密码">
        <form className={`${styles.stack} ${styles.passwordForm}`} onSubmit={handleSubmit}>
          {([
            ['current', '当前密码', currentPassword, setCurrentPassword],
            ['new', '新密码', newPassword, setNewPassword],
            ['confirm', '确认新密码', confirmPassword, setConfirmPassword],
          ] as const).map(([key, label, value, change]) => (
            <div key={key} className="field">
              <label htmlFor={`sec-${key}-password`}>{label}{key === 'new' && '（至少 6 位）'}</label>
              <div className="passwordField">
                <input id={`sec-${key}-password`} type={visible[key] ? 'text' : 'password'} required
                  minLength={key === 'current' ? undefined : 6} maxLength={key === 'current' ? undefined : 1024}
                  autoComplete={key === 'current' ? 'current-password' : 'new-password'}
                  value={value} onChange={e => change(e.target.value)} placeholder={`请输入${label}`} />
                <button type="button" aria-label={`${visible[key] ? '隐藏' : '显示'}${label}`} aria-pressed={!!visible[key]}
                  onClick={() => setVisible(previous => ({ ...previous, [key]: !previous[key] }))}>
                  {visible[key] ? <EyeOff size={17} aria-hidden /> : <Eye size={17} aria-hidden />}
                </button>
              </div>
            </div>
          ))}
          {error && <p className="status error" role="alert">{error}</p>}
          {notice && <p className="status" role="status">{notice}</p>}
          <button className="button" type="submit" disabled={busy}>
            {busy ? '更新中…' : '保存新密码'}
          </button>
        </form>
        {onLogout && (
          <div className={styles.mobileLogout}>
            {confirmLogout ? (
              <div className="actions">
                <span>退出当前账号？</span>
                <button className="button secondary" type="button" onClick={() => setConfirmLogout(false)}>暂不</button>
                <button className="button danger" type="button" onClick={onLogout}>确认退出</button>
              </div>
            ) : (
              <button className="button secondary" type="button" disabled={busy} onClick={() => setConfirmLogout(true)}>
                <LogOut size={16} aria-hidden />退出登录
              </button>
            )}
          </div>
        )}
      </Card>
    </div>
  );
}
