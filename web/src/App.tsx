import { AudioPlayerProvider, type AudioControls } from './components/AudioPlayerProvider';
import { ShareAssetDialog, canShare, type ShareSummary } from './components/ShareAssetDialog';
import { AudioTrackCard } from './components/AudioTrackCard';
import type { MusicDraft } from './components/MusicCreatePanel';
import { MiniAudioPlayer } from './components/MiniAudioPlayer';
import { isMusicWorkflow, musicBudget, musicPayload, sanitizeMusicReuseParams } from './lib/music-params';
import { forgetJobLoras, jobLoras, loraPayload, rememberLoras, restoreLoras, type SelectedLora } from './lib/video-loras';
import { SettingsPanel, settingsSections, type SettingsSection } from './pages/SettingsPage';
import { describeJob, sourceId, type GallerySort } from './lib/gallery';
import { usePhoneLayout } from './pages/CreationSheet';
import { GalleryPanel, type GallerySource } from './pages/GalleryPage';
import { canDeleteJob, DeleteJobsDialog, indexOutputs, JobCover, jobDeletion, TasksPanel, type JobDeletion } from './pages/JobsPage';
import { Pipeline, CreatePanel, workflowCategory, type RuntimeChoice } from './pages/CreatePage';
import { groupWorkflowFamilies, pickableWorkflows, pickDefaultWorkflow, pickPreferredFamily, type CreationCategory } from './lib/workflow-copy';
import { Fragment, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Sparkles, Zap, Image as ImageIcon, Images, Music, Settings as SettingsIcon, Folder, ChevronDown, X, Plus, Check, Maximize2, Minimize2, Expand, Shrink, Star, Share2, Download, Trash2, RotateCcw, Triangle, ChevronLeft, ChevronRight, Film, LogOut, Pencil, Eye, EyeOff, LoaderCircle } from 'lucide-react';
import {
  apiMessage, assetUrl, batchDeleteAssets, cancelGpuJob, createGpuJob, createGpuBatch, createProject, renameProject, deleteAsset,
  apiFetch, batchDeleteGpuJobs, deleteGpuJob, getMe, logoutSession, probeAssetMediaError, type AssetMediaError,
  getGpuComputeSpecs, getGpuGallery, getGpuInstance, getGpuJob, getGpuJobs, getGpuModels, listGpuInstances, listAdminUsers,
  getGpuPresets, getGpuSettings, getGpuUsage, getGpuWorkflowSchema, getGpuWorkflows, getProjects, getReferenceAssets, importGpuWorkflow,
  isLoggedIn, login, prepareWorkflowCache, publishGpuWorkflow, renameAsset, retryGpuJob, retryGpuAttempt, stopOwnGpuCompute, updateAsset, updateGoogleAccount, uploadAsset,
  validateGpuWorkflow, rollbackGpuWorkflow, deactivateGpuWorkflow, saveGpuPreset, setGpuJobArchived, stopInstance, ApiError, type ComputeSpec, type GalleryAsset, type GpuJob, type GpuPreset,
  type GpuManifest, type GpuModel, type GpuSettings, type GpuUsage, type GpuWorkflow, type Project, type Provider, type UserProfile,
} from './lib/gpu-api';
import type { GpuAccount, GpuInstance } from './components/AccountDirectory';
import { ColabRuntimeBar } from './components/ColabRuntimeBar';
import { splitParams } from './components/GpuParamForm';
import { referenceAssets, supportsReferences } from './components/ReferencePicker';
import { buildGpuSpecOptions, normalizeRetryMax, resolveGpuCheckRequest } from './lib/colab-check';
import {
  isAccountBudgetMissing,
  cleanVideoDraft, mergeProjectReferenceAssets, prefillVideo, videoTarget, type VideoSlot,
  parseOAuthReturnLocation,
  resolveDefaultMaxRuntime,
  resolveDefaultProvider,
} from './lib/colab-studio';
import { jobStateLabel } from './lib/job-stage-rows';
import { friendlyLabel } from './lib/labels';
import { assetIdsFromParams, formatBytes, jobSize, keyId, record, terminalStates } from './lib/ui-helpers';
import { errorSummary, localLog, paramRows, taskStatusNote } from './lib/job-detail-copy';
import { sharedIncompatibility, sharedWorkflow } from './lib/shared-instance';
import { instancePollInterval, instanceQueueable, resolveInstanceSubmission } from './lib/instance-submission';
import { projectOptionLabel } from './lib/project-label';
import { clearMemoryDrafts, promptKeyOf, carriedDraft, draftStorageKey, mergeWorkflowDraft, readWorkflowDraft, writeWorkflowDraft } from './lib/workflow-draft';
import { formatInstanceTime } from './lib/instance-time';
import { useDialogDismiss } from './components/ui';
import { JobHistoryDetails } from './components/JobHistoryDetails';
import type { GpuExecutionPolicyV020 } from './lib/v020-types';
import { RetryCloudDialog } from './components/RetryCloudDialog';
import styles from './gpu.module.css';

const tabs = ['创作', '作品', '任务', '设置'] as const;
type Tab = typeof tabs[number];
const tabPaths = { 创作: 'create', 作品: 'gallery', 任务: 'jobs', 设置: 'settings' };

export function studioRoute(hash: string) {
  const [path, slug] = hash.slice(1).split('/');
  const tab = tabs.find(item => tabPaths[item] === path) ?? '创作';
  const section = tab === '设置' ? settingsSections.find(item => item === slug) : undefined;
  return { tab, section };
}

export function identityLabel(user: UserProfile) {
  const role = user.id === 'owner' && user.role === 'admin' ? '超级管理员' : '';
  const display = user.display_name?.trim();
  const name = display && display !== role ? display : user.username;
  return role && name !== role ? `${name} · ${role}` : name;
}

type Notice = { tone: 'info' | 'success' | 'error'; message: string };

export function Toast({ notice, dismiss }: { notice: Notice; dismiss: (value: null) => void }) {
  useEffect(() => {
    if (notice.tone === 'error') return;
    const timer = window.setTimeout(() => dismiss(null), 4000);
    return () => window.clearTimeout(timer);
  }, [notice, dismiss]);
  return (
    <div className="toast" role={notice.tone === 'error' ? 'alert' : 'status'} data-tone={notice.tone}>
      <span>{notice.message}</span>
      <button type="button" aria-label="关闭通知" onClick={() => dismiss(null)}><X size={18} aria-hidden /></button>
    </div>
  );
}

const tabIcons = { 创作: Sparkles, 作品: Images, 任务: Zap, 设置: SettingsIcon } as const;
const manageTabs = ['作品', '任务', '设置'] as const;
const createNavItems = [
  { key: 'image', label: '图片生成', Icon: ImageIcon },
  { key: 'video', label: '视频生成', Icon: Film },
  { key: 'audio', label: '音乐生成', Icon: Music },
] as const satisfies readonly { key: CreationCategory; label: string; Icon: typeof ImageIcon }[];

function uniqueBy<T>(items: T[], keyOf: (item: T) => string): T[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    const key = keyOf(item);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function instanceIdOf(instance: Pick<GpuInstance, 'id' | 'instance_id'>): string {
  return instance.id || instance.instance_id || '';
}

const USERNAME_KEY = 'colab-gpu-studio-username';

function Login({ onLoggedIn }: { onLoggedIn: (user?: UserProfile) => void }) {
  const [username, setUsername] = useState(() => {
    try { return localStorage.getItem(USERNAME_KEY) || ''; } catch { return ''; }
  });
  const [showPassword, setShowPassword] = useState(false);
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const result = await login(password, username.trim());
      try { localStorage.setItem(USERNAME_KEY, username.trim()); } catch { /* storage can be unavailable */ }
      onLoggedIn(result.user);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login">
      <form className="loginCard" onSubmit={submit}>
        <div className="brand"><span className="brandMark"><Triangle size={16} strokeWidth={1.6} aria-hidden /></span><h1>Colab GPU Studio</h1></div>
        <p className="muted">输入独立的用户名与密码进入工作台</p>
        <label>
          用户名
          <input
            autoFocus
            type="text"
            value={username}
            onChange={(event) => setUsername(event.target.value)}
            autoComplete="username"
            placeholder="请输入用户名"
            required
          />
        </label>
        <div className="field">
          <label htmlFor="login-password">密码</label>
          <div className="passwordField">
            <input
              id="login-password"
              type={showPassword ? 'text' : 'password'}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              placeholder="请输入密码"
              required
            />
            <button type="button" aria-label={showPassword ? '隐藏密码' : '显示密码'} onClick={() => setShowPassword(value => !value)}>
              {showPassword ? <EyeOff size={18} aria-hidden /> : <Eye size={18} aria-hidden />}
            </button>
          </div>
        </div>
        {error && <p className="status error" role="alert">{error}</p>}
        <button className="button big" disabled={busy} type="submit">
          {busy ? '登录中…' : '进入工作台'}
        </button>
      </form>
    </main>
  );
}

const PROJECT_KEY = 'colab-gpu-studio-project';
function savedProjectId(): string { try { return localStorage.getItem(PROJECT_KEY) || ''; } catch { return ''; } }
function saveProjectId(id: string) { try { if (id) localStorage.setItem(PROJECT_KEY, id); } catch { /* storage can be unavailable */ } }

