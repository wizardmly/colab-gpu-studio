import { useEffect, useMemo, useRef, useState } from 'react';
import { Monitor, Plug, Cpu, Layers, Sparkles, HardDrive, Users, ShieldCheck } from 'lucide-react';
import { WorkflowsPanel } from './WorkflowManager';
import { ComputeResourcesSection, ComputeUsageSection, ThemePicker } from './ComputePage';
import type { ComputeSpec, GpuSettings, GpuUsage, GpuWorkflow, GpuModel, UserProfile } from '../lib/gpu-api';
import { GoogleOAuthSetup } from '../components/GoogleOAuthSetup';
import { AccountDirectory, type GpuAccount, type GpuInstance } from '../components/AccountDirectory';
import { AccountSecurityPanel } from '../components/AccountSecurityPanel';
import { UserManagementPanel } from '../components/UserManagementPanel';
import { Card } from '../components/ui';
import styles from '../gpu.module.css';

export const settingsSections = ['accounts', 'users', 'workflows', 'resources', 'usage', 'security', 'appearance'] as const;
export type SettingsSection = typeof settingsSections[number];

export function SettingsPanel({
  settings, workflows, users, models, error, accounts = [], onAccountsChange,
  usage = null, instances = [], specs = [], specsNote = '',
  loadingCheck = false, loadingStop = false, resourceError = '',
  projectId = '', projectTitle = '', initialSection, onSectionChange, initialView = 'main',
  oauthJustConnected = false, hasUsableColab = false,
  currentUser = null, onUserUpdated,
  onManageFiles, onSaved, onReload, onGoCreate, onCreateWorkflow, onCheckGpu, onStopCompute, onContinueInstance, onOpenWorkbench, onRefreshInstances,
  onImport, onValidate, onPublish, onRollback, onDeactivate, onActivated, onOpenJob, onUseProject, onLogout,
}: {
  settings: GpuSettings | null;
  workflows: GpuWorkflow[];
  users?: UserProfile[];
  models?: GpuModel[];
  error: string;
  usage?: GpuUsage | null;
  instances?: GpuInstance[];
  specs?: ComputeSpec[];
  specsNote?: string;
  loadingCheck?: boolean;
  loadingStop?: boolean;
  resourceError?: string;
  currentUser?: UserProfile | null;
  onUserUpdated?: (user: UserProfile) => void;
  onImport: (bundle: string) => void;
  onValidate: (workflow: GpuWorkflow) => void;
  onPublish: (workflow: GpuWorkflow) => void;
  onRollback: (workflow: GpuWorkflow) => void;
  onDeactivate?: (workflow: GpuWorkflow) => void;
  onActivated?: () => void;
  projectId?: string;
  projectTitle?: string;
  initialSection?: SettingsSection;
  onSectionChange?: (section: SettingsSection) => void;
  initialView?: 'main' | 'workflows';
  oauthJustConnected?: boolean;
  hasUsableColab?: boolean;
  onCreateWorkflow?: (workflow: GpuWorkflow) => void;
  onGoCreate?: () => void;
  onManageFiles?: () => void;
  onReload?: () => Promise<void>;
  onSaved?: (message: string) => void;
  onCheckGpu?: () => void;
  onStopCompute?: () => void;
  onContinueInstance?: (instance: GpuInstance) => void;
  onOpenWorkbench?: (instance: GpuInstance) => void;
  onRefreshInstances?: () => void;
  onOpenJob?: (jobId: string, projectId?: string) => void;
  onUseProject?: (projectId: string) => void;
  onLogout: () => void;
  accounts?: GpuAccount[];
  onAccountsChange?: (accounts: GpuAccount[]) => void;
}) {
  const isAdmin = currentUser?.id === 'owner' && currentUser.role === 'admin';
  const fallbackSection: SettingsSection = isAdmin ? 'accounts' : 'resources';
  const sanitizeSection = (candidate?: SettingsSection): SettingsSection => {
    const picked = candidate ?? (initialView === 'workflows' ? 'workflows' : fallbackSection);
    if (!isAdmin && (picked === 'accounts' || picked === 'users')) return 'resources';
    return picked;
  };
  const [localSection, setLocalSection] = useState<SettingsSection>(() => sanitizeSection(initialSection));
  const section = onSectionChange ? sanitizeSection(initialSection) : localSection;
  const menuRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const menu = menuRef.current;
    const active = menu?.querySelector<HTMLElement>('[aria-current="page"]');
    if (!menu || !active) return;
    const reveal = () => {
      if (menu.scrollWidth <= menu.clientWidth) return;
      const offset = active.getBoundingClientRect().left - menu.getBoundingClientRect().left;
      menu.scrollTo({ left: menu.scrollLeft + offset - (menu.clientWidth - active.offsetWidth) / 2 });
    };
    reveal();
    window.addEventListener('resize', reveal);
    return () => window.removeEventListener('resize', reveal);
  }, [section]);
  const [oauthConfigRevision, setOauthConfigRevision] = useState(0);
  const oauthSetupRef = useRef<HTMLDetailsElement>(null);
  const needsAccountSetup = !hasUsableColab || (oauthConfigRevision === 0 && settings?.google?.colab?.configured === false);

  useEffect(() => {
    if (!onSectionChange) setLocalSection(sanitizeSection(initialSection));
  }, [initialSection, initialView, isAdmin, onSectionChange]);

  const { familyCount, publishedCount, unactivatedCount } = useMemo(() => {
    const keys = new Set<string>();
    const published = new Set<string>();
    workflows.forEach((wf) => {
      keys.add(wf.workflow_key);
      if (wf.state === 'published') published.add(wf.workflow_key);
    });
    return {
      familyCount: keys.size,
      publishedCount: published.size,
      unactivatedCount: Math.max(0, keys.size - published.size),
    };
  }, [workflows]);

  const liveInstancesCount = useMemo(
    () => instances.filter((inst) => String(inst.state || '').toLowerCase() !== 'deleted').length,
    [instances],
  );

  const menuItems: Array<{
    id: SettingsSection;
    title: string;
    shortTitle?: string;
    sub: string;
    icon: typeof Plug;
    badge?: string;
  }> = isAdmin
    ? [
        {
          id: 'accounts',
          title: 'Google 账号设置',
          shortTitle: 'Google 账号',
          sub: 'Colab / Drive 授权与分配',
          icon: Plug,
        },
        {
          id: 'users',
          title: '用户与算力分配',
          shortTitle: '用户分配',
          sub: '管理成员账号、配额与授权',
          icon: Users,
        },
        {
          id: 'workflows',
          title: '工作流 + 模型设置',
          shortTitle: '工作流',
          sub: `已启用 ${publishedCount}/${familyCount} · 校验与发布`,
          icon: Layers,
        },
        {
          id: 'resources',
          title: '资源管理',
          sub: '当前设备、实例中心',
          icon: Cpu,
          badge: liveInstancesCount > 0 ? String(liveInstancesCount) : undefined,
        },
        {
          id: 'usage',
          title: '算力用量',
          sub: 'CU 用量、扣费对账',
          icon: HardDrive,
        },
        {
          id: 'security',
          title: '账户安全',
          sub: '登录信息与修改密码',
          icon: ShieldCheck,
        },
        {
          id: 'appearance',
          title: '外观设置',
          sub: '深色、浅色与系统主题',
          icon: Monitor,
        },
      ]
    : [
        {
          id: 'resources',
          title: '资源管理',
          sub: '已分配账号、我的实例中心',
          icon: Cpu,
          badge: liveInstancesCount > 0 ? String(liveInstancesCount) : undefined,
        },
        {
          id: 'usage',
          title: '算力用量',
          sub: '我的 CU 用量与配额',
          icon: HardDrive,
        },
        {
          id: 'workflows',
          title: '可用模型与工作流',
          shortTitle: '工作流',
          sub: `已共享 ${publishedCount} 个已发布流程`,
          icon: Layers,
        },
        {
          id: 'security',
          title: '账户安全',
          sub: '账号信息与修改密码',
          icon: ShieldCheck,
        },
        {
          id: 'appearance',
          title: '外观设置',
          sub: '深色、浅色与系统主题',
          icon: Monitor,
        },
      ];

  return (
    <div className={styles.settingsShell}>
      <aside className={styles.settingsSidebar}>
        <nav ref={menuRef} className={styles.settingsMenu} aria-label="设置二级菜单">
          {menuItems.map((item) => {
            const Icon = item.icon;
            const active = section === item.id;
            return (
              <button
                key={item.id}
                type="button"
                className={styles.settingsMenuItem}
                data-active={active || undefined}
                aria-label={item.title}
                aria-current={active ? 'page' : undefined}
                onClick={() => (onSectionChange ?? setLocalSection)(item.id)}
              >
                <Icon size={17} strokeWidth={1.6} aria-hidden />
                <span>
                  <strong className={item.shortTitle ? styles.fullTitle : undefined}>{item.title}</strong>
                  {item.shortTitle && <strong className={styles.shortTitle}>{item.shortTitle}</strong>}
                  <small>{item.sub}</small>
                </span>
                {item.badge && <em className="pill solid">{item.badge}</em>}
              </button>
            );
          })}
        </nav>
      </aside>

      <div className={styles.settingsContent}>
        {isAdmin && section === 'accounts' && (
          <div className={styles.stack}>
            {!needsAccountSetup && (
              <div className={styles.warmBanner} data-tone="warm">
                <span>
                  <Sparkles size={16} strokeWidth={1.8} aria-hidden />
                  {oauthJustConnected ? 'Google 授权成功，可以开始创作了。' : 'Colab 账号已就绪。'}
                </span>
                {onGoCreate && (
                  <button type="button" className="button secondary small" onClick={onGoCreate}>去创作</button>
                )}
              </div>
            )}

            <div className={styles.card}>
              {settings?.offline_mode && <span className="pill">离线模式</span>}
              <AccountDirectory
                key={oauthConfigRevision}
                showGuide={needsAccountSetup}
                onSaved={onSaved} usage={usage} onReload={onReload}
                accounts={accounts}
                onAccountsChange={onAccountsChange}
                onSetupRequested={settings?.offline_mode ? undefined : () => {
                  if (oauthSetupRef.current) {
                    oauthSetupRef.current.open = true;
                    oauthSetupRef.current.scrollIntoView({ behavior: 'smooth', block: 'center' });
                  }
                }}
              />
              {!settings?.offline_mode && (
                <details ref={oauthSetupRef} className="foldable">
                  <summary>Google 应用配置（首次使用）</summary>
                  <div className="foldContent"><GoogleOAuthSetup onConfigured={() => setOauthConfigRevision((revision) => revision + 1)} /></div>
                </details>
              )}
            </div>
            {error && <p className="status error" role="alert">{error}</p>}
          </div>
        )}

        {isAdmin && section === 'users' && (
          <UserManagementPanel accounts={accounts} />
        )}

        {section === 'workflows' && (
          <div className={styles.stack}>
            <Card
              icon={<Layers size={17} strokeWidth={1.6} aria-hidden />}
              title={isAdmin ? '工作流 + 模型设置' : '共享模型与工作流'}
              aside={<span className={`pill ${publishedCount > 0 ? 'solid' : ''}`}>已启用 {publishedCount} / {familyCount}</span>}
            >
              <p className="muted small">
                {isAdmin
                  ? `共 ${familyCount} 个工作流、${workflows.length} 个版本${unactivatedCount > 0 ? `，还有 ${unactivatedCount} 个工作流待完成首次试跑验证。` : '，全部可用工作流已完成检查。'}已发布的工作流与模型可供全站用户共用。`
                  : `管理员已发布 ${publishedCount} 个共享模型工作流，您可直接用于创作并各自独立申请算力实例。`}
              </p>
            </Card>
            <WorkflowsPanel
              workflows={workflows}
              projectId={projectId}
              projectTitle={projectTitle}
              accounts={accounts}
              onCreateWorkflow={onCreateWorkflow}
              readOnly={!isAdmin}
              onImport={onImport}
              onValidate={onValidate}
              onPublish={onPublish}
              onRollback={onRollback}
              onDeactivate={onDeactivate}
              onActivated={onActivated || (() => undefined)}
              onOpenJob={onOpenJob}
              onUseProject={onUseProject}
            />
            {error && <p className="status error" role="alert">{error}</p>}
          </div>
        )}

        {section === 'appearance' && (
          <div className={styles.stack}>
            <Card icon={<Monitor size={17} strokeWidth={1.6} aria-hidden />} title="外观设置">
              <ThemePicker />
            </Card>
          </div>
        )}

        {section === 'usage' && (
          <ComputeUsageSection onReload={onReload} isAdmin={isAdmin} settings={settings} usage={usage} />
        )}

        {section === 'resources' && (
          <div className={styles.stack}>
            {!isAdmin && (accounts.length > 0 || !instances.some(i => i.is_shared && i.state !== 'deleted')) && (
              <Card icon={<Plug size={17} strokeWidth={1.6} aria-hidden />} title="已分配的算力账号">
                {accounts.length === 0 ? (
                  <p className="muted small">超级管理员暂未向当前账号分配 Google Colab 算力账号，您仍可使用离线模拟模式，或联系管理员开通真实算力。</p>
                ) : (
                  <div className={styles.stack}>
                    {accounts.map((acct) => (
                      <div
                        key={acct.account_id}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          gap: 8,
                          padding: '8px 10px',
                          border: '1px solid var(--line)',
                          borderRadius: 'var(--r-sm)',
                          background: 'var(--bg)',
                        }}
                      >
                        <div>
                          <strong>{acct.alias}</strong>
                          <div className="muted small">
                            Colab：{acct.authorization?.colab?.connected ? '已就绪' : '未授权'} · Drive：{acct.authorization?.drive?.connected ? '已就绪' : '未授权'}
                          </div>
                        </div>
                        <span className={`pill ${acct.allow_allocation && acct.authorization?.colab?.connected ? 'solid' : ''}`}>
                          {acct.allow_allocation && acct.authorization?.colab?.connected ? '可申请算力' : '等待管理员开启'}
                        </span>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            )}
            <ComputeResourcesSection
              onManageFiles={onManageFiles}
              settings={settings}
              usage={usage}
              instances={instances} isAdmin={isAdmin} users={users} models={models} workflows={workflows} accounts={accounts}
              onContinue={onContinueInstance}
              onOpenWorkbench={onOpenWorkbench}
              onRefreshInstances={onRefreshInstances}
              onStop={onStopCompute}
              onCheck={onCheckGpu}
              loadingStop={loadingStop}
              loadingCheck={loadingCheck}
              specs={specs}
              specsNote={specsNote}
              error={error || resourceError}
            />
          </div>
        )}

        {section === 'security' && (
          <AccountSecurityPanel usage={usage} currentUser={currentUser} onUserUpdated={onUserUpdated} onLogout={onLogout} />
        )}
      </div>
    </div>
  );
}
