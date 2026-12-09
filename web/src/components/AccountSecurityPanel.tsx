import { useState, type FormEvent } from 'react';
import { KeyRound, ShieldCheck } from 'lucide-react';
import { apiMessage, changeOwnPassword, type UserProfile } from '../lib/gpu-api';
import { Card } from './ui';
import styles from '../gpu.module.css';

export function AccountSecurityPanel({
  currentUser,
  onUserUpdated,
}: {
  currentUser: UserProfile | null;
  onUserUpdated?: (user: UserProfile) => void;
}) {
  const [currentPassword, setCurrentPassword] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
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
        icon={<ShieldCheck size={17} strokeWidth={1.6} aria-hidden />}
        title="当前登录账号"
        aside={
          <span className={`pill ${currentUser?.is_super_admin || currentUser?.role === 'admin' ? 'solid' : ''}`}>
            {currentUser?.is_super_admin || currentUser?.role === 'admin' ? '超级管理员' : '普通用户'}
          </span>
        }
      >
        <dl className={styles.kv}>
          <dt>用户名</dt><dd>{currentUser?.username || '—'}</dd>
          <dt>显示名称</dt><dd>{currentUser?.display_name || currentUser?.username || '—'}</dd>
          <dt>真实 GPU 权限</dt><dd>{limits?.allow_real_gpu === false ? '已关闭（仅离线模拟）' : '已开放'}</dd>
          <dt>日 / 月算力配额</dt>
          <dd>{limits?.daily_units ?? '—'} CU / {limits?.monthly_units ?? '—'} CU</dd>
          <dt>单任务上限</dt>
          <dd>{limits?.max_job_units ?? '—'} CU · 最长 {limits?.max_runtime_minutes ?? '—'} 分钟</dd>
          <dt>并发实例上限</dt>
          <dd>{limits?.max_concurrent_instances ? `${limits.max_concurrent_instances} 台` : '按可用账号池自动分配'}</dd>
        </dl>
        <p className="muted small">
          您的项目、素材、作品、任务与 GPU 运行实例均与其他用户完全隔离；模型与已发布工作流由管理员统一维护并共享使用。
        </p>
      </Card>

      <Card icon={<KeyRound size={17} strokeWidth={1.6} aria-hidden />} title="修改登录密码">
        <form className={styles.stack} onSubmit={handleSubmit}>
          <div className="field">
            <label htmlFor="sec-current-password">当前密码</label>
            <input
              id="sec-current-password"
              type="password"
              required
              autoComplete="current-password"
              value={currentPassword}
              onChange={(e) => setCurrentPassword(e.target.value)}
              placeholder="请输入当前密码"
            />
          </div>
          <div className="field">
            <label htmlFor="sec-new-password">新密码（至少 6 位）</label>
            <input
              id="sec-new-password"
              type="password"
              required
              minLength={6}
              maxLength={1024}
              autoComplete="new-password"
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              placeholder="请输入新密码"
            />
          </div>
          <div className="field">
            <label htmlFor="sec-confirm-password">确认新密码</label>
            <input
              id="sec-confirm-password"
              type="password"
              required
              minLength={6}
              maxLength={1024}
              autoComplete="new-password"
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              placeholder="请再次输入新密码"
            />
          </div>
          {error && <p className="status error" role="alert">{error}</p>}
          {notice && <p className="status" role="status">{notice}</p>}
          <button className="button" type="submit" disabled={busy}>
            {busy ? '更新中…' : '保存新密码'}
          </button>
        </form>
      </Card>
    </div>
  );
}