function ProjectSheet({
  open,
  projects,
  projectId,
  onClose,
  onSelect, onNew, onRename,
}: {
  open: boolean;
  projects: Project[];
  projectId: string;
  onClose: () => void;
  onSelect: (id: string) => void;
  onNew: () => void;
  onRename: (project: Project) => void;
}) {
  const [editing, setEditing] = useState('');
  const [name, setName] = useState('');
  const [saving, setSaving] = useState(false);
  const [failure, setFailure] = useState('');
  const savingRef = useRef(false);
  const dismiss = useDialogDismiss(open, saving, () => {
    if (savingRef.current) return;
    if (editing) setEditing('');
    else onClose();
  });
  useEffect(() => { if (!open) setEditing(''); }, [open]);
  async function save(event: FormEvent) {
    event.preventDefault();
    if (savingRef.current || !name.trim()) return;
    savingRef.current = true;
    setFailure('');
    setSaving(true);
    try {
      onRename(await renameProject(editing, name));
      setEditing('');
    } catch (cause) {
      setFailure(apiMessage(cause));
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }
  if (!open) return null;
  return (
    <div className={styles.dialogBackdrop} role="presentation" onClick={dismiss}>
      <section className={styles.dialog} role="dialog" aria-modal="true" aria-label="切换项目" onClick={(e) => e.stopPropagation()}>
        <div className={styles.cardHead}>
          <h2>切换项目</h2>
          <button type="button" className="button secondary small" disabled={saving} onClick={onNew}>＋ 新建项目</button>
          <button className={styles.iconGhost} type="button" aria-label="关闭" disabled={saving} onClick={onClose}><X size={18} strokeWidth={1.6} aria-hidden /></button>
        </div>
        {projects.length === 0 && <p className="muted">还没有项目，点右上角的 ＋ 新建一个。</p>}
        <ul className="projectList">
          {projects.map((p) => (
            <li key={p.id} className={styles.projectEntry}>
              {editing === p.id ? (
                <form onSubmit={save} className={styles.viewerRenameForm}>
                  <input autoFocus disabled={saving} aria-label="项目名称" maxLength={200} value={name} onChange={e => setName(e.target.value)} />
                  <button className="button small" disabled={saving || !name.trim()}>{saving ? '保存中…' : '保存'}</button>
                  <button type="button" className="button secondary small" disabled={saving} onClick={() => setEditing('')}>取消</button>
                  {failure && <p className="status error" role="alert">{failure}</p>}
                </form>
              ) : (
                <>
                  <button type="button" className="projectRow" disabled={saving} aria-current={p.id === projectId ? 'true' : undefined}
                    onClick={() => { onSelect(p.id); onClose(); }}>
                    <span>{projectOptionLabel(p, projects)}</span>
                    {p.id === projectId && <Check size={16} strokeWidth={1.8} aria-label="当前项目" />}
                  </button>
                  <button type="button" className={styles.linkButton} disabled={saving} onClick={() => {
                    setEditing(p.id); setName(p.title); setFailure('');
                  }}>重命名</button>
                </>
              )}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}

function NewProjectDialog({
  open,
  onClose,
  onCreate,
}: {
  open: boolean;
  onClose: () => void;
  onCreate: (title: string) => Promise<boolean>;
}) {
  const [title, setTitle] = useState('');
  const [creating, setCreating] = useState(false);
  if (!open) return null;

  async function handleCreate(e: FormEvent) {
    e.preventDefault();
    const name = title.trim();
    if (!name || creating) return;
    setCreating(true);
    try {
      if (await onCreate(name)) {
        setTitle('');
        onClose();
      }
    } finally {
      setCreating(false);
    }
  }

  return (
    <div className={styles.dialogBackdrop} role="presentation" onClick={onClose}>
      <form className={styles.dialog} role="dialog" aria-modal="true" aria-label="新建项目" onClick={(e) => e.stopPropagation()} onSubmit={handleCreate}>
        <div className={styles.cardHead}>
          <h2>新建项目</h2>
          <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={onClose}><X size={18} strokeWidth={1.6} aria-hidden /></button>
        </div>
        <div className="field">
          <label htmlFor="project-new">项目名称</label>
          <input id="project-new" autoFocus maxLength={80} placeholder="例如：符玄和青雀" value={title} onChange={(e) => setTitle(e.target.value)} />
        </div>
        <div className={styles.inlineForm}>
          <button className="button secondary" type="button" onClick={onClose}>取消</button>
          <button className="button" disabled={creating || !title.trim()} type="submit">{creating ? '创建中…' : '创建'}</button>
        </div>
      </form>
    </div>
  );
}

export default function App() {
  const [loggedIn, setLoggedIn] = useState(isLoggedIn());
  const [user, setUser] = useState<UserProfile>();

  useEffect(() => {
    const expire = () => {
      clearMemoryDrafts();
      try { localStorage.removeItem(PROJECT_KEY); } catch { /* storage can be unavailable */ }
      setUser(undefined);
      setLoggedIn(false);
    };
    window.addEventListener('gpu-auth-expired', expire);
    return () => window.removeEventListener('gpu-auth-expired', expire);
  }, []);

  if (!loggedIn) {
    return <Login onLoggedIn={(profile) => { setUser(profile); setLoggedIn(true); }} />;
  }
  return <Studio initialUser={user} />;
}

export function ViewerMedia({ viewer, isAdmin, onSettings, onVideoPlay, soloMedia = false, onToggleSolo }: {
  onVideoPlay?: (video: HTMLVideoElement) => void;
  viewer: GalleryAsset;
  isAdmin: boolean;
  onSettings: () => void;
  soloMedia?: boolean;
  onToggleSolo?: () => void;
}) {
  const [error, setError] = useState<AssetMediaError | 'checking' | null>(null);
  const [attempt, setAttempt] = useState(0);

  async function onError() {
    setError('checking');
    setError(await probeAssetMediaError(viewer.id, 'download') ?? {
      code: 'MEDIA_ERROR', message: '无法预览此文件，请重试或下载后查看。', retryable: true,
    });
  }

  if (error === 'checking') return <p className="status" role="status">正在检查媒体加载错误…</p>;
  if (error) {
    const needsAuth = error.code === 'DRIVE_ACCOUNT_DISCONNECTED' || error.code === 'DRIVE_AUTH_REQUIRED';
    return (
      <div className={`status error ${styles.stack}`} role="alert">
        <strong>{error.message}</strong>
        {needsAuth && !isAdmin && <span>请联系管理员重新授权共享账号。</span>}
        <div className={styles.viewerActions}>
          {error.retryable && (
            <button className="button small" type="button" onClick={() => {
              setAttempt((n) => n + 1);
              setError(null);
            }}>重试加载</button>
          )}
          {needsAuth && isAdmin && <button className="button small" type="button" onClick={onSettings}>前往设置</button>}
        </div>
      </div>
    );
  }

  const src = assetUrl(viewer);
  if (viewer.mime.startsWith('video/')) {
    return (
      <video
        key={attempt}
        className={styles.viewerVideo}
        src={src}
        onError={onError}
        onPlay={e => onVideoPlay?.(e.currentTarget)}
        onDoubleClick={onToggleSolo}
        controls
        autoPlay
        playsInline
      />
    );
  }
  if (viewer.mime.startsWith('image/')) {
    return (
      <img
        key={attempt}
        className={styles.viewerImage}
        src={src}
        onError={onError}
        onClick={onToggleSolo}
        title={onToggleSolo ? (soloMedia ? '点击退出纯屏' : '点击单独全屏查看') : undefined}
        alt=""
      />
    );
  }
  if (viewer.mime.startsWith('audio/')) return <AudioTrackCard key={attempt} asset={viewer} onError={onError} showDownload={false} />;
  return <p className="muted">这是诊断文件，不能直接预览，请下载查看。</p>;
}

const sourceDeletedMessage = '来源任务记录已删除，无法读取生成参数';

export function ViewerInfo({ asset, jobs, workflows, notify, missing, onMissing }: {
  asset: GalleryAsset; jobs: GpuJob[]; workflows: GpuWorkflow[]; notify: (notice: Notice) => void;
  missing: boolean; onMissing: (jobId: string) => void;
}) {
  const phone = usePhoneLayout();
  const id = sourceId(asset);
  const listed = jobs.find(j => j.id === id);
  const listedInfo = listed && describeJob(listed, workflows);
  const needsDetail = Boolean(id && !missing && !listedInfo?.prompt);
  const [detail, setDetail] = useState<GpuJob>();
  const [failure, setFailure] = useState('');
  useEffect(() => {
    if (!needsDetail) return;
    let alive = true;
    getGpuJob(id).then(job => { if (alive) setDetail(job); })
      .catch(cause => {
        if (!alive) return;
        if (cause instanceof ApiError && cause.status === 404) onMissing(id);
        else setFailure(apiMessage(cause));
      });
    return () => { alive = false; };
  }, [id, needsDetail]);
  const info = missing ? undefined : detail ? describeJob(detail, workflows) : listedInfo;
  const job = missing ? undefined : detail ?? listed;
  const lyrics = String({ ...job?.params, ...job?.resolved_params }.lyrics ?? '').trim();
  const content = <>
    {missing && <small>{sourceDeletedMessage}</small>}
    {info && <strong>{info.title}</strong>}
    {id && needsDetail && !detail && <small>{failure || '正在读取生成参数…'}</small>}
    {info?.prompt && <Prompt text={info.caption || info.prompt} notify={notify} />}
    {asset.mime.startsWith('audio/') && lyrics && <p className={styles.promptBody}>{lyrics}</p>}
    {info?.style && <span>风格 · {info.style}</span>}
    {info?.mode && <span>生成模式 · {info.mode}</span>}
    {info?.seed && <span>随机种子 · {info.seed}</span>}
    <small>{asset.storage_location === 'drive_only' ? '文件保存在云盘，首次打开可能需要多等一会儿。'
      : asset.storage_location === 'drive_cached' ? '云盘已有备份，本站缓存可加快预览。'
      : asset.storage_location === 'local' ? '文件保存在本站服务器。' : '可下载文件到本机保存。'}</small>
  </>;
  return phone ? <details><summary>作品信息与生成参数</summary><div className={styles.viewerInfo}>{content}</div></details>
    : <aside className={styles.viewerInfo} aria-label="作品信息与生成参数">{content}</aside>;
}

function Prompt({ text, notify }: { text: string; notify: (notice: Notice) => void }) {
  return <>
    <div className={styles.cardHead}>
      <strong>提示词</strong>
      <button type="button" className={styles.linkButton} onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
          notify({ tone: 'success', message: '已复制提示词' });
        } catch { notify({ tone: 'error', message: '无法写入剪贴板，请选中提示词手动复制。' }); }
      }}>复制提示词</button>
    </div>
    <p className={styles.promptBody}>{text}</p>
  </>;
}

function JobSummary({ job, asset, workflows, onOpen, onRetry, onRandom, submitting, notify }: {
  job: GpuJob; asset?: GalleryAsset; workflows: GpuWorkflow[]; onOpen: (asset: GalleryAsset) => void;
  onRetry: () => void; onRandom: () => void; submitting: boolean; notify: (notice: Notice) => void;
}) {
  const info = describeJob(job, workflows);
  const done = ['completed', 'succeeded'].includes(job.state || '');
  const failed = ['failed', 'failed_final', 'blocked'].includes(job.state || '');
  const active = !terminalStates.has(job.state || '');
  const error = job.error_message || job.error || job.error_code || '';
  const params = { ...job.params, ...job.resolved_params };
  const fullError = localLog(error, job.created_at);
  const reason = errorSummary(fullError);
  const size = jobSize(job);
  const note = taskStatusNote(job);
  const rerunnable = !job.workflow_smoke && !job.prep;
  const seeded = info.seed !== '';
  const promptKey = promptKeyOf(Object.keys(params));
  const other = paramRows(params).filter(row =>
    row.key !== promptKey && !['mode', 'style_preset', 'seed'].includes(row.key)
    && !(size && ['width', 'height'].includes(row.key)));
  return <>
    <div className={styles.jobTitleRow}>
      <h2>{info.title}</h2>
      <span className={`pill ${done ? 'solid' : failed ? 'danger' : ''}`}>{jobStateLabel(job.state, job)}</span>
    </div>
    <p className="muted small">{job.provider === 'mock' ? '离线模拟' : job.prep ? 'Colab CPU（缓存准备）' : 'Colab GPU'} · {formatInstanceTime(job.created_at)}</p>
    {note && <p className="muted small">{note}</p>}
    {active && !job.prep && <Pipeline job={job} />}
    {done && (asset || rerunnable) && <div className={styles.resultCard}>
      {asset && <JobCover asset={asset} onOpen={() => onOpen(asset)} />}
      <div className="actions">
        {asset && <>
          <button className="button small" type="button" onClick={() => onOpen(asset)}>打开作品</button>
          <a className="button secondary small" href={assetUrl(asset)} download={asset.filename || asset.id}>下载</a>
        </>}
        {rerunnable && <>
          {seeded && <button className="button secondary small" type="button" disabled={submitting} onClick={onRandom}>
            {asset?.mime.startsWith('audio/') || info.category === 'audio' ? '换随机种子再生成一首'
              : asset?.mime.startsWith('video/') ? '换随机种子再生成视频' : '换随机种子再来一张'}
          </button>}
          <button className="button secondary small" type="button" disabled={submitting} onClick={onRetry}>{seeded ? '复现同种子' : '按原参数生成'}</button>
        </>}
      </div>
    </div>}
    {(failed || error) && <div className={`status error ${styles.failureCard}`}>
      <strong>{reason || '任务未完成，请查看运行日志。'}</strong>
      {failed && !job.workflow_smoke && <button className="button secondary small" type="button" disabled={submitting}
        onClick={onRetry}>{job.prep ? '重试预热' : job.provider === 'colab' ? '换机重试' : '重试'}</button>}
      {error && reason !== fullError.trim() && <details><summary>完整错误信息</summary>
        <pre className={styles.promptBody}>{fullError}</pre></details>}
    </div>}
    {!job.prep && <details className="foldable" open>
      <summary>本次提示词与生成参数</summary>
      <div className="foldContent">
        {info.prompt && <Prompt text={info.caption || info.prompt} notify={notify} />}
        <dl className={styles.kv}>
          {size && <><dt>尺寸</dt><dd>{size}</dd></>}
          {info.mode && <><dt>模式</dt><dd>{info.mode}</dd></>}
          {info.style && <><dt>风格</dt><dd>{info.style}</dd></>}
          {info.seed && <><dt>种子</dt><dd>{info.seed}</dd></>}
        </dl>
        {other.length > 0 && <details><summary>其他生成参数</summary><dl className={styles.kv}>
          {other.map(row => <Fragment key={row.key}><dt>{row.label}</dt><dd>{row.value}</dd></Fragment>)}
        </dl></details>}
      </div>
    </details>}
  </>;
}

export function Studio({ initialUser }: { initialUser?: UserProfile }) {
  const oauthReturnRef = useRef(
    typeof window !== 'undefined'
      ? parseOAuthReturnLocation(window.location.search, window.location.pathname, window.location.hash)
      : { justConnected: false, cleanUrl: '/' },
  );
  const [currentUser, setCurrentUser] = useState<UserProfile | null>(initialUser ?? null);
  const [profileError, setProfileError] = useState('');
  const isAdmin = currentUser?.id === 'owner' && currentUser.role === 'admin';
  const [initialRoute] = useState(() => oauthReturnRef.current.justConnected
    ? studioRoute('#settings/accounts')
    : studioRoute(typeof window === 'undefined' ? '' : window.location.hash));
  const [tab, setTab] = useState<Tab>(initialRoute.tab);
  const [createCategory, setCreateCategory] = useState<CreationCategory>('image');
  const createCategoryRef = useRef(createCategory);
  createCategoryRef.current = createCategory;
  const userSelectedCategory = useRef(false);
  const lastWorkflowByCategory = useRef(new Map<string, string>());
  const [requestedSection, setSettingsSection] = useState<SettingsSection>(initialRoute.section ?? 'accounts');
  const settingsSection = !isAdmin && (requestedSection === 'accounts' || requestedSection === 'users')
    ? 'resources' : requestedSection;
  const [toast, setToast] = useState<Notice | null>(null);
  const [gallerySort, setGallerySort] = useState<GallerySort>('newest');
  const [gallerySource, setGallerySource] = useState<GallerySource>('generated');
  function openSettings(section: SettingsSection) {
    setSettingsSection(section);
    setTab('设置');
  }
  function openGallery(source: GallerySource = 'generated', sort: GallerySort = 'newest') {
    setGallerySort(sort);
    setGallerySource(source);
    setTab('作品');
  }
  const [oauthJustConnected, setOauthJustConnected] = useState(oauthReturnRef.current.justConnected);
  const [projects, setProjects] = useState<Project[]>([]);
  const player = useRef<AudioControls>(null);
  const [projectId, setProjectId] = useState('');
  const [showProjectSheet, setShowProjectSheet] = useState(false);
  const [showNewProject, setShowNewProject] = useState(false);
  const currentProjectId = useRef(projectId);
  currentProjectId.current = projectId;

  const [models, setModels] = useState<GpuModel[]>([]);
  const [workflows, setWorkflows] = useState<GpuWorkflow[]>([]);
  const [presets, setPresets] = useState<GpuPreset[]>([]);
  const [modelId, setModelId] = useState('');
  const [workflowId, setWorkflowId] = useState('');
  const [manifest, setManifest] = useState<GpuManifest | null>(null);
  const [loras, setLoras] = useState<SelectedLora[]>([]);
  const [params, setParams] = useState<Record<string, unknown>>({});
  const [gallery, setGallery] = useState<GalleryAsset[]>([]);
  const [galleryFor, setGalleryFor] = useState<{ projectId: string; outputs: string }>();
  const [referenceImages, setReferenceImages] = useState<GalleryAsset[]>([]);
  const [jobs, setJobs] = useState<GpuJob[]>([]);
  // 批量数量和通用素材选择属于创作草稿，不属于工作流提交的 params。
  const draftKey = JSON.stringify([projectId, workflowId]);
  const [assetDrafts, setAssetDrafts] = useState<Record<string, string[]>>({});
  const selectedAssets = assetDrafts[draftKey] ?? [];
  function setSelectedAssets(next: string[] | ((current: string[]) => string[])) {
    setAssetDrafts(current => ({ ...current, [draftKey]: typeof next === 'function' ? next(current[draftKey] ?? []) : next }));
  }
  const [runtime, setRuntime] = useState<Provider>('mock');
  const userSelectedRuntime = useRef(false);
  const [requestedRuntime, setMaxRuntime] = useState<number | null>(null);
  const musicDrafts = useRef(new Map<string, MusicDraft>());
  const [batchCounts, setBatchCounts] = useState<Record<string, number>>({});
  const batchCount = batchCounts[draftKey] ?? 1;
  const setBatchCount = (count: number) => setBatchCounts(current => ({ ...current, [draftKey]: count }));
  const [batchMode,setBatchMode] = useState<'save'|'smart'|'batch'|'retain'>('smart');
  const [runtimeChoice, setRuntimeChoice] = useState<RuntimeChoice>({
    accountId: '',
    instanceId: '',
    lifecycle: 'smart',
    retainIdleMinutes: 15,
    queueMode: 'queue',
    failureRetry: 'alloc',
    failureRetryMax: 5,
  });
  const [accounts, setAccounts] = useState<GpuAccount[]>([]);
  const [instances, setInstances] = useState<GpuInstance[]>([]);
  const resourceInterval = instancePollInterval(instances);
  const [sharedUsers, setSharedUsers] = useState<UserProfile[]>([]);
  useEffect(() => {
    if (!isAdmin || tab !== '设置' || settingsSection !== 'resources') return;
    let alive = true;
    listAdminUsers().then(users => { if (alive) setSharedUsers(users); })
      .catch(cause => { if (alive) setToast({ tone: 'error', message: apiMessage(cause) }); });
    return () => { alive = false; };
  }, [isAdmin, tab, settingsSection]);
  const [resourceError, setResourceError] = useState('');
  const resourceRefresh = useRef<(() => Promise<void>) | null>(null);
  const submitting = useRef(false);
  const [lastSubmittedJobId, setLastSubmittedJobId] = useState<string | null>(null);
  const [settings, setSettings] = useState<GpuSettings | null>(null);
  const [usage, setUsage] = useState<GpuUsage | null>(null);
  const [specs, setSpecs] = useState<ComputeSpec[]>([]);
  const [specsNote, setSpecsNote] = useState('');
  const [error, setError] = useState('');
  const [jobError, setJobError] = useState('');
  const [loadingAction, setLoading] = useState('');
  const [stopping, setStopping] = useState<'stop' | 'stop-instance' | null>(null);
  const stopPending = useRef(false);
  const loading = stopping ?? loadingAction;
  const [uploadProgress, setUploadProgress] = useState<Record<string, number>>({});
  const [confirm, setConfirm] = useState<'stop' | null>(null);
  const [stopTarget, setStopTarget] = useState<GpuInstance | null>(null);
  const [retryTarget, setRetryTarget] = useState<{ job: GpuJob; randomSeed: boolean } | null>(null);
  const [retryBusy, setRetryBusy] = useState(false);
  const retryPending = useRef(false);
  const [retryError, setRetryError] = useState('');
  const [detail, setDetail] = useState<GpuJob | null>(null);
  const detailSequence = useRef(0);
  const [deleteTarget, setDeleteTarget] = useState<JobDeletion | null>(null);
  const [detailError, setDetailError] = useState('');
  const [viewer, setViewer] = useState<GalleryAsset | null>(null);
  const [sharing, setSharing] = useState<GalleryAsset | null>(null);
  const [shares, setShares] = useState<ShareSummary[]>([]);
  const showShares = tab === '作品' || Boolean(viewer);
  useEffect(() => {
    if (!showShares || sharing) return;
    const controller = new AbortController();
    apiFetch<ShareSummary[]>('/api/shares', { signal: controller.signal }).then(rows => {
      if (!controller.signal.aborted && Array.isArray(rows)) setShares(rows);
    }).catch(() => { /* Each dialog still reads the authoritative share. */ });
    return () => controller.abort();
  }, [showShares, sharing, currentUser?.id]);

  useEffect(() => {
    const nextExpiry = shares.reduce((first, row) =>
      row.expires_at ? Math.min(first, Date.parse(row.expires_at)) : first, Infinity);
    if (!Number.isFinite(nextExpiry)) return;
    const delay = Math.max(0, nextExpiry - Date.now());
    const timer = window.setTimeout(() => setShares(rows => rows.filter(row =>
      !row.expires_at || Date.parse(row.expires_at) > Date.now())), Math.min(delay, 2_000_000_000));
    return () => window.clearTimeout(timer);
  }, [shares]);
  const sharedIds = useMemo(() => new Set(shares.map(row => row.asset_id)), [shares]);
  const [isFullscreen, setIsFullscreen] = useState(() =>
    typeof document !== 'undefined' && Boolean(document.fullscreenElement),
  );
  const [soloMedia, setSoloMedia] = useState(false);
  const viewerDialogRef = useRef<HTMLElement | null>(null);
  const viewerIsVisual = Boolean(viewer && (viewer.mime.startsWith('image/') || viewer.mime.startsWith('video/')));
  const [missingSources, setMissingSources] = useState(() => new Set<string>());
  const viewerSourceMissing = Boolean(viewer && missingSources.has(sourceId(viewer)));
  function markMissingSource(id: string) {
    setMissingSources(current => new Set(current).add(id));
  }
  const [viewerList, setViewerList] = useState<GalleryAsset[]>([]);
  const viewerIndex = viewerList.findIndex(item => item.id === viewer?.id);
  function openViewer(asset: GalleryAsset, list: GalleryAsset[]) {
    setSoloMedia(false);
    setViewerList(list);
    setViewer(asset);
  }
  function pageViewer(direction: number) {
    setViewer(current => {
      if (!current) return null;
      const index = viewerList.findIndex(item => item.id === current.id);
      return viewerList[index + direction] ?? current;
    });
  }
  const [viewerRenaming, setViewerRenaming] = useState(false);
  const [viewerRenameDraft, setViewerRenameDraft] = useState('');
  const [confirmViewerDelete, setConfirmViewerDelete] = useState(false);
  const [againJob, setAgainJob] = useState<GpuJob | null>(null);
  const [loginRefresh, setLoginRefresh] = useState(0);
  const [refreshingJobs, setRefreshingJobs] = useState(false);
  const idempotencyKey = useRef('');
  const retryKeys = useRef<Record<string, string>>({});
  const instanceRetentionKeys = useRef<Record<string, string>>({});
  const quickEnableKeys = useRef<Record<string, string>>({});
  const jobSequence = useRef(0);
  const assetRevision = useRef(0);
  const userId = currentUser?.id ?? '';
  const warnedDraft = useRef(false);
  const draftId = draftStorageKey(userId, projectId, workflowId);
  const draftReady = useRef('');
  const paramsRef = useRef(params);
  paramsRef.current = params;
  const workflowIdRef = useRef(workflowId);
  workflowIdRef.current = workflowId;
  const incomingDraft = useRef<{ projectId: string; workflowId: string; params: Record<string, unknown> } | null>(null);
  const draftLocation = useRef({ userId: '', projectId: '', workflowId: '' });

  function selectRuntime(next: Provider) {
    userSelectedRuntime.current = true;
    setRuntime(next);
  }

  const activeProject = projects.find((p) => p.id === projectId);
  const workflowFamilies = useMemo(() => groupWorkflowFamilies(workflows), [workflows]);
  const modeCount = useMemo(() => ({
    image: workflowFamilies.filter((f) => f.category === 'image').length,
    video: workflowFamilies.filter((f) => f.category === 'video').length,
    audio: workflowFamilies.filter((f) => f.category === 'audio').length,
  }), [workflowFamilies]);
  const activeWorkflow = workflows.find((item) => item.id === workflowId);
  const activeFamily = activeWorkflow ? workflowFamilies.find((f) => f.key === activeWorkflow.workflow_key) : undefined;

  useEffect(() => {
    if (projectId && activeWorkflow && activeFamily && createCategory === activeFamily.category) {
      lastWorkflowByCategory.current.set(`${projectId}:${createCategory}`, activeWorkflow.id);
    }
  }, [projectId, createCategory, activeFamily, activeWorkflow]);

  useEffect(() => {
    if (workflows.length === 0) return;
    const categoryFamilies = workflowFamilies.filter((f) => f.category === createCategory);
    if (categoryFamilies.length > 0) {
      if (activeFamily?.category === createCategory) return;
      const previousId = lastWorkflowByCategory.current.get(`${projectId}:${createCategory}`);
      const previousWf = categoryFamilies.flatMap(pickableWorkflows).find((wf) => wf.id === previousId);
      const preferred = pickPreferredFamily(categoryFamilies);
      const target = previousWf ?? (preferred ? pickDefaultWorkflow(preferred) : undefined);
      if (target) {
        setModelId(target.model_id);
        setWorkflowId(target.id);
      }
      return;
    }
    if (createCategory !== 'audio') {
      const fallback: CreationCategory = activeFamily?.category
        ?? pickPreferredFamily(workflowFamilies)?.category
        ?? 'image';
      if (fallback !== createCategory) {
        createCategoryRef.current = fallback;
        setCreateCategory(fallback);
      }
    }
  }, [createCategory, workflows.length, activeFamily, workflowFamilies, projectId]);

  function selectCreateCategory(next: CreationCategory, options: { openCreate?: boolean } = {}) {
    const { openCreate = true } = options;
    userSelectedCategory.current = true;
    if (projectId && activeWorkflow && activeFamily && !(createCategory === 'audio' && modeCount.audio === 0)) {
      lastWorkflowByCategory.current.set(`${projectId}:${activeFamily.category}`, activeWorkflow.id);
    }
    createCategoryRef.current = next;
    setCreateCategory(next);
    const targetFamilies = workflowFamilies.filter((f) => f.category === next);
    if (targetFamilies.length > 0 && activeFamily?.category !== next) {
      const previousId = lastWorkflowByCategory.current.get(`${projectId}:${next}`);
      const previousWf = targetFamilies.flatMap(pickableWorkflows).find((wf) => wf.id === previousId);
      const preferred = pickPreferredFamily(targetFamilies);
      const target = previousWf ?? (preferred ? pickDefaultWorkflow(preferred) : undefined);
      if (target) {
        setModelId(target.model_id);
        setWorkflowId(target.id);
      }
    }
    if (openCreate) setTab('创作');
  }
  const configuredRuntimeCap = settings?.budget?.max_runtime_minutes;
  const runtimeCap = typeof configuredRuntimeCap === 'number' ? Math.min(configuredRuntimeCap, 1440) : 30;
  const maxRuntime = requestedRuntime ?? resolveDefaultMaxRuntime(
    manifest?.max_runtime_minutes ?? activeWorkflow?.manifest?.max_runtime_minutes,
    runtimeCap,
  );
  const runtimeError = runtime === 'colab' && (!Number.isInteger(maxRuntime) || maxRuntime < 1 || maxRuntime > runtimeCap)
    ? `请输入 1 到 ${runtimeCap} 分钟，实际运行受服务器上限约束。` : '';
  const previousTimeout = runtime === 'colab' && activeWorkflow && jobs.find((job) => {
    if (job.error_code !== 'gpu_timeout' || job.provider !== 'colab' || job.prep
      || job.workflow_key !== activeWorkflow.workflow_key
      || String(job.workflow_version) !== String(activeWorkflow.workflow_version)) return false;
    const previous = job.resolved_params || job.params;
    return previous && ['mode', 'length', 'width', 'height'].every((key) => previous[key] === params[key]);
  });
  const timedOutAt = previousTimeout ? previousTimeout.max_runtime_minutes : null;
  const timeoutRisk = timedOutAt && maxRuntime <= timedOutAt
    ? `相同模式和尺寸曾在 ${timedOutAt} 分钟上限内超时。可缩短视频、改用较少步数，或在运行设置中调高时限。` : '';

  const activeJobsCount = useMemo(() => {
    return jobs.filter((j) => !terminalStates.has(String(j.state || '').toLowerCase())).length;
  }, [jobs]);

  const enrichedJobs = useMemo(() => jobs.map((job) => {
    const instance = instances.find((item) => instanceIdOf(item) === job.instance_id);
    if (!instance) return job;
    const unretained = instance.retention_mode === 'save' && instance.state !== 'retained_idle';
    return {
      ...job,
      shared_instance: job.shared_instance || instance.is_shared,
      instance_state: instance.state,
      retention_mode: instance.retention_mode ?? job.retention_mode,
      idle_deadline_at: unretained ? null : (instance.idle_deadline_at ?? job.idle_deadline_at),
      retained_until: unretained ? null : (instance.retained_until ?? job.retained_until),
      runtime_deleted: instance.state === 'deleted',
    };
  }), [jobs, instances]);

  const trackedJobs = useRef(new Set<string>());
  const [completedIds, setCompletedIds] = useState(() => new Set<string>());
  useEffect(() => {
    const finished: string[] = [];
    for (const job of jobs) {
      if (job.project_id !== projectId || job.prep) continue;
      if (!terminalStates.has(job.state || '')) trackedJobs.current.add(job.id);
      else if (trackedJobs.current.delete(job.id) && ['completed', 'succeeded'].includes(job.state || '')) finished.push(job.id);
    }
    if (!finished.length) return;
    setCompletedIds(previous => new Set([...previous, ...finished]));
    setToast({ tone: 'success', message: '作品已生成，可在创作页的近期作品中查看。' });
  }, [jobs, projectId]);

  const completedOutputsSignature = useMemo(() => jobs
    .filter((job) => ['completed', 'succeeded'].includes(String(job.state || '').toLowerCase()))
    .map((job) => `${job.id}:${(job.output_asset_ids || []).join(',')}`)
    .join('|'), [jobs]);
  const galleryProjectId = galleryFor?.projectId === projectId && galleryFor.outputs === completedOutputsSignature
    ? projectId : undefined;

  const projectReferenceAssets = useMemo(
    () => mergeProjectReferenceAssets(referenceImages, gallery, projectId),
    [referenceImages, gallery, projectId],
  );

  const uploadedAssets = useMemo(
    () => referenceImages
      .filter((asset) => !asset.source_job_id && !asset.gpu_job_id && (!asset.project_id || asset.project_id === projectId))
      .sort((a, b) => String(b.created_at ?? '').localeCompare(String(a.created_at ?? ''))),
    [referenceImages, projectId],
  );

  useEffect(() => {
    setViewerRenaming(false);
    setViewerRenameDraft(viewer?.filename || '');
    setConfirmViewerDelete(false);
  }, [viewer?.id]);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    const syncFullscreen = () => setIsFullscreen(Boolean(document.fullscreenElement));
    syncFullscreen();
    document.addEventListener('fullscreenchange', syncFullscreen);
    return () => document.removeEventListener('fullscreenchange', syncFullscreen);
  }, []);

  useEffect(() => {
    if (!viewerIsVisual) setSoloMedia(false);
    if (soloMedia) setViewerRenaming(false);
    if (!viewer && typeof document !== 'undefined' && document.fullscreenElement) {
      void document.exitFullscreen().catch(() => {});
    }
  }, [viewer, viewerIsVisual, soloMedia]);

  const hasUsableColab = useMemo(
    () => resolveDefaultProvider(settings, accounts, null) === 'colab',
    [settings, accounts],
  );

  useEffect(() => {
    if (!oauthReturnRef.current.justConnected || typeof window === 'undefined') return;
    window.history.replaceState(null, '', oauthReturnRef.current.cleanUrl);
  }, []);

  useEffect(() => {
    function readHash() {
      const route = studioRoute(window.location.hash);
      setTab(route.tab);
      if (route.tab === '设置') setSettingsSection(route.section ?? 'accounts');
    }
    window.addEventListener('hashchange', readHash);
    return () => window.removeEventListener('hashchange', readHash);
  }, []);

  const loggedIn = currentUser !== null;
  useEffect(() => {
    if (!loggedIn) return;
    const hash = tab === '设置' ? `#settings/${settingsSection}` : `#${tabPaths[tab]}`;
    if (window.location.hash !== hash) window.history.replaceState(window.history.state, '', hash);
    window.scrollTo(0, 0);
  }, [tab, settingsSection, loggedIn]);

  useEffect(() => {
    setError('');
    setJobError('');
    setToast(current => current?.tone === 'error' ? null : current);
  }, [tab]);

  useEffect(() => {
    if (!settings) return;
    if (settings.offline_mode || settings.real_enabled === false) {
      setRuntime('mock');
      return;
    }
    const sharedOnline = instances.some(item => item.is_shared && item.provider === 'colab' && instanceQueueable(item));
    if (!userSelectedRuntime.current && (sharedOnline || resolveDefaultProvider(settings, accounts, runtimeChoice.accountId) === 'colab')) {
      setRuntime('colab');
    }
  }, [settings, accounts, instances, runtimeChoice.accountId]);

  useEffect(() => {
    let alive = true;
    getMe().then(
      (profile) => { if (alive) setCurrentUser(profile); },
      (cause) => { if (alive) setProfileError(apiMessage(cause)); },
    );
    return () => { alive = false; };
  }, [loginRefresh]);

  useEffect(() => {
    if (!loggedIn) return;
    let alive = true;
    Promise.allSettled([
      getProjects(),
      getGpuModels(),
      getGpuWorkflows(),
      getGpuPresets(),
      getGpuSettings(),
      getGpuUsage(),
    ]).then((results) => {
      if (!alive) return;
      const [projR, modR, wfR, preR, setR, useR] = results;
      if (projR.status === 'fulfilled') {
        setProjects(projR.value);
        // Restore the last chosen project when it still exists; otherwise fall back to the first one.
        const list = projR.value;
        setProjectId((curr) => {
          if (curr && list.some((p) => p.id === curr)) return curr;
          const saved = savedProjectId();
          return (saved && list.some((p) => p.id === saved) ? saved : list[0]?.id) || '';
        });
      } else setError(apiMessage(projR.reason));
      if (modR.status === 'fulfilled') setModels(modR.value);
      if (wfR.status === 'fulfilled') {
        const list = wfR.value;
        setWorkflows(list);
        const curr = workflowIdRef.current;
        if (!curr || !list.some((w) => w.id === curr)) {
          const loadedFamilies = groupWorkflowFamilies(list);
          const desiredCategory = createCategoryRef.current;
          let chosen: GpuWorkflow | undefined;
          if (userSelectedCategory.current) {
            const desiredFamilies = loadedFamilies.filter((f) => f.category === desiredCategory);
            const preferred = pickPreferredFamily(desiredFamilies);
            chosen = preferred ? pickDefaultWorkflow(preferred) : undefined;
          }
          if (!chosen) {
            chosen = list.find((w) => w.active && w.state === 'published')
              || list.find((w) => w.state === 'published')
              || list[0];
          }
          if (chosen) {
            setModelId(chosen.model_id);
            setWorkflowId(chosen.id);
            const chosenCategory = workflowCategory(chosen);
            if (!userSelectedCategory.current
              || (desiredCategory !== 'audio' && !loadedFamilies.some((f) => f.category === desiredCategory))) {
              createCategoryRef.current = chosenCategory;
              setCreateCategory(chosenCategory);
            }
          } else {
            setWorkflowId('');
          }
        }
      }
      if (preR.status === 'fulfilled') setPresets(preR.value);
      if (setR.status === 'fulfilled') setSettings(setR.value);
      if (useR.status === 'fulfilled') setUsage(useR.value);
    }).catch((cause) => alive && setError(apiMessage(cause)));
    return () => { alive = false; };
  }, [loggedIn, loginRefresh]);

  useEffect(() => {
    idempotencyKey.current = '';
  }, [projectId, workflowId, runtime, batchCount, params, loras, runtimeChoice]);

  useEffect(() => {
    if (!loggedIn) return;
    let alive = true;
    let inFlight: Promise<void> | null = null;
    const loadResources = async () => {
      try {
        const [accountResult, instanceResult] = await Promise.all([
          apiFetch<unknown>('/api/gpu/accounts'),
          listGpuInstances(),
        ]);
        if (!alive) return;
        const nextAccounts = (Array.isArray(accountResult) ? accountResult : record(accountResult) && Array.isArray(accountResult.data) ? accountResult.data : []) as GpuAccount[];
        const nextInstances = instanceResult as unknown as GpuInstance[];
        setAccounts(uniqueBy(nextAccounts, (account) => account.account_id));
        setInstances(uniqueBy(nextInstances, (instance) => instanceIdOf(instance)));
        setResourceError('');
      } catch (cause) {
        if (alive) setResourceError(`账号/实例：${apiMessage(cause)}`);
      }
    };
    const refreshResources = () => inFlight ??= loadResources().finally(() => { inFlight = null; });
    resourceRefresh.current = async () => {
      // A poll started before a write or conflict can still return the previous version.
      if (inFlight) await inFlight;
      if (alive) await refreshResources();
    };
    void refreshResources();
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      void refreshResources();
    }, resourceInterval);
    const onVisibility = () => {
      if (!document.hidden) void refreshResources();
    };
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility);
    return () => {
      alive = false;
      resourceRefresh.current = null;
      window.clearInterval(timer);
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [loggedIn, resourceInterval]);

  useEffect(() => {
    if (!modelId) return;
    const allowed = workflows.filter((w) => w.model_id === modelId);
    if (workflowId && !allowed.some((w) => w.id === workflowId)) {
      draftReady.current = '';
      setWorkflowId('');
      setManifest(null);
      setParams({});
    }
  }, [modelId, workflows, workflowId, projectId]);

  useEffect(() => {
    if (!workflowId || !projectId) return;
    const previous = draftLocation.current;
    const sameProject = previous.userId === userId && previous.projectId === projectId;
    const from = workflows.find(w => w.id === previous.workflowId);
    const to = workflows.find(w => w.id === workflowId);
    const carried = sameProject && from && to && from.id !== to.id && workflowCategory(from) !== 'audio' && workflowCategory(from) === workflowCategory(to)
      ? carriedDraft(paramsRef.current) : null;
    const pending = incomingDraft.current;
    const forced = pending?.projectId === projectId && pending.workflowId === workflowId ? pending.params : null;
    incomingDraft.current = null;
    draftReady.current = '';
    if (previous.workflowId && previous.workflowId !== workflowId && !forced) {
      setMaxRuntime(null);
    }
    draftLocation.current = { userId, projectId, workflowId };
    let alive = true;
    const requestWorkflow = workflowId;
    const requestProject = projectId;
    setManifest(null);
    setLoras([]);
    setLoading('schema');
    getGpuWorkflowSchema(workflowId).then((next) => {
      if (!alive) return;
      const saved = forced ?? readWorkflowDraft(userId, requestProject, requestWorkflow);
      setManifest(next);
      setLoras(restoreLoras(to?.workflow_key, saved?.$loras));
      draftReady.current = draftId;
      setParams(mergeWorkflowDraft(next, saved, forced ? null : carried));
    }).catch((cause) => alive && setError(`参数 schema：${apiMessage(cause)}`)).finally(() => alive && setLoading(''));
    return () => { alive = false; };
  }, [userId, workflowId, projectId]);

  useEffect(() => {
    if (draftReady.current !== draftId || !workflowId || !projectId) return;
    const saved = writeWorkflowDraft(userId, projectId, workflowId, loras.length ? { ...params, $loras: loras } : params);
    if (!saved && !warnedDraft.current) {
      setToast({ tone: 'info', message: '浏览器存储不可用或草稿过大，当前修改仅保留在此页面。' });
    }
    warnedDraft.current = !saved;
  }, [params, loras, userId, projectId, workflowId]);

  useEffect(() => {
    if (!projectId || !loggedIn) return;
    let alive = true;
    let inFlight = false;
    const refresh = async () => {
      if (inFlight) return;
      inFlight = true;
      const seq = ++jobSequence.current;
      setRefreshingJobs(true);
      try {
        const next = await getGpuJobs(projectId);
        if (!alive || seq !== jobSequence.current) return;
        setJobs(next.filter((j) => j.project_id === projectId));
        setJobError('');
      } catch (cause) {
        if (alive && seq === jobSequence.current) setJobError(apiMessage(cause));
      } finally {
        inFlight = false;
        if (alive && seq === jobSequence.current) setRefreshingJobs(false);
      }
    };
    void refresh();
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      void refresh();
    }, 4000);
    const onVisibility = () => {
      if (!document.hidden) void refresh();
    };
    if (typeof document !== 'undefined') document.addEventListener('visibilitychange', onVisibility);
    return () => {
      alive = false;
      window.clearInterval(timer);
      if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibility);
      ++jobSequence.current;
    };
  }, [projectId, loggedIn]);

  const detailActive = Boolean(detail && !terminalStates.has(String(detail.state || '').toLowerCase()));

  useEffect(() => {
    setDetailError('');
    if (!detail || !loggedIn || !detailActive) return;
    const jobId = detail.id;
    let alive = true;
    let timer: number;
    const refreshDetail = async () => {
      let finished = false;
      try {
        const next = await getGpuJob(jobId);
        if (!alive) return;
        setDetail((current) => current?.id === jobId ? next : current);
        setDetailError('');
        finished = terminalStates.has(String(next.state || '').toLowerCase());
      } catch (cause) {
        if (alive) setDetailError(apiMessage(cause));
      } finally {
        if (alive && !finished) timer = window.setTimeout(() => void refreshDetail(), 4000);
      }
    };
    timer = window.setTimeout(() => void refreshDetail(), 4000);
    return () => { alive = false; window.clearTimeout(timer); };
  }, [detail?.id, detailActive, loggedIn]);

  useEffect(() => {
    setDetail(null);
    setDeleteTarget(null);
    setMissingSources(new Set());
    setViewer(null);
    setViewerList([]);
    setGallery([]);
    setGalleryFor(undefined);
    setJobs([]);
    setReferenceImages([]);
    if (!loggedIn) {
      setAssetDrafts({});
      setBatchCounts({});
    }
  }, [projectId, loggedIn]);

  useEffect(() => {
    if (!projectId || !loggedIn) return;
    let alive = true;
    const revision = assetRevision.current;
    getReferenceAssets(projectId).then((next) => {
      if (alive && revision === assetRevision.current) setReferenceImages(referenceAssets(next));
    }).catch((cause) => {
      if (alive) setError(`素材：${apiMessage(cause)}`);
    });
    return () => { alive = false; };
  }, [projectId, loggedIn, tab, completedOutputsSignature]);

  useEffect(() => {
    if (!projectId || !loggedIn) return;
    let alive = true;
    const revision = assetRevision.current;
    getGpuGallery(projectId).then((next) => {
      if (!alive || revision !== assetRevision.current) return;
      setGallery(next);
      setGalleryFor({ projectId, outputs: completedOutputsSignature });
    }).catch((cause) => alive && setError(`作品：${apiMessage(cause)}`));
    return () => { alive = false; };
  }, [projectId, loggedIn, tab, completedOutputsSignature]);

  useEffect(() => {
    if (!loggedIn || (!completedOutputsSignature && tab !== '设置')) return;
    let alive = true;
    const read = () => getGpuUsage().then(next => alive && setUsage(next)).catch(() => undefined);
    void read();
    const timer = tab === '设置' ? window.setInterval(read, 60000) : undefined;
    return () => { alive = false; window.clearInterval(timer); };
  }, [loggedIn, tab, completedOutputsSignature]);

  useEffect(() => {
    if (againJob && (againJob.resolved_params || againJob.params)) {
      const raw = { ...againJob.params, ...againJob.resolved_params };
      const versions = workflows.filter(item => item.workflow_key === againJob.workflow_key);
      const original = versions.find(item => String(item.workflow_version) === String(againJob.workflow_version));
      const audio = workflowCategory(original ?? { workflow_key: againJob.workflow_key || '' }) === 'audio';
      const workflow = audio && original?.state !== 'published'
        ? versions.find(item => item.state === 'published') : original;
      if (audio && !workflow) {
        setToast({ tone: 'info', message: '该音乐工作流尚未发布，请联系管理员。' });
        setAgainJob(null);
        return;
      }
      const restored = workflow && isMusicWorkflow(workflow)
        ? sanitizeMusicReuseParams(raw, workflow.manifest)
        : audio && workflow?.manifest?.parameters ? mergeWorkflowDraft(workflow.manifest, { ...raw, seed: -1 }, null) : raw;
      userSelectedCategory.current = true;
      const targetCategory = workflowCategory(workflow ?? original ?? { workflow_key: againJob.workflow_key || '' });
      createCategoryRef.current = targetCategory;
      setCreateCategory(targetCategory);
      setModelId(String(workflow?.model_id || againJob.model_id || ''));
      const picks = workflow ? jobLoras(userId, againJob) : [];
      if (workflow && workflow.id !== workflowIdRef.current) {
        incomingDraft.current = { projectId, workflowId: workflow.id, params: { ...restored, $loras: picks } };
        setWorkflowId(workflow.id);
      } else {
        setParams(restored);
        setLoras(picks);
      }
      setAgainJob(null);
      setTab('创作');
    }
  }, [againJob, workflows]);

  function chooseProject(id: string) {
    if (id !== currentProjectId.current) {
      ++detailSequence.current;
      setDetail(null);
      setDeleteTarget(null);
    }
    setProjectId(id);
    saveProjectId(id);
  }

  function inspectJob(id: string) {
    const seq = ++detailSequence.current;
    void action('inspect', async () => {
      const next = await getGpuJob(id);
      if (seq === detailSequence.current) setDetail(next);
    });
  }

  async function createLocalProject(title: string): Promise<boolean> {
    try {
      const created = await createProject(title);
      setProjects((curr) => [created, ...curr]);
      chooseProject(created.id);
      return true;
    } catch (cause) {
      setToast({ tone: 'error', message: apiMessage(cause) });
      return false;
    }
  }

  async function refreshJobs() {
    if (!projectId) return;
    const seq = ++jobSequence.current;
    setRefreshingJobs(true);
    try {
      const next = await getGpuJobs(projectId);
      if (currentProjectId.current !== projectId || seq !== jobSequence.current) return;
      setJobs(next.filter((j) => j.project_id === projectId));
      setJobError('');
    } catch (cause) {
      if (seq === jobSequence.current) setJobError(apiMessage(cause));
    } finally {
      if (seq === jobSequence.current) setRefreshingJobs(false);
    }
  }

  async function handleUpload(file: File, options: { autoSelect?: boolean } = {}): Promise<GalleryAsset | null> {
    const { autoSelect = true } = options;
    const uploadProjectId = projectId;
    if (!uploadProjectId) return null;
    setUploadProgress((curr) => ({ ...curr, [file.name]: 0 }));
    try {
      const asset = await uploadAsset(uploadProjectId, file, (progress) => {
        if (currentProjectId.current === uploadProjectId) setUploadProgress((curr) => ({ ...curr, [file.name]: progress }));
      });
      if (currentProjectId.current !== uploadProjectId || asset.project_id !== uploadProjectId) return null;
      setReferenceImages((curr) => [asset, ...curr.filter((item) => item.id !== asset.id)]);
      if (autoSelect) setSelectedAssets((curr) => [...new Set([...curr, asset.id])]);
      return asset;
    } catch (cause) {
      if (currentProjectId.current === uploadProjectId) setError(`上传 ${file.name}：${apiMessage(cause)}`);
      return null;
    } finally {
      if (currentProjectId.current === uploadProjectId) setUploadProgress((curr) => {
        const next = { ...curr };
        delete next[file.name];
        return next;
      });
    }
  }

  async function submitJob() {
    if (submitting.current || loading === 'schema' || !projectId || !modelId || !workflowId || !activeWorkflow) return;
    const music = isMusicWorkflow(activeWorkflow);
    if (music && (musicBudget(params).exceeded || !String(params.caption ?? '').trim())) {
      setError('请填写风格描述，并将描述和歌词控制在 4096 字符内。');
      return;
    }
    if (runtimeError) {
      setError(runtimeError);
      return;
    }
    if (runtime === 'mock' && loras.some(item => item.drive)) {
      setError('我的 Drive LoRA 需要真实 GPU，请切换到 Colab 或取消选择。');
      return;
    }
    const missingAssets = splitParams(manifest).assets.filter(({ key, param }) => {
      if (param.required !== true) return false;
      const value = params[key];
      return value === undefined || value === null || (typeof value === 'string' && value.trim() === '');
    });
    if (missingAssets.length > 0) {
      const names = missingAssets.map(({ key, param }) => friendlyLabel(key, param.label || param.name || key)).join('、');
      setError(`请先选择或上传必填参考图：${names}`);
      return;
    }
    submitting.current = true;
    if (!idempotencyKey.current) idempotencyKey.current = keyId();
    setLoading('submit');
    setError('');
    try {
      const decision = resolveInstanceSubmission(runtimeChoice, instances);
      if (!decision.ok) {
        setRuntimeChoice({ ...runtimeChoice, accountId: decision.accountId, instanceId: decision.instanceId });
        setError(decision.message);
        return;
      }
      const pinned = instances.find(item => decision.instanceId && instanceIdOf(item) === decision.instanceId);
      if (pinned?.is_shared) {
        const reason = sharedIncompatibility(pinned, sharedWorkflow(activeWorkflow, models, manifest));
        if (pinned.provider !== runtime || reason) {
          setError(reason || '所选共享机与运行方式不匹配');
          return;
        }
      }
      const validAssetIds = new Set(projectReferenceAssets.filter((a) => a.project_id === projectId).map((a) => a.id));
      const hasAssetParamSlots = splitParams(manifest).assets.length > 0;
      const effectiveGpuSelection = runtime === 'colab' && !decision.instanceId
        ? (runtimeChoice.gpuSelection || 'workflow')
        : 'workflow';
      const effectiveRequestedSpec = runtime === 'colab' && !decision.instanceId && effectiveGpuSelection === 'specific'
        ? (runtimeChoice.requestedSpec || buildGpuSpecOptions(specs)[0]?.key || null)
        : null;
      const body = {
        project_id: projectId,
        model_id: modelId,
        workflow_key: activeWorkflow.workflow_key,
        workflow_version: activeWorkflow.workflow_version,
        params: music ? musicPayload(params, manifest) : params,
        ...loraPayload(activeWorkflow.workflow_key, loras),
        asset_ids: hasAssetParamSlots
          ? assetIdsFromParams(params, validAssetIds)
          : supportsReferences(manifest)
            ? [...new Set([...selectedAssets.filter((id) => validAssetIds.has(id)), ...assetIdsFromParams(params, validAssetIds)])]
            : [],
        execution_policy: {
          provider: runtime,
          max_runtime_minutes: runtime === 'colab' ? maxRuntime : Math.min(30, runtimeCap),
          allocation: decision.allocation,
          gpu_selection: effectiveGpuSelection,
          ...(effectiveRequestedSpec ? { requested_spec: effectiveRequestedSpec } : {}),
          queue_mode: decision.queueMode,
          ...(runtime === 'colab' ? (() => {
            const mode = runtimeChoice.failureRetry || 'alloc';
            const normalizedMax = normalizeRetryMax(mode, runtimeChoice.failureRetryMax);
            return {
              failure_retry: normalizedMax === 0 ? 'none' : mode,
              failure_retry_max: normalizedMax,
            };
          })() : {}),
          account_id: decision.accountId,
          instance_id: decision.instanceId,
          lifecycle: runtimeChoice.lifecycle,
          retain_idle_minutes: runtimeChoice.retainIdleMinutes,
        },
      };
      if (runtime === 'mock' || batchCount > 1) {
        // 批次沿用用户选定的账号、实例与生命周期，不再静默改成 batch。
        const requests = Array.from({ length: batchCount }, (_, index) => {
          const seed = body.params.seed;
          if (typeof seed !== 'number' || seed < 0) return body;
          const next = music ? (seed + index) % 4294967296 : seed + index;
          return { ...body, params: { ...body.params, seed: next } };
        });
        const batch = await createGpuBatch(requests, runtimeChoice.lifecycle,
          runtimeChoice.retainIdleMinutes * 60, idempotencyKey.current);
        rememberLoras(userId, projectId, batch.job_ids || [], loras);
        batch.job_ids?.forEach(id => trackedJobs.current.add(id));
        setLastSubmittedJobId(batch.job_ids?.[0] ?? null);
      } else {
        const created = await createGpuJob(body, idempotencyKey.current);
        if (created?.id) {
          rememberLoras(userId, projectId, [created.id], loras);
          trackedJobs.current.add(created.id);
          setLastSubmittedJobId(created.id);
        }
      }
      setToast({ tone: 'success', message: `已提交 ${batchCount} 个生成任务，可继续编辑提示词。` });
      idempotencyKey.current = '';
      await refreshJobs();
      resourceRefresh.current?.();
    } catch (cause) {
      const code = cause instanceof ApiError ? cause.code : '';
      if (code !== 'NETWORK_TIMEOUT') idempotencyKey.current = '';
      if (code === 'INSTANCE_UNAVAILABLE' || code === 'INSTANCE_NOT_FOUND' || code === 'SHARED_INSTANCE_DRAINING' || (code === 'NOT_FOUND' && runtimeChoice.instanceId)) {
        const decision = resolveInstanceSubmission(runtimeChoice, instances);
        setRuntimeChoice({ ...runtimeChoice, accountId: decision.accountId || runtimeChoice.accountId, instanceId: null });
        setError('所选 GPU 机器已释放或不能复用。这次没有提交任务，也没有换账号。请再点一次立即生成，改为自动分配，或另选一台可用机器。');
      } else if (code === 'NETWORK_TIMEOUT') {
        setError(`提交任务：${apiMessage(cause)}。网络中断时请先查看「任务」记录确认是否已经提交，不要连续改参数重试。`);
      } else {
        setError(`提交任务：${apiMessage(cause)}。这次没有确认任务已创建。`);
      }
    } finally {
      submitting.current = false;
      setLoading('');
    }
  }

  async function action(name: string, operation: () => Promise<unknown>) {
    setLoading(name);
    setError('');
    if (['retry', 'cancel', 'retain', 'unretain', 'inspect'].includes(name)) setJobError('');
    try {
      await operation();
    } catch (cause) {
      const msg = apiMessage(cause);
      setError(msg);
      if (['retry', 'cancel', 'retain', 'unretain', 'inspect'].includes(name)) setJobError(msg);
    } finally {
      setLoading('');
    }
  }

  async function importWorkflow(raw: string) {
    try {
      const value = JSON.parse(raw) as unknown;
      const source = record(value) && record(value.workflow) ? value.workflow : value;
      if (!record(source) || !record(source.manifest) || !record(source.api_graph) || !record(source.object_info)) {
        throw new Error('JSON 必须包含 manifest、api_graph、object_info');
      }
      await action('import', async () => {
        const workflow = await importGpuWorkflow(value as never);
        setWorkflows((curr) => [workflow, ...curr.filter((item) => item.id !== workflow.id)]);
        setToast({ tone: 'success', message: '工作流已作为草稿导入，请校验后发布。' });
      });
    } catch (cause) {
      setError(`导入失败：${apiMessage(cause)}`);
    }
  }

  function reportAssetError(message: string) {
    setError(message);
    setToast({ tone: 'error', message });
  }

  async function reuseAsset(asset: GalleryAsset) {
    const sourceJobId = asset.source_job_id || asset.gpu_job_id;
    if (!sourceJobId) {
      reportAssetError('该素材没有来源任务记录。');
      return;
    }
    if (missingSources.has(sourceJobId)) {
      setToast({ tone: 'info', message: sourceDeletedMessage });
      return;
    }
    try {
      const job = await getGpuJob(sourceJobId);
      setViewer(null);
      setAgainJob(job);
    } catch (cause) {
      if (cause instanceof ApiError && cause.status === 404) {
        markMissingSource(sourceJobId);
        setToast({ tone: 'info', message: sourceDeletedMessage });
      } else reportAssetError(`再次生成：${apiMessage(cause)}`);
    }
  }

  function sendToVideo(assets: GalleryAsset[], slot: VideoSlot) {
    const videos = workflows.filter(item => workflowCategory(item) === 'video');
    const wf = videoTarget(videos, slot);
    if (!wf) {
      setToast({ tone: 'info', message: `暂无已发布的${slot === 'first_frame' ? '首帧' : '多参考图'}生视频工作流。` });
      return;
    }
    const imageIds = new Set(projectReferenceAssets.filter(a => a.mime.startsWith('image/')).map(a => a.id));
    if (assets.some(a => !imageIds.has(a.id))) {
      setToast({ tone: 'info', message: '请使用当前项目中的真实图片，模拟作品无法作为参考图。' });
      return;
    }
    if (assets.some(a => !['image/png', 'image/jpeg', 'image/webp'].includes(a.mime))) {
      setToast({ tone: 'info', message: '参考图仅支持 PNG、JPEG 和 WebP。' });
      return;
    }
    const same = wf.id === workflowId && draftReady.current === draftId;
    const base = same ? params : readWorkflowDraft(userId, projectId, wf.id) ?? {};
    const next = prefillVideo(wf, slot, cleanVideoDraft(base, imageIds), assets.map(a => a.id));
    if (!next) {
      setToast({ tone: 'info', message: '参考图位置不足，最多 6 张。请先移除部分参考图再添加。' });
      return;
    }
    if (same) setParams(next);
    else {
      writeWorkflowDraft(userId, projectId, wf.id, next);
      setModelId(wf.model_id);
      setWorkflowId(wf.id);
    }
    if (viewer) void closeViewer();
    userSelectedCategory.current = true;
    createCategoryRef.current = 'video';
    setCreateCategory('video');
    setTab('创作');
    window.scrollTo(0, 0);
    setToast({ tone: 'success', message: slot === 'first_frame' ? '已将图片设为视频首帧。' : '已将所选图片加入视频参考图。' });
  }

  async function favoriteBatch(assets: GalleryAsset[]) {
    let failed = 0;
    for (const asset of assets) {
      try { syncUpdatedAsset(await updateAsset(asset.id, true)); }
      catch { failed++; }
    }
    setToast(failed ? { tone: 'error', message: `有 ${failed} 项未能收藏，请重试。` }
      : { tone: 'success', message: `已收藏 ${assets.length} 项。` });
  }

  function syncUpdatedAsset(next: GalleryAsset) {
    setViewerList(curr => curr.map(a => a.id === next.id ? next : a));
    setGallery((curr) => curr.map((i) => i.id === next.id ? next : i));
    setReferenceImages((curr) => curr.map((i) => i.id === next.id ? next : i));
    setViewer((curr) => curr?.id === next.id ? next : curr);
  }

  function cleanupDeletedAssetIds(ids: Set<string>, targetProjectId = projectId) {
    if (!ids.size) return;
    const sameProject = currentProjectId.current === targetProjectId;
    if (sameProject) {
      player.current?.remove(ids);
      ++assetRevision.current;
      setGallery((curr) => curr.filter((i) => !ids.has(i.id)));
      setReferenceImages((curr) => curr.filter((i) => !ids.has(i.id)));
    }
    setAssetDrafts(current => Object.fromEntries(Object.entries(current)
      .map(([key, assets]) => [key, JSON.parse(key)[0] === targetProjectId
        ? assets.filter(id => !ids.has(id)) : assets])));
    setShares(rows => rows.filter(row => !ids.has(row.asset_id)));
    setViewerList(curr => curr.filter(a => !ids.has(a.id)));
    setViewer((curr) => curr && ids.has(curr.id) ? null : curr);
    function cleanParams(curr: Record<string, unknown>) {
      const refKeys = Object.keys(curr)
        .filter((key) => /^ref_\d+$/i.test(key))
        .sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
      const refKeySet = new Set(refKeys);
      let changed = false;
      const next: Record<string, unknown> = { ...curr };
      if (refKeys.length > 0 && refKeys.some((key) => typeof curr[key] === 'string' && ids.has(String(curr[key])))) {
        changed = true;
        const surviving = refKeys
          .map((key) => curr[key])
          .filter((value) => value !== undefined && value !== null && value !== '' && !(typeof value === 'string' && ids.has(value)));
        refKeys.forEach((key, idx) => {
          next[key] = surviving[idx] ?? '';
        });
      }
      for (const [key, value] of Object.entries(curr)) {
        if (refKeySet.has(key)) continue;
        if (typeof value === 'string' && ids.has(value)) {
          changed = true;
          next[key] = '';
        }
      }
      return changed ? next : curr;
    }
    if (sameProject) setParams(cleanParams);
    for (const workflow of workflows) {
      const draft = readWorkflowDraft(userId, targetProjectId, workflow.id);
      if (!draft) continue;
      const next = cleanParams(draft);
      if (next !== draft) writeWorkflowDraft(userId, targetProjectId, workflow.id, next);
    }
  }

  async function favorite(asset: GalleryAsset) {
    try {
      const next = await updateAsset(asset.id, !asset.favorite);
      syncUpdatedAsset(next);
    } catch (cause) {
      reportAssetError(apiMessage(cause));
    }
  }

  async function rename(asset: GalleryAsset, filename: string): Promise<boolean> {
    setError('');
    try {
      const next = await renameAsset(asset.id, filename);
      syncUpdatedAsset(next);
      return true;
    } catch (cause) {
      reportAssetError(`重命名失败：${apiMessage(cause)}`);
      return false;
    }
  }

  async function remove(asset: GalleryAsset) {
    setError('');
    try {
      await deleteAsset(asset.id);
      cleanupDeletedAssetIds(new Set([asset.id]));
    } catch (cause) {
      reportAssetError(`删除失败：${apiMessage(cause)}`);
    }
  }

  async function removeBatch(assets: GalleryAsset[]) {
    const ids = assets.map((item) => item.id).filter(Boolean);
    if (!ids.length) return;
    setError('');
    try {
      const res = await batchDeleteAssets(ids);
      cleanupDeletedAssetIds(new Set(res?.deleted_ids?.length ? res.deleted_ids : ids));
    } catch (cause) {
      setError(`批量删除失败：${apiMessage(cause)}`);
    }
  }

  async function savePreset(name: string) {
    if (!workflowId) return;
    await action('preset', async () => {
      const overrides = activeWorkflow && isMusicWorkflow(activeWorkflow)
        ? musicPayload(params, manifest ?? activeWorkflow.manifest) : params;
      const next = await saveGpuPreset({ name, workflow_version_id: workflowId, overrides });
      setPresets((curr) => [next, ...curr]);
    });
  }

  function applyPreset(preset: GpuPreset) {
    if (preset.workflow_version_id !== workflowId) {
      setError('预设版本不兼容。');
      return;
    }
    setParams({ ...params, ...preset.overrides });
  }

  async function checkGpu() {
    setSpecs([]);
    setSpecsNote('');
    await action('check', async () => {
      // Fetch after the click so login polling and recent authorizations cannot
      // turn a not-yet-loaded account directory into a disconnected result.
      const [currentAccounts, currentSettings] = await Promise.all([
        apiFetch<GpuAccount[]>('/api/gpu/accounts'),
        getGpuSettings(),
      ]);
      setAccounts(uniqueBy(currentAccounts, (account) => account.account_id));
      setSettings(currentSettings);
      const checkRequest = resolveGpuCheckRequest(currentSettings, currentAccounts, runtimeChoice.accountId || null);
      if (checkRequest.provider === 'mock') {
        // 真实 GPU 没启用、离线或没有可用账号：明确改查模拟，不假装查了真实机器
        setSpecs(await getGpuComputeSpecs('mock'));
        setSpecsNote(checkRequest.reason === 'offline'
          ? '站点处于离线测试模式，下面是「模拟」GPU，不是真实 Colab 机器。'
          : checkRequest.reason === 'real_disabled'
            ? '真实 GPU 未启用，下面是「模拟」GPU，不是真实 Colab 机器。'
            : runtimeChoice.accountId
              ? '所选 Google 账号未连接或已停用，下面是「模拟」GPU。请先到「设置」完成授权。'
              : '账号池没有已连接且启用的 Google 账号，下面是「模拟」GPU。请先到「设置」完成授权。');
        return;
      }
      setSpecs(await getGpuComputeSpecs('colab', checkRequest.accountId));
      setSpecsNote(runtimeChoice.accountId
        ? '已查询所选 Google 账号的 Colab：有申请资格不等于现在一定有空闲 GPU。'
        : '已按账号池选择 Google 账号并查询 Colab：有申请资格不等于现在一定有空闲 GPU。');
    });
  }

  async function runStop(kind: 'stop' | 'stop-instance', operation: () => Promise<void>) {
    if (stopPending.current) return;
    stopPending.current = true;
    setStopping(kind);
    try {
      await operation();
    } catch (cause) {
      setToast({ tone: 'error', message: apiMessage(cause) });
    } finally {
      stopPending.current = false;
      setStopping(null);
    }
  }

  async function stopCompute() {
    await runStop('stop', async () => {
      const result = await stopOwnGpuCompute();
      setConfirm(null);
      setToast({ tone: 'success', message: `已请求取消 ${result.cancelled} 个任务，释放 ${result.instances_stopping} 台空闲实例（含保留实例）。实际释放进度请查看实例中心。` });
      resourceRefresh.current?.();
      await refreshJobs();
    });
  }

  function changeRuntimeChoice(next: RuntimeChoice) {
    setRuntimeChoice(next);
    setBatchMode(next.lifecycle);
  }

  function openInstanceWorkbench(instance: GpuInstance) {
    const id = instanceIdOf(instance);
    if (!id) return;
    changeRuntimeChoice({ ...runtimeChoice, accountId: instance.account_id || null, instanceId: id });
    selectRuntime(instance.provider === 'mock' ? 'mock' : 'colab');
    openSettings('resources');
  }

  function continueInstance(instance: GpuInstance) {
    const id = instanceIdOf(instance);
    if (!id) return;
    changeRuntimeChoice({ ...runtimeChoice, accountId: instance.account_id || null, instanceId: id, queueMode: 'queue' });
    selectRuntime(instance.provider === 'mock' ? 'mock' : 'colab');
    setTab('创作');
  }

  async function retainInstanceById(instanceId: string, mode: 'retain' | 'save' = 'retain') {
    await action(mode === 'save' ? 'unretain' : 'retain', async () => {
      const operation = `${mode}:${instanceId}`;
      const writeKey = instanceRetentionKeys.current[operation] ||= `${mode}:${instanceId}:${keyId()}`;
      const updatedInstance = await apiFetch<GpuInstance>(`/api/gpu/instances/${encodeURIComponent(instanceId)}/retention`, {
        method: 'PATCH', headers: { 'Idempotency-Key': writeKey },
        body: JSON.stringify({ retention_mode: mode, idle_minutes: mode === 'retain' ? runtimeChoice.retainIdleMinutes : 0 }),
      });
      delete instanceRetentionKeys.current[operation];
      setInstances((current) => {
        const index = current.findIndex((item) => item.instance_id === updatedInstance.instance_id);
        const resolvedIndex = index >= 0 ? index : current.findIndex((item) => instanceIdOf(item) === instanceIdOf(updatedInstance));
        if (resolvedIndex < 0) return uniqueBy([updatedInstance, ...current], (instance) => instanceIdOf(instance));
        const next = [...current];
        next[resolvedIndex] = { ...next[resolvedIndex], ...updatedInstance, id: instanceIdOf(updatedInstance), instance_id: instanceIdOf(updatedInstance) };
        return next;
      });
      setJobs((current) => current.map((item) => item.instance_id === instanceId
        ? (mode === 'save'
          ? { ...item, lifecycle: 'save', retention_mode: 'save', retained_until: null, idle_deadline_at: null, instance_state: updatedInstance.state }
          : { ...item, lifecycle: 'retain', retention_mode: 'retain', retained_until: updatedInstance.retained_until ?? updatedInstance.idle_deadline_at, idle_deadline_at: updatedInstance.idle_deadline_at, instance_state: updatedInstance.state })
        : item));
      await refreshJobs();
    });
  }

  async function retainJob(job: GpuJob) {
    const instanceId = String(job.instance_id || '');
    if (!instanceId) { setJobError('该任务尚未分配实例，暂不能保留。'); return; }
    await retainInstanceById(instanceId, 'retain');
  }

  async function cancelRetainJob(job: GpuJob) {
    const instanceId = String(job.instance_id || '');
    if (!instanceId) { setJobError('该任务尚未分配实例，暂不能取消保留。'); return; }
    await retainInstanceById(instanceId, 'save');
  }

  async function retainInstance(instance: GpuInstance) {
    const id = instanceIdOf(instance);
    if (!id) return;
    await retainInstanceById(id, 'retain');
  }

  async function cancelRetainInstance(instance: GpuInstance) {
    const id = instanceIdOf(instance);
    if (!id) return;
    await retainInstanceById(id, 'save');
  }

  async function quickEnableAccount(account: GpuAccount) {
    if (isAccountBudgetMissing(account)) return openSettings('accounts');
    const patch = { allow_allocation: true };
    const key = quickEnableKeys.current[account.account_id] ||= `enable-${account.account_id}-${keyId()}`;
    await action('enable-account', async () => {
      const updated = await updateGoogleAccount(account.account_id, patch, key) as unknown as GpuAccount;
      delete quickEnableKeys.current[account.account_id];
      setAccounts((current) => current.map((item) => (
        item.account_id === account.account_id ? { ...item, ...updated } : item
      )));
      selectRuntime('colab');
    });
  }

  const retryWorkflow = retryTarget ? workflows.find(w => w.workflow_key === retryTarget.job.workflow_key
    && String(w.workflow_version) === String(retryTarget.job.workflow_version)) : undefined;
  const detailOutput = useMemo(() => detail ? indexOutputs(gallery, workflows)(detail) : undefined, [gallery, workflows, detail]);
  function repeatRandom(job: GpuJob) {
    if (retryPending.current || job.prep || job.workflow_smoke || !['completed', 'succeeded'].includes(job.state || '')) return;
    if (job.provider === 'colab') {
      setRetryError('');
      setRetryTarget({ job, randomSeed: true });
    } else if (job.provider === 'mock') {
      void confirmRetry(job, {
        provider: 'mock', max_runtime_minutes: Math.min(30, runtimeCap),
        account_id: null, instance_id: null, allocation: 'auto', gpu_selection: 'workflow',
      }, true);
    } else {
      setToast({ tone: 'error', message: '缺少原始任务的算力来源，请返回创作页重新生成。' });
    }
  }

  async function submitRandom(job: GpuJob, policy: GpuExecutionPolicyV020) {
    const { model_id, workflow_key, workflow_version, project_id } = job;
    if (!model_id || !workflow_key || workflow_version == null || !project_id || project_id !== projectId) {
      throw new Error('缺少原始任务信息，请返回原项目重新生成。');
    }
    const workflow = workflows.find(w => w.workflow_key === workflow_key && String(w.workflow_version) === String(workflow_version));
    const raw = { ...job.params, ...job.resolved_params, seed: -1 };
    const music = workflow ? isMusicWorkflow(workflow) : workflow_key === 'ace-music-v1-flash';
    const params = music ? sanitizeMusicReuseParams(raw, workflow?.manifest) : raw;
    if (music && musicBudget(params).exceeded) throw new Error('请先精简描述或歌词。');
    const ids = new Set(projectReferenceAssets.filter(a => a.project_id === project_id).map(a => a.id));
    const picks = jobLoras(userId, job);
    const slot = `random:${job.id}`;
    const key = retryKeys.current[slot] ||= `${slot}:${keyId()}`;
    try {
      const created = await createGpuJob({
        project_id, model_id, workflow_key, workflow_version, params,
        ...loraPayload(workflow_key, picks),
        asset_ids: job.asset_ids ?? assetIdsFromParams(params, ids),
        execution_policy: policy,
      }, key);
      rememberLoras(userId, project_id, [created.id], picks);
      delete retryKeys.current[slot];
      trackedJobs.current.add(created.id);
      setLastSubmittedJobId(created.id);
      setToast({ tone: 'success', message: policy.provider === 'colab'
        ? '已使用新随机种子提交 Colab 任务，运行会消耗真实 CU。' : '已使用新随机种子提交模拟任务。' });
      await refreshJobs();
      resourceRefresh.current?.();
    } catch (cause) {
      if (!(cause instanceof ApiError && cause.code === 'NETWORK_TIMEOUT')) delete retryKeys.current[slot];
      throw cause;
    }
  }

  async function executeRetry(job: GpuJob, executionPolicy?: Record<string, unknown>) {
    const id = job.id;
    const key = retryKeys.current[id] || `attempt:${id}:${keyId()}`;
    retryKeys.current[id] = key;
    try {
      if (job.state === 'completed') {
        const created = await retryGpuJob(id, key, executionPolicy);
        if (created?.id) rememberLoras(userId, job.project_id, [created.id], jobLoras(userId, job));
        if (created?.id) {
          trackedJobs.current.add(created.id);
          setLastSubmittedJobId(created.id);
        }
        setToast({ tone: 'success', message: '已沿用原参数提交任务。' });
      } else {
        const retried = await retryGpuAttempt(id, key, executionPolicy);
        if (retried?.id) {
          setJobs((current) => current.map((item) => (item.id === retried.id ? { ...item, ...retried } : item)));
          setDetail((current) => (current?.id === retried.id ? { ...current, ...retried } : current));
          if (detail?.id === retried.id) {
            void getGpuJob(retried.id).then((fresh) => {
              setDetail((current) => (current?.id === fresh.id ? fresh : current));
            }).catch(() => undefined);
          }
        }
      }
      delete retryKeys.current[id];
      await refreshJobs();
      resourceRefresh.current?.();
    } catch (cause) {
      const code = cause instanceof ApiError ? cause.code : '';
      if (code !== 'NETWORK_TIMEOUT') delete retryKeys.current[id];
      throw cause;
    }
  }

  function retryJobById(id: string, fromDetail?: GpuJob) {
    const job = fromDetail || jobs.find((item) => item.id === id);
    if (job?.prep) {
      const workflow = workflows.find((item) => item.workflow_key === job.workflow_key
        && String(item.workflow_version) === String(job.workflow_version))
        || workflows.find((item) => item.workflow_key === job.workflow_key && item.active)
        || workflows.find((item) => item.workflow_key === job.workflow_key);
      const targetProjectId = String(job.project_id || projectId || '');
      if (!workflow || !targetProjectId) {
        setJobError('找不到该预热任务对应的工作流或项目，请到「设置 › 工作流 + 模型设置 › Drive 缓存」重新触发。');
        return;
      }
      const targetAccountId = String(job.account_id || job.requested_account_id || runtimeChoice.accountId || '').trim() || null;
      void action('retry', async () => {
        const key = retryKeys.current[id] || `prep-retry:${id}:${keyId()}`;
        retryKeys.current[id] = key;
        await prepareWorkflowCache(
          workflow.id,
          { project_id: targetProjectId, confirmed: true, ...(targetAccountId ? { account_id: targetAccountId } : {}) },
          key,
        );
        delete retryKeys.current[id];
        await refreshJobs();
      });
      return;
    }
    if (!job) return;
    if (job.workflow_smoke) {
      setJobError('工作流首次试跑验证任务请到「设置 › 工作流 + 模型设置 › 一键启用」重新触发。');
      return;
    }
    if (!fromDetail && job.provider === 'colab' && job.error_code === 'gpu_timeout' && !job.prep && (job.resolved_params || job.params)) {
      const workflow = workflows.find((item) => item.workflow_key === job.workflow_key
        && String(item.workflow_version) === String(job.workflow_version));
      if (!workflow) {
        setJobError('这次任务的工作流版本已不可用。请在创作页选择当前版本。');
        return;
      }
      selectRuntime('colab');
      setMaxRuntime(Math.min(job.max_runtime_minutes ?? maxRuntime, runtimeCap));
      setRuntimeChoice((current) => current.instanceId === job.instance_id
        ? { ...current, instanceId: null } : current);
      setToast({ tone: 'info', message: '上次运行超时。已带回生成参数，请调整时限或生成参数后再提交。' });
      setAgainJob(job);
      return;
    }
    if (job.provider === 'colab') {
      setRetryError('');
      setRetryTarget({ job, randomSeed: false });
      return;
    }
    void action('retry', async () => {
      await executeRetry(job);
    });
  }

  async function confirmRetry(job: GpuJob, policy: GpuExecutionPolicyV020 & Record<string, unknown>, randomSeed: boolean) {
    if (retryPending.current) return;
    retryPending.current = true;
    setRetryBusy(true);
    setRetryError('');
    setJobError('');
    try {
      if (randomSeed) await submitRandom(job, policy);
      else await executeRetry(job, policy);
      setRetryTarget(null);
    } catch (cause) {
      const message = apiMessage(cause);
      setRetryError(message);
      if (randomSeed) setToast({ tone: 'error', message });
    } finally {
      retryPending.current = false;
      setRetryBusy(false);
    }
  }

  async function archiveJob(job: GpuJob, archived: boolean) {
    const updated = await setGpuJobArchived(job.id, archived);
    setJobs((current) => current.map((item) => item.id === job.id ? { ...item, ...updated, archived_at: updated.archived_at || null } : item));
  }

  async function confirmJobDeletion(deleteOutputs: boolean) {
    if (!deleteTarget) return;
    const { ids, archivedCount, projectId: targetProjectId } = deleteTarget;
    const result = archivedCount !== undefined
      ? await batchDeleteGpuJobs(ids, deleteOutputs)
      : await deleteGpuJob(ids[0], deleteOutputs);
    const deleted = new Set('deleted_ids' in result ? result.deleted_ids : [result.job_id]);
    // Invalidate reads that started before this transaction committed.
    if (currentProjectId.current === targetProjectId) {
      ++jobSequence.current;
      setRefreshingJobs(false);
    }
    setJobs(current => current.filter(job => !deleted.has(job.id)));
    setDetail(current => current && deleted.has(current.id) ? null : current);
    setCompletedIds(current => new Set([...current].filter(id => !deleted.has(id))));
    setLastSubmittedJobId(current => current && deleted.has(current) ? null : current);
    for (const id of deleted) {
      trackedJobs.current.delete(id);
      delete retryKeys.current[id];
      delete retryKeys.current[`random:${id}`];
    }
    forgetJobLoras(userId, targetProjectId, deleted);
    cleanupDeletedAssetIds(new Set(result.deleted_output_ids), targetProjectId);
    setDeleteTarget(current => current === deleteTarget ? null : current);
    const message = archivedCount !== undefined ? `已删除 ${deleted.size} 条已归档任务` : '已删除任务';
    setToast({ tone: 'success', message: result.deleted_output_count
      ? `${message}及 ${result.deleted_output_count} 件关联作品` : message });
  }

  async function releaseJobInstance(job: GpuJob) {
    const instanceId = String(job.instance_id || '');
    const instance = await getGpuInstance(instanceId);
    if (instance.state !== 'deleted') {
      const operation = `stop:${instanceId}`;
      const key = instanceRetentionKeys.current[operation] ||= `stop:${instanceId}:${keyId()}`;
      await stopInstance(instanceId, key);
      delete instanceRetentionKeys.current[operation];
    }
    const nextInstances = await listGpuInstances() as unknown as GpuInstance[];
    setInstances(uniqueBy(nextInstances, instanceIdOf));
    await refreshJobs();
  }

  async function confirmStopInstance() {
    const target = stopTarget;
    const id = target ? instanceIdOf(target) : '';
    if (!id) return;
    await runStop('stop-instance', async () => {
      const operation = `stop:${id}`;
      const key = instanceRetentionKeys.current[operation] ||= `stop:${id}:${keyId()}`;
      await stopInstance(id, key);
      delete instanceRetentionKeys.current[operation];
      setStopTarget(null);
      const nextInstances = await listGpuInstances() as unknown as GpuInstance[];
      setInstances(uniqueBy(nextInstances, instanceIdOf));
      await refreshJobs();
    });
  }

  function dismissStop() {
    if (stopPending.current) return;
    setStopTarget(null);
    setConfirm(null);
  }

  async function closeViewer() {
    setSoloMedia(false);
    if (typeof document !== 'undefined' && document.fullscreenElement) {
      await document.exitFullscreen().catch(() => {});
    }
    setViewer(null);
  }

  async function toggleViewerFullscreen(trigger?: HTMLElement | null) {
    const panel = viewerDialogRef.current ?? trigger?.closest?.('[role="dialog"]') ?? trigger?.closest?.('section');
    try {
      if (typeof document !== 'undefined' && document.fullscreenElement) await document.exitFullscreen();
      else if (panel?.requestFullscreen) await panel.requestFullscreen();
      else throw new Error('当前浏览器不支持全屏');
    } catch (error) { setToast({ tone: 'error', message: apiMessage(error) }); }
  }

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (deleteTarget || sharing) return;
      if (viewer && !e.altKey && !e.ctrlKey && !e.metaKey && ['ArrowLeft', 'ArrowRight'].includes(e.key)
        && !(e.target instanceof HTMLElement && e.target.closest('input, textarea, select, [contenteditable], video, audio'))) {
        e.preventDefault();
        pageViewer(e.key === 'ArrowLeft' ? -1 : 1);
      }
      if (e.key === 'Escape') {
        if (viewer && viewerRenaming) setViewerRenaming(false);
        else if (viewer && soloMedia) setSoloMedia(false);
        else if (viewer) void closeViewer();
        else if (detail) setDetail(null);
        else if (stopTarget || confirm) dismissStop();
        else if (showNewProject) setShowNewProject(false);
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [viewer, viewerList, viewerRenaming, soloMedia, detail, sharing, deleteTarget, stopTarget, confirm, showNewProject]);

  function handleLogout() {
    player.current?.stop();
    clearMemoryDrafts();
    void action('logout', logoutSession);
  }

  if (!loggedIn) {
    return (
      <main className="login">
        <section className="loginCard">
          <h1>Colab GPU Studio</h1>
          {profileError ? (
            <>
              <p className="status error" role="alert">{profileError}</p>
              <button className="button" type="button" onClick={() => {
                setProfileError('');
                setLoginRefresh((count) => count + 1);
              }}>重新连接</button>
              <button className="button secondary" type="button" onClick={handleLogout}>退出并重新登录</button>
            </>
          ) : (
            <p className="actions muted" role="status"><LoaderCircle className="runtimeSpin" size={18} aria-hidden />正在读取账号信息…</p>
          )}
        </section>
      </main>
    );
  }

  const notification = toast && <Toast notice={toast} dismiss={setToast} />;
  return (
    <AudioPlayerProvider projectId={projectId} ref={player}>
    <div className="app" data-creating={tab === '创作' || undefined}>
      {!viewer && notification}
      <header className="topbar" inert={Boolean(deleteTarget)}>
        <div className="brand">
          <span className="brandMark"><Triangle size={16} strokeWidth={1.6} aria-hidden /></span>
          <span className="brandText">
            <strong>Colab GPU Studio</strong>
            <small>{identityLabel(currentUser)}</small>
          </span>
        </div>
        <div className="topbarActions">
          <ColabRuntimeBar
            runtime={runtime}
            onRuntimeChange={selectRuntime}
            settings={settings}
            usage={usage}
            accounts={accounts}
            onAccountsChange={setAccounts}
            instances={instances}
            runtimeChoice={runtimeChoice}
            onRuntimeChoiceChange={changeRuntimeChoice}
            maxRuntime={maxRuntime}
            onMaxRuntimeChange={setMaxRuntime}
            runtimeCap={runtimeCap}
            runtimeError={runtimeError}
            activeJobsCount={activeJobsCount}
            specs={specs}
            specsNote={specsNote}
            loadingCheck={loading === 'check'}
            isAdmin={isAdmin}
            onCheckGpu={() => void checkGpu()}
            onRetainInstance={(instance) => void retainInstance(instance)}
            onCancelRetainInstance={(instance) => void cancelRetainInstance(instance)}
            onContinueInstance={continueInstance}
            onStopInstance={(instance) => setStopTarget(instance)}
            onEmergencyStop={() => setConfirm('stop')}
            onOpenCompute={() => openSettings('usage')}
            onOpenSettings={() => openSettings(isAdmin ? 'accounts' : 'resources')}
            onManageShared={() => openSettings('resources')}
          />
          <button className="projectChip" type="button" aria-label="切换项目" onClick={() => setShowProjectSheet(true)}>
            <Folder size={15} strokeWidth={1.6} aria-hidden />
            <span>{activeProject ? projectOptionLabel(activeProject, projects) : '选择项目'}</span>
            <ChevronDown size={14} strokeWidth={1.6} aria-hidden />
          </button>
          <button className="iconButton" type="button" aria-label="新建项目" title="新建项目" onClick={() => setShowNewProject(true)}>
            <Plus size={18} strokeWidth={1.6} aria-hidden />
          </button>
        </div>
      </header>

      <nav className="workspaceNav" aria-label="工作区导航" inert={Boolean(deleteTarget)}>
        <button
          type="button"
          className="navMobileCreate"
          aria-current={tab === '创作' ? 'page' : undefined}
          onClick={() => setTab('创作')}
        >
          <Sparkles size={21} strokeWidth={1.5} aria-hidden />
          <span>创作</span>
        </button>

        <div className="navGroupLabel">创作</div>
        {createNavItems.map(({ key, label, Icon }) => {
          const disabled = key !== 'audio' && workflows.length > 0 && modeCount[key] === 0;
          return (
            <button
              key={key}
              type="button"
              className="navModalityItem"
              data-modality={key}
              disabled={disabled}
              aria-current={tab === '创作' && createCategory === key ? 'page' : undefined}
              onClick={() => selectCreateCategory(key)}
            >
              <Icon size={18} strokeWidth={1.6} aria-hidden />
              <span>{label}</span>
            </button>
          );
        })}

        <hr className="navGroupDivider" aria-hidden="true" />
        <div className="navGroupLabel">管理</div>
        {manageTabs.map((item) => {
          const Icon = tabIcons[item];
          return (
            <button key={item} type="button" className={item === '设置' ? 'navSettingsItem' : undefined}
              aria-label={item === '设置' ? '打开设置' : undefined}
              aria-current={tab === item ? 'page' : undefined}
              onClick={() => setTab(item)}>
              <Icon size={21} strokeWidth={1.5} aria-hidden />
              <span>{item}</span>
              {item === '任务' && activeJobsCount > 0 && <span className="tabBadge">{activeJobsCount}</span>}
            </button>
          );
        })}
        <div className="navLogoutWrap">
          <button type="button" className="navLogoutBtn" onClick={handleLogout}>
            <LogOut size={18} strokeWidth={1.6} aria-hidden />
            <span>退出登录</span>
          </button>
        </div>
      </nav>

      {/* 项目切换弹层 */}
      <ProjectSheet
        open={showProjectSheet}
        projects={projects}
        projectId={projectId}
        onClose={() => setShowProjectSheet(false)}
        onSelect={chooseProject}
        onNew={() => { setShowProjectSheet(false); setShowNewProject(true); }}
        onRename={updated => {
          setProjects(rows => rows.map(p => p.id === updated.id ? updated : p));
          setToast({ tone: 'success', message: `项目已重命名为「${updated.title}」` });
        }}
      />
      <NewProjectDialog open={showNewProject} onClose={() => setShowNewProject(false)} onCreate={createLocalProject} />

      {/* 主工作区 */}
      <main className={styles.page} inert={Boolean(deleteTarget)}>
        {tab === '创作' && (
          <CreatePanel
            projectId={projectId}
            category={createCategory}
            onCategoryChange={(next) => selectCreateCategory(next, { openCreate: false })}
            musicDrafts={musicDrafts.current}
            models={models}
            workflows={workflows}
            presets={presets}
            settings={settings}
            manifest={manifest}
            loras={loras}
            setLoras={setLoras}
            params={params}
            setParams={setParams}
            gallery={projectReferenceAssets}
            outputs={gallery}
            completedIds={completedIds}
            onInfo={message => setToast({ tone: 'info', message })}
            jobs={enrichedJobs}
            highlightedJobId={lastSubmittedJobId}
            selectedAssets={selectedAssets}
            setSelectedAssets={setSelectedAssets}
            uploadProgress={uploadProgress}
            onUpload={handleUpload}
            modelId={modelId}
            setModelId={setModelId}
            workflowId={workflowId}
            setWorkflowId={setWorkflowId}
            runtime={runtime}
            setRuntime={selectRuntime}
            maxRuntime={maxRuntime}
            setMaxRuntime={setMaxRuntime}
            runtimeCap={runtimeCap}
            runtimeError={runtimeError}
            timeoutRisk={timeoutRisk}
            batchCount={batchCount}
            setBatchCount={setBatchCount}
            batchMode={batchMode}
            setBatchMode={setBatchMode}
            runtimeChoice={runtimeChoice}
            accounts={accounts}
            instances={instances}
            specs={specs}
            loadingCheck={loading === 'check'}
            onCheckGpu={() => void checkGpu()}
            onRuntimeChoiceChange={changeRuntimeChoice}
            loading={loading}
            error={error}
            onSubmit={() => void submitJob()}
            onApplyPreset={applyPreset}
            onSavePreset={(name) => void savePreset(name)}
            onOpenAsset={openViewer}
            onFavoriteAsset={(asset) => void favorite(asset)}
            onOpenJobDetail={job => inspectJob(job.id)}
            onCancelJob={(id) => void action('cancel', async () => { await cancelGpuJob(id); await refreshJobs(); })}
            onRetryJob={retryJobById}
            onOpenGallery={() => openGallery('generated')}
            onOpenAssets={() => openGallery('uploaded')}
            onOpenJobs={() => setTab('任务')}
            onOpenSettings={() => openSettings(isAdmin ? 'accounts' : 'resources')}
            onOpenWorkflows={() => openSettings('workflows')}
            onQuickEnableAccount={isAdmin ? (account) => void quickEnableAccount(account) : undefined}
            isAdmin={isAdmin}
          />
        )}

        {tab === '任务' && (
          <TasksPanel isAdmin={isAdmin}
            gallery={gallery}
            galleryProjectId={galleryProjectId}
            workflows={workflows}
            submitting={retryBusy || loading === 'retry'}
            onOpen={asset => openViewer(asset, [asset])}
            onRandom={repeatRandom}
            jobs={enrichedJobs}
            error={jobError}
            refreshing={refreshingJobs}
            onRefresh={() => void refreshJobs()}
            onCancel={(id) => void action('cancel', async () => { await cancelGpuJob(id); await refreshJobs(); })}
            onRetry={retryJobById}
            onDetail={job => inspectJob(job.id)}
            onRetain={(job) => void retainJob(job)}
            onCancelRetain={(job) => void cancelRetainJob(job)}
            onArchive={archiveJob}
            onDelete={setDeleteTarget}
            onRelease={releaseJobInstance}
            onInstance={(job) => { const instance = instances.find((item) => instanceIdOf(item) === String(job.instance_id || '')); if (instance) { const id = instanceIdOf(instance); setRuntimeChoice((curr) => ({ ...curr, accountId: instance.account_id || null, instanceId: id, lifecycle: curr.lifecycle, retainIdleMinutes: curr.retainIdleMinutes })); openSettings('resources'); } }}
          />
        )}

        {tab === '作品' && (
          <GalleryPanel
            key={projectId}
            jobs={jobs}
            workflows={workflows}
            sort={gallerySort}
            onSortChange={setGallerySort}
            onVideo={sendToVideo}
            onBatchFavorite={favoriteBatch}
            gallery={gallery}
            uploadedAssets={uploadedAssets}
            source={gallerySource}
            onSourceChange={setGallerySource}
            error={error}
            uploadProgress={uploadProgress}
            onUpload={(file) => handleUpload(file, { autoSelect: false })}
            onFavorite={(asset) => void favorite(asset)}
            onRename={rename}
            onShare={setSharing}
            sharedIds={sharedIds}
            onDelete={remove}
            onBatchDelete={removeBatch}
            onOpen={openViewer}
            onReuse={(asset) => void reuseAsset(asset)}
            onGoCreate={() => setTab('创作')}
          />
        )}

        {tab === '设置' && (
          <SettingsPanel users={isAdmin ? sharedUsers : []} models={models}
            onManageFiles={() => openGallery('all', 'largest')}
            onReload={async () => setUsage(await getGpuUsage())}
            onSaved={message => setToast({ tone: 'success', message })}
            accounts={accounts}
            onAccountsChange={setAccounts}
            currentUser={currentUser}
            onUserUpdated={setCurrentUser}
            settings={settings}
            usage={usage}
            instances={instances}
            specs={specs}
            specsNote={specsNote}
            loadingStop={loading === 'stop'}
            loadingCheck={loading === 'check'}
            resourceError={resourceError}
            workflows={workflows}
            error={error}
            initialSection={settingsSection}
            onSectionChange={setSettingsSection}
            oauthJustConnected={oauthJustConnected}
            hasUsableColab={hasUsableColab}
            onCreateWorkflow={(workflow) => {
              userSelectedCategory.current = true;
              const nextCategory = workflowCategory(workflow);
              createCategoryRef.current = nextCategory;
              setModelId(workflow.model_id);
              setWorkflowId(workflow.id);
              setCreateCategory(nextCategory);
              setTab('创作');
            }}
            onGoCreate={() => { setOauthJustConnected(false); setTab('创作'); }}
            onCheckGpu={() => void checkGpu()}
            onStopCompute={() => setConfirm('stop')}
            onContinueInstance={continueInstance}
            onOpenWorkbench={openInstanceWorkbench}
            onRefreshInstances={() => resourceRefresh.current?.()}
            onImport={(bundle) => void importWorkflow(bundle)}
            onValidate={(wf) => void action('validate', async () => {
              await validateGpuWorkflow(wf.id);
              setWorkflows(await getGpuWorkflows());
            })}
            onPublish={(wf) => void action('publish', async () => {
              await publishGpuWorkflow(wf.id);
              setWorkflows(await getGpuWorkflows());
            })}
            onRollback={(wf) => void action('rollback', async () => {
              await rollbackGpuWorkflow(wf.workflow_key, wf.workflow_version);
              setWorkflows(await getGpuWorkflows());
            })}
            onDeactivate={(wf) => void action('deactivate', async () => {
              await deactivateGpuWorkflow(wf.id);
              setWorkflows(await getGpuWorkflows());
            })}
            projectId={projectId}
            projectTitle={activeProject ? projectOptionLabel(activeProject, projects) : ''}
            onOpenJob={(jobId, jobProjectId) => {
              if (jobProjectId) chooseProject(jobProjectId);
              setTab('任务');
              inspectJob(jobId);
            }}
            onUseProject={(id) => { chooseProject(id); setTab('任务'); }}
            onActivated={() => { void getGpuWorkflows().then(setWorkflows); void getGpuModels().then(setModels).catch(() => undefined); }}
            onLogout={handleLogout}
          />
        )}
      </main>

      {/* 确认释放单台实例 */}
      {stopTarget && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={dismissStop}>
          <section
            className={styles.dialog}
            role="dialog"
            aria-modal="true"
            aria-label="确认释放实例"
            onClick={(e) => e.stopPropagation()}
          >
            <h2>释放这台 Colab 机器？</h2>
            <p className="muted">
              将向 Google Colab 请求释放实例「{stopTarget.instance_label || stopTarget.label || instanceIdOf(stopTarget).slice(0, 8)}」，该机器上未完成的任务会被终止，后续生成需要重新开机恢复模型。
            </p>
            <div className="actions">
              <button className="button secondary" type="button" disabled={loading === 'stop-instance'} onClick={dismissStop}>取消</button>
              <button className="button danger" type="button" disabled={loading === 'stop-instance'} onClick={() => void confirmStopInstance()}>
                {loading === 'stop-instance' ? '释放中…' : '确认释放'}
              </button>
            </div>
          </section>
        </div>
      )}

      {/* 修改重试云参数 */}
      {retryTarget && (
        <RetryCloudDialog
          key={retryTarget.job.id}
          job={retryTarget.job}
          workflow={retryWorkflow && sharedWorkflow(retryWorkflow, models)}
          randomSeed={retryTarget.randomSeed}
          fallbackChoice={runtimeChoice}
          accounts={accounts}
          instances={instances}
          specs={specs}
          loadingCheck={loading === 'check'}
          onCheckGpu={() => void checkGpu()}
          runtimeCap={runtimeCap}
          busy={retryBusy}
          error={retryError}
          onClose={() => {
            if (!retryPending.current) {
              setRetryTarget(null);
              setRetryError('');
            }
          }}
          onEditInCreate={(target) => {
            setRetryTarget(null);
            setRetryError('');
            selectRuntime('colab');
            setMaxRuntime(Math.min(target.max_runtime_minutes ?? maxRuntime, runtimeCap));
            setAgainJob(target);
          }}
          onConfirm={(policy) => void confirmRetry(retryTarget.job, policy, retryTarget.randomSeed)}
        />
      )}

      {/* 确认急停弹窗 */}
      {confirm === 'stop' && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={dismissStop}>
          <section
            className={styles.dialog}
            role="dialog"
            aria-modal="true"
            aria-label="确认停止"
            onClick={(e) => e.stopPropagation()}
          >
            <h2>停止全部任务？</h2>
            <p className="muted">将取消你的排队和运行中任务，并请求释放空闲实例（含保留实例）。已经花掉的 CU 不会退回。</p>
            <div className="actions">
              <button className="button secondary" type="button" disabled={loading === 'stop'} onClick={dismissStop}>取消</button>
              <button className="button danger" type="button" disabled={loading === 'stop'} onClick={() => void stopCompute()}>
                {loading === 'stop' ? '停止中…' : '确认停止'}
              </button>
            </div>
          </section>
        </div>
      )}

      {/* 任务详情 */}
      {detail && !deleteTarget && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setDetail(null)}>
          <section className={`${styles.dialog} ${styles.detailDialog}`} role="dialog" aria-modal="true" aria-label="任务详情" onClick={(e) => e.stopPropagation()}>
            <div className={styles.cardHead}>
              <small className="muted">任务详情 · {detail.id.slice(0, 8)}</small>
              <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={() => setDetail(null)}><X size={18} strokeWidth={1.6} aria-hidden /></button>
            </div>
            <JobSummary key={`summary-${detail.id}`} job={detail} asset={detailOutput} workflows={workflows} notify={setToast}
              submitting={retryBusy || loading === 'retry'} onOpen={asset => { setDetail(null); openViewer(asset, [asset]); }}
              onRetry={() => { setDetail(null); retryJobById(detail.id, detail); }}
              onRandom={() => { setDetail(null); repeatRandom(detail); }} />
            {Array.isArray(detail.attempts) && <details className="foldable">
              <summary>执行记录</summary>
              <div className="foldContent">
                {detail.attempts.length ? detail.attempts.map((attempt: Record<string, unknown>) => <p key={String(attempt.id)}>
                  第 {String(attempt.attempt)} 次 · {jobStateLabel(String(attempt.state))}
                  {attempt.error_code ? ` · ${String(attempt.error_code)}` : ''}
                </p>) : <p className="muted">还没有开始执行</p>}
              </div>
            </details>}
            {detailError && <p className="status error" role="status">日志刷新失败 · {detailError}</p>}
            <JobHistoryDetails key={`history-${detail.id}`} job={detail} live={!terminalStates.has(String(detail.state || '').toLowerCase())} onOpenJob={inspectJob} />
            {canDeleteJob(detail) && <button className={`button danger small ${styles.deleteDetail}`} type="button"
              onClick={() => setDeleteTarget(jobDeletion([detail], gallery, galleryProjectId))}>删除任务</button>}
          </section>
        </div>
      )}

      {deleteTarget && <DeleteJobsDialog
        key={JSON.stringify([deleteTarget.projectId, deleteTarget.archivedCount !== undefined, deleteTarget.ids])}
        target={deleteTarget} gallery={gallery} galleryProjectId={galleryProjectId}
        onClose={() => setDeleteTarget(null)} onConfirm={confirmJobDeletion} />}

      {/* 作品 / 素材查看 */}
      {viewer && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={closeViewer}>
          <section ref={viewerDialogRef} className={`${styles.dialog} ${styles.viewerDialog}`} data-solo={soloMedia ? 'true' : undefined} role="dialog" aria-modal="true" aria-label="查看作品" onClick={(e) => e.stopPropagation()}>
            {/* Fullscreen only displays descendants of this section. */}
            {notification}
            <div className={`${styles.cardHead} ${styles.viewerHead}`}>
              <h2>{viewer.filename || viewer.id}</h2>
              <div className={styles.viewerHeadActions}>
                {viewerIndex >= 0 && <span aria-live="polite">{viewerIndex + 1} / {viewerList.length}</span>}
                <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={closeViewer}><X size={18} /></button>
              </div>
            </div>
            <div className={styles.viewerMeta}>
              <span className="pill">{viewer.source_job_id || viewer.gpu_job_id ? '生成作品' : '上传素材'}</span>
              {viewer.storage_location === 'drive_only' && <span className="pill">云盘按需回源</span>}
              {viewer.storage_location === 'drive_cached' && <span className="pill">本地热缓存 · 已备云盘</span>}
              {Number((viewer.metadata as Record<string, unknown> | undefined)?.width ?? viewer.width) > 0
                && Number((viewer.metadata as Record<string, unknown> | undefined)?.height ?? viewer.height) > 0 && (
                <span>
                  {Number((viewer.metadata as Record<string, unknown> | undefined)?.width ?? viewer.width)} × {Number((viewer.metadata as Record<string, unknown> | undefined)?.height ?? viewer.height)}
                </span>
              )}
              {formatBytes(viewer.size) && <span>{formatBytes(viewer.size)}</span>}
              {viewer.created_at && <span>{formatInstanceTime(viewer.created_at)}</span>}
            </div>
            {viewerRenaming && (
              <form
                className={styles.viewerRenameForm}
                onSubmit={async (event) => {
                  event.preventDefault();
                  const trimmed = viewerRenameDraft.trim();
                  if (!trimmed) return;
                  if (await rename(viewer, trimmed)) setViewerRenaming(false);
                }}
              >
                <input
                  autoFocus
                  maxLength={140}
                  aria-label="新文件名"
                  value={viewerRenameDraft}
                  onChange={(event) => setViewerRenameDraft(event.target.value)}
                  placeholder="输入新的文件名"
                />
                <button className="button small" type="submit" disabled={!viewerRenameDraft.trim()}>保存名称</button>
                <button className="button secondary small" type="button" onClick={() => setViewerRenaming(false)}>取消</button>
              </form>
            )}
            <div className={styles.viewerBody}>
              <div className={styles.viewerStage}>
                <ViewerMedia key={viewer.id} viewer={viewer} isAdmin={isAdmin} onSettings={() => {
                  setViewer(null);
                  openSettings('accounts');
                }} onVideoPlay={element => player.current?.viewerPlaying(element)} soloMedia={soloMedia} onToggleSolo={() => setSoloMedia(curr => !curr)} />
                {viewerIsVisual && (
                  <div className={styles.viewerStageTools}>
                    <button
                      type="button"
                      className={styles.viewerStageBtn}
                      aria-pressed={soloMedia}
                      onClick={() => setSoloMedia(curr => !curr)}
                    >
                      {soloMedia
                        ? <Shrink size={14} strokeWidth={1.7} aria-hidden />
                        : <Expand size={14} strokeWidth={1.7} aria-hidden />}
                      <span>{soloMedia ? '退出纯屏' : viewer.mime.startsWith('video/') ? '纯视频全屏' : '纯图全屏'}</span>
                    </button>
                    <button
                      type="button"
                      className={styles.viewerStageBtn}
                      aria-pressed={isFullscreen}
                      onClick={(event) => void toggleViewerFullscreen(event.currentTarget)}
                    >
                      {isFullscreen
                        ? <Minimize2 size={14} strokeWidth={1.7} aria-hidden />
                        : <Maximize2 size={14} strokeWidth={1.7} aria-hidden />}
                      <span>{isFullscreen ? '退出全屏' : '全屏'}</span>
                    </button>
                  </div>
                )}
                {viewerList.length > 1 && <>
                  <button type="button" className={`${styles.viewerArrow} ${styles.viewerArrowPrev}`} aria-label="上一件作品" disabled={viewerIndex <= 0}
                    onClick={() => pageViewer(-1)}><ChevronLeft /></button>
                  <button type="button" className={`${styles.viewerArrow} ${styles.viewerArrowNext}`} aria-label="下一件作品" disabled={viewerIndex >= viewerList.length - 1}
                    onClick={() => pageViewer(1)}><ChevronRight /></button>
                </>}
              </div>
              <ViewerInfo key={viewer.id} asset={viewer} jobs={jobs} workflows={workflows} notify={setToast}
                missing={viewerSourceMissing} onMissing={markMissingSource} />
            </div>
            <div className={styles.viewerActions}>
              {viewer.mime.startsWith('image/') && <>
                <button className="button small" type="button" onClick={() => sendToVideo([viewer], 'first_frame')}>
                  <Film size={15} />去生视频（设为首帧）
                </button>
                <button className="button secondary small" type="button" onClick={() => sendToVideo([viewer], 'ref_1')}>加入参考图生视频</button>
              </>}
              <button className="button secondary small" type="button" onClick={() => void favorite(viewer)}>
                <Star size={14} strokeWidth={1.6} aria-hidden />{viewer.favorite ? '取消收藏' : '收藏'}
              </button>
              <button
                className="button secondary small"
                type="button"
                onClick={() => {
                  setViewerRenameDraft(viewer.filename || '');
                  setViewerRenaming((v) => !v);
                }}
              >
                <Pencil size={14} strokeWidth={1.6} aria-hidden />重命名
              </button>
              {(viewer.source_job_id || viewer.gpu_job_id) && (
                <button className="button secondary small" type="button" disabled={viewerSourceMissing}
                  title={viewerSourceMissing ? sourceDeletedMessage : undefined} onClick={() => void reuseAsset(viewer)}>
                  <RotateCcw size={14} strokeWidth={1.6} aria-hidden />{viewer.mime.startsWith('audio/') ? '同风格再创作' : '用同样参数再来一次'}
                </button>
              )}
              {canShare(viewer) && <button className={sharedIds.has(viewer.id) ? 'button retained small' : 'button secondary small'}
                type="button" onClick={() => setSharing(viewer)}>
                <Share2 size={14} aria-hidden />{sharedIds.has(viewer.id) ? '已分享' : '分享'}
              </button>}
              <a className="button secondary small" href={assetUrl(viewer)} download={viewer.filename || viewer.id} target="_blank" rel="noreferrer">
                <Download size={14} strokeWidth={1.6} aria-hidden />下载
              </a>
              {confirmViewerDelete && <span role="alert">将永久删除本站记录与本地缓存</span>}
              <button
                className={`button danger small ${styles.viewerDelete}`}
                type="button"
                onClick={() => {
                  if (!confirmViewerDelete) {
                    setConfirmViewerDelete(true);
                    return;
                  }
                  void remove(viewer);
                }}
              >
                <Trash2 size={14} strokeWidth={1.6} aria-hidden />{confirmViewerDelete ? '再点确认删除' : '删除'}
              </button>
            </div>
          </section>
        </div>
      )}
      {sharing && <ShareAssetDialog key={sharing.id} asset={sharing} close={() => setSharing(null)}
        changed={next => setShares(rows => [
          ...rows.filter(row => row.asset_id !== sharing.id),
          ...(next ? [{ asset_id: sharing.id, expires_at: next.expires_at }] : []),
        ])} />}
      <MiniAudioPlayer />
    </div>
    </AudioPlayerProvider>
  );
}
