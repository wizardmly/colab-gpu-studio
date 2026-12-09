import { SettingsPanel, type SettingsSection } from './pages/SettingsPage';
import { formatBytes, GalleryPanel, type GallerySource } from './pages/GalleryPage';
import { TasksPanel } from './pages/JobsPage';
import { CreatePanel, type RuntimeChoice } from './pages/CreatePage';
import { Fragment, useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { Sparkles, Zap, Image as ImageIcon, Settings as SettingsIcon, Folder, ChevronDown, X, Plus, Check, Maximize2, Star, Download, Trash2, RotateCcw, Triangle, LogOut, Pencil } from 'lucide-react';
import {
  apiMessage, assetUrl, batchDeleteAssets, cancelGpuJob, createGpuJob, createGpuBatch, createProject, deleteAsset,
  apiFetch, getMe, logoutSession,
  getGpuComputeSpecs, getGpuGallery, getGpuInstance, getGpuJob, getGpuJobs, getGpuModels, listGpuInstances,
  getGpuPresets, getGpuSettings, getGpuUsage, getGpuWorkflowSchema, getGpuWorkflows, getProjects, getReferenceAssets, importGpuWorkflow,
  isLoggedIn, login, prepareWorkflowCache, publishGpuWorkflow, renameAsset, retryGpuJob, retryGpuAttempt, stopOwnGpuCompute, updateAsset, updateGoogleAccount, uploadAsset,
  validateGpuWorkflow, rollbackGpuWorkflow, deactivateGpuWorkflow, saveGpuPreset, setGpuJobArchived, stopInstance, ApiError, type ComputeSpec, type GalleryAsset, type GpuJob, type GpuPreset,
  type GpuManifest, type GpuModel, type GpuSettings, type GpuUsage, type GpuWorkflow, type Project, type Provider, type UserProfile,
} from './lib/gpu-api';
import type { GpuAccount, GpuInstance } from './components/AccountDirectory';
import { ColabRuntimeBar } from './components/ColabRuntimeBar';
import { splitParams } from './components/GpuParamForm';
import { referenceAssets, supportsReferences } from './components/ReferencePicker';
import { buildGpuSpecOptions, resolveGpuCheckRequest } from './lib/colab-check';
import {
  isAccountBudgetMissing,
  mergeProjectReferenceAssets,
  parseOAuthReturnLocation,
  resolveDefaultMaxRuntime,
  resolveDefaultProvider,
} from './lib/colab-studio';
import { jobStateLabel } from './lib/job-stage-rows';
import { friendlyLabel } from './lib/labels';
import { jobDetailTimings, paramRows, stageSecondsTotal, taskStatusNote } from './lib/job-detail-copy';
import { resolveInstanceSubmission } from './lib/instance-submission';
import { projectOptionLabel } from './lib/project-label';
import { carriedDraft, mergeWorkflowDraft, readWorkflowDraft, writeWorkflowDraft } from './lib/workflow-draft';
import { formatInstanceTime } from './lib/instance-time';
import { JobHistoryDetails } from './components/JobHistoryDetails';
import { RetryCloudDialog } from './components/RetryCloudDialog';
import styles from './gpu.module.css';

const tabs = ['创作', '作品', '任务', '设置'] as const;
type Tab = typeof tabs[number];
const tabIcons = { 创作: Sparkles, 作品: ImageIcon, 任务: Zap, 设置: SettingsIcon } as const;
const terminalStates = new Set(['completed', 'succeeded', 'failed', 'failed_final', 'cancelled', 'cancelled_local', 'blocked']);

function record(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value));
}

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

function keyId() {
  return typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `gpu-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function shown(value: unknown) {
  return value === null || value === undefined || value === '' ? '未知' : typeof value === 'object' ? JSON.stringify(value) : String(value);
}

function workflowState(value?: string, active?: boolean) {
  return active ? '已发布 · 当前版本' : ({ draft: '草稿', validated: '已校验', published: '已发布 · 历史版本' }[value || ''] || value || '未知');
}

function progressPercent(value?: number) {
  return typeof value === 'number' ? Math.round(Math.max(0, Math.min(1, value)) * 100) : null;
}

function assetIdsFromParams(params: Record<string, unknown>, validIds: Set<string>) {
  return Object.values(params).filter((value): value is string => typeof value === 'string' && validIds.has(value));
}

function Login({ onLoggedIn }: { onLoggedIn: (user?: UserProfile) => void }) {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const result = await login(password, username.trim());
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
            placeholder="请输入用户名（管理员默认 admin）"
            required
          />
        </label>
        <label>
          密码
          <input
            type="password"
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            autoComplete="current-password"
            placeholder="请输入密码"
            required
          />
        </label>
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
  onSelect,
}: {
  open: boolean;
  projects: Project[];
  projectId: string;
  onClose: () => void;
  onSelect: (id: string) => void;
}) {
  if (!open) return null;
  return (
    <div className={styles.dialogBackdrop} role="presentation" onClick={onClose}>
      <section className={styles.dialog} role="dialog" aria-modal="true" aria-label="切换项目" onClick={(e) => e.stopPropagation()}>
        <div className={styles.cardHead}>
          <h2>切换项目</h2>
          <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={onClose}><X size={18} strokeWidth={1.6} aria-hidden /></button>
        </div>
        {projects.length === 0 && <p className="muted">还没有项目，点右上角的 ＋ 新建一个。</p>}
        <ul className="projectList">
          {projects.map((p) => (
            <li key={p.id}>
              <button
                type="button"
                className="projectRow"
                aria-current={p.id === projectId ? 'true' : undefined}
                onClick={() => { onSelect(p.id); onClose(); }}
              >
                <span>{projectOptionLabel(p, projects)}</span>
                {p.id === projectId && <Check size={16} strokeWidth={1.8} aria-label="当前项目" />}
              </button>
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

function Studio({ initialUser }: { initialUser?: UserProfile }) {
  const oauthReturnRef = useRef(
    typeof window !== 'undefined'
      ? parseOAuthReturnLocation(window.location.search, window.location.pathname, window.location.hash)
      : { justConnected: false, cleanUrl: '/' },
  );
  const [currentUser, setCurrentUser] = useState<UserProfile | null>(initialUser ?? null);
  const [profileError, setProfileError] = useState('');
  const isAdmin = currentUser?.id === 'owner' && currentUser.role === 'admin';
  const [tab, setTab] = useState<Tab>(oauthReturnRef.current.justConnected ? '设置' : '创作');
  const [settingsSection, setSettingsSection] = useState<SettingsSection>(initialUser?.role === 'user' ? 'resources' : 'accounts');
  const [gallerySource, setGallerySource] = useState<GallerySource>('generated');
  function openSettings(section?: SettingsSection) {
    const target = section ?? (isAdmin ? 'accounts' : 'resources');
    setSettingsSection(!isAdmin && (target === 'accounts' || target === 'users') ? 'resources' : target);
    setTab('设置');
  }
  function openGallery(source: GallerySource = 'generated') {
    setGallerySource(source);
    setTab('作品');
  }
  const [oauthJustConnected, setOauthJustConnected] = useState(oauthReturnRef.current.justConnected);
  const [projects, setProjects] = useState<Project[]>([]);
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
  const [params, setParams] = useState<Record<string, unknown>>({});
  const [gallery, setGallery] = useState<GalleryAsset[]>([]);
  const [referenceImages, setReferenceImages] = useState<GalleryAsset[]>([]);
  const [jobs, setJobs] = useState<GpuJob[]>([]);
  const [selectedAssets, setSelectedAssets] = useState<string[]>([]);
  const [runtime, setRuntime] = useState<Provider>('mock');
  const userSelectedRuntime = useRef(false);
  const [requestedRuntime, setMaxRuntime] = useState<number | null>(null);
  const [batchCount,setBatchCount] = useState(1);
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
  const [resourceError, setResourceError] = useState('');
  const resourceRefresh = useRef<(() => void) | null>(null);
  const submitting = useRef(false);
  const [lastSubmittedJobId, setLastSubmittedJobId] = useState<string | null>(null);
  const [settings, setSettings] = useState<GpuSettings | null>(null);
  const [usage, setUsage] = useState<GpuUsage | null>(null);
  const [specs, setSpecs] = useState<ComputeSpec[]>([]);
  const [specsNote, setSpecsNote] = useState('');
  const [error, setError] = useState('');
  const [jobError, setJobError] = useState('');
  const [loading, setLoading] = useState('');
  const [uploadProgress, setUploadProgress] = useState<Record<string, number>>({});
  const [confirm, setConfirm] = useState<'stop' | null>(null);
  const [stopTarget, setStopTarget] = useState<GpuInstance | null>(null);
  const [retryTarget, setRetryTarget] = useState<GpuJob | null>(null);
  const [retryError, setRetryError] = useState('');
  const [detail, setDetail] = useState<GpuJob | null>(null);
  const [detailError, setDetailError] = useState('');
  const [viewer, setViewer] = useState<GalleryAsset | null>(null);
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
  const draftReady = useRef('');
  const paramsRef = useRef(params);
  paramsRef.current = params;
  const workflowIdRef = useRef(workflowId);
  workflowIdRef.current = workflowId;
  const incomingDraft = useRef<Record<string, unknown> | null>(null);
  const draftLocation = useRef({ projectId: '', workflowId: '' });

  function selectRuntime(next: Provider) {
    userSelectedRuntime.current = true;
    setRuntime(next);
  }

  const activeProject = projects.find((p) => p.id === projectId);
  const activeWorkflow = workflows.find((item) => item.id === workflowId);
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
      instance_state: instance.state,
      retention_mode: instance.retention_mode ?? job.retention_mode,
      idle_deadline_at: unretained ? null : (instance.idle_deadline_at ?? job.idle_deadline_at),
      retained_until: unretained ? null : (instance.retained_until ?? job.retained_until),
      runtime_deleted: instance.state === 'deleted',
    };
  }), [jobs, instances]);

  const completedOutputsSignature = useMemo(() => jobs
    .filter((job) => ['completed', 'succeeded'].includes(String(job.state || '').toLowerCase()))
    .map((job) => `${job.id}:${(job.output_asset_ids || []).join(',')}`)
    .join('|'), [jobs]);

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

  const hasUsableColab = useMemo(
    () => resolveDefaultProvider(settings, accounts, null) === 'colab',
    [settings, accounts],
  );

  useEffect(() => {
    if (!oauthReturnRef.current.justConnected || typeof window === 'undefined') return;
    window.history.replaceState(null, '', oauthReturnRef.current.cleanUrl);
  }, []);

  useEffect(() => {
    window.scrollTo(0, 0);
  }, [tab]);

  useEffect(() => {
    if (!settings) return;
    if (settings.offline_mode || settings.real_enabled === false) {
      setRuntime('mock');
      return;
    }
    if (!userSelectedRuntime.current && resolveDefaultProvider(settings, accounts, runtimeChoice.accountId) === 'colab') {
      setRuntime('colab');
    }
  }, [settings, accounts, runtimeChoice.accountId]);

  useEffect(() => {
    let alive = true;
    getMe().then(
      (profile) => { if (alive) setCurrentUser(profile); },
      (cause) => { if (alive) setProfileError(apiMessage(cause)); },
    );
    return () => { alive = false; };
  }, [loginRefresh]);

  const loggedIn = currentUser !== null;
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
        setWorkflowId((curr) => {
          if (curr && list.some((w) => w.id === curr)) return curr;
          const active = list.find((w) => w.active && w.state === 'published') || list.find((w) => w.state === 'published') || list[0];
          if (active) {
            setModelId(active.model_id);
            return active.id;
          }
          return '';
        });
      }
      if (preR.status === 'fulfilled') setPresets(preR.value);
      if (setR.status === 'fulfilled') setSettings(setR.value);
      if (useR.status === 'fulfilled') setUsage(useR.value);
    }).catch((cause) => alive && setError(apiMessage(cause)));
    return () => { alive = false; };
  }, [loggedIn, loginRefresh]);

  useEffect(() => {
    idempotencyKey.current = '';
  }, [projectId, workflowId, runtime, batchCount, params, runtimeChoice]);

  useEffect(() => {
    if (!loggedIn) return;
    let alive = true;
    let inFlight = false;
    const refreshResources = async () => {
      if (inFlight) return;
      inFlight = true;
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
      } finally {
        inFlight = false;
      }
    };
    resourceRefresh.current = () => void refreshResources();
    void refreshResources();
    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      void refreshResources();
    }, 5000);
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
  }, [loggedIn]);

  useEffect(() => {
    if (!modelId) return;
    const allowed = workflows.filter((w) => w.model_id === modelId);
    if (workflowId && !allowed.some((w) => w.id === workflowId)) {
      if (projectId && draftReady.current === `${projectId}:${workflowId}`) writeWorkflowDraft(projectId, workflowId, paramsRef.current);
      draftReady.current = '';
      setWorkflowId('');
      setManifest(null);
      setParams({});
    }
  }, [modelId, workflows, workflowId, projectId]);

  useEffect(() => {
    if (!workflowId || !projectId) return;
    const previous = draftLocation.current;
    const sameProject = previous.projectId === projectId;
    if (previous.workflowId && previous.projectId && draftReady.current === `${previous.projectId}:${previous.workflowId}`) {
      writeWorkflowDraft(previous.projectId, previous.workflowId, paramsRef.current);
    }
    const carried = sameProject && previous.workflowId && previous.workflowId !== workflowId ? carriedDraft(paramsRef.current) : null;
    if (previous.workflowId && previous.workflowId !== workflowId && !incomingDraft.current) {
      setMaxRuntime(null);
    }
    draftLocation.current = { projectId, workflowId };
    let alive = true;
    const requestWorkflow = workflowId;
    const requestProject = projectId;
    setLoading('schema');
    getGpuWorkflowSchema(workflowId).then((next) => {
      if (!alive) return;
      const forced = incomingDraft.current;
      incomingDraft.current = null;
      const saved = forced ?? readWorkflowDraft(requestProject, requestWorkflow);
      setManifest(next);
      draftReady.current = `${requestProject}:${requestWorkflow}`;
      setParams(mergeWorkflowDraft(next, saved, forced ? null : carried));
    }).catch((cause) => alive && setError(`参数 schema：${apiMessage(cause)}`)).finally(() => alive && setLoading(''));
    return () => { alive = false; };
  }, [workflowId, projectId]);

  useEffect(() => {
    if (draftReady.current !== `${projectId}:${workflowId}` || !workflowId || !projectId) return;
    writeWorkflowDraft(projectId, workflowId, params);
  }, [params, projectId, workflowId]);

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
    setReferenceImages([]);
    setSelectedAssets([]);
  }, [projectId, loggedIn]);

  useEffect(() => {
    if (!projectId || !loggedIn) return;
    let alive = true;
    getReferenceAssets(projectId).then((next) => {
      if (alive) setReferenceImages(referenceAssets(next));
    }).catch((cause) => {
      if (alive) setError(`素材：${apiMessage(cause)}`);
    });
    return () => { alive = false; };
  }, [projectId, loggedIn, tab, completedOutputsSignature]);

  useEffect(() => {
    setSelectedAssets([]);
  }, [workflowId,projectId]);



  useEffect(() => {
    if (!projectId || !loggedIn) return;
    let alive = true;
    getGpuGallery(projectId).then((next) => alive && setGallery(next)).catch((cause) => alive && setError(`作品：${apiMessage(cause)}`));
    return () => { alive = false; };
  }, [projectId, loggedIn, tab, completedOutputsSignature]);

  useEffect(() => {
    if (!loggedIn || (!completedOutputsSignature && tab !== '设置')) return;
    let alive = true;
    getGpuUsage().then((next) => alive && setUsage(next)).catch(() => undefined);
    return () => { alive = false; };
  }, [loggedIn, tab, completedOutputsSignature]);

  useEffect(() => {
    if (againJob && (againJob.resolved_params || againJob.params)) {
      const restored = { ...(againJob.resolved_params || againJob.params) };
      setModelId(String(againJob.model_id || ''));
      const workflow = workflows.find((item) => item.workflow_key === againJob.workflow_key && String(item.workflow_version) === String(againJob.workflow_version));
      if (workflow && workflow.id !== workflowIdRef.current) incomingDraft.current = restored;
      if (workflow) setWorkflowId(workflow.id);
      setParams(restored);
      setAgainJob(null);
      setTab('创作');
    }
  }, [againJob, workflows]);

  function chooseProject(id: string) {
    setProjectId(id);
    saveProjectId(id);
  }

  async function createLocalProject(title: string): Promise<boolean> {
    try {
      const created = await createProject(title);
      setProjects((curr) => [created, ...curr]);
      chooseProject(created.id);
      return true;
    } catch (cause) {
      setError(apiMessage(cause));
      return false;
    }
  }

  async function refreshJobs() {
    if (!projectId) return;
    setRefreshingJobs(true);
    try {
      setJobs((await getGpuJobs(projectId)).filter((j) => j.project_id === projectId));
      setJobError('');
    } catch (cause) {
      setJobError(apiMessage(cause));
    } finally {
      setRefreshingJobs(false);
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
    if (runtimeError) {
      setError(runtimeError);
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
        params,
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
            const rawMax = runtimeChoice.failureRetryMax === undefined ? 5 : Number(runtimeChoice.failureRetryMax);
            const normalizedMax = mode === 'none'
              ? 0
              : rawMax < 0
                ? -1
                : Number.isFinite(rawMax)
                  ? Math.max(0, Math.min(1000, Math.floor(rawMax)))
                  : 5;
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
        await createGpuBatch(Array.from({length:batchCount},(_,index)=>({...body,
          params:{...body.params,...(typeof body.params.seed === 'number' && body.params.seed >= 0 ? {seed:body.params.seed+index} : {})}})),
          runtimeChoice.lifecycle, runtimeChoice.retainIdleMinutes * 60, idempotencyKey.current);
      } else {
        const created = await createGpuJob(body, idempotencyKey.current);
        if (created?.id) setLastSubmittedJobId(created.id);
      }
      setConfirm(null);
      idempotencyKey.current = '';
      await refreshJobs();
      resourceRefresh.current?.();
    } catch (cause) {
      const code = cause instanceof ApiError ? cause.code : '';
      if (code !== 'NETWORK_TIMEOUT') idempotencyKey.current = '';
      if (code === 'INSTANCE_UNAVAILABLE' || code === 'INSTANCE_NOT_FOUND') {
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
        setError('工作流已作为草稿导入；请校验后发布。');
      });
    } catch (cause) {
      setError(`导入失败：${apiMessage(cause)}`);
    }
  }

  async function reuseAsset(asset: GalleryAsset) {
    const sourceJobId = asset.source_job_id || asset.gpu_job_id;
    if (!sourceJobId) {
      setError('该素材没有来源任务记录。');
      return;
    }
    try {
      const job = await getGpuJob(sourceJobId);
      setViewer(null);
      setAgainJob(job);
    } catch (cause) {
      setError(`再次生成：${apiMessage(cause)}`);
    }
  }

  function syncUpdatedAsset(next: GalleryAsset) {
    setGallery((curr) => curr.map((i) => i.id === next.id ? next : i));
    setReferenceImages((curr) => curr.map((i) => i.id === next.id ? next : i));
    setViewer((curr) => curr?.id === next.id ? next : curr);
  }

  function cleanupDeletedAssetIds(ids: Set<string>) {
    if (!ids.size) return;
    setGallery((curr) => curr.filter((i) => !ids.has(i.id)));
    setReferenceImages((curr) => curr.filter((i) => !ids.has(i.id)));
    setSelectedAssets((curr) => curr.filter((id) => !ids.has(id)));
    setViewer((curr) => curr && ids.has(curr.id) ? null : curr);
    setParams((curr) => {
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
    });
  }

  async function favorite(asset: GalleryAsset) {
    try {
      const next = await updateAsset(asset.id, !asset.favorite);
      syncUpdatedAsset(next);
    } catch (cause) {
      setError(apiMessage(cause));
    }
  }

  async function rename(asset: GalleryAsset, filename: string): Promise<boolean> {
    setError('');
    try {
      const next = await renameAsset(asset.id, filename);
      syncUpdatedAsset(next);
      return true;
    } catch (cause) {
      setError(`重命名失败：${apiMessage(cause)}`);
      return false;
    }
  }

  async function remove(asset: GalleryAsset) {
    setError('');
    try {
      await deleteAsset(asset.id);
      cleanupDeletedAssetIds(new Set([asset.id]));
    } catch (cause) {
      setError(`删除失败：${apiMessage(cause)}`);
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
      const next = await saveGpuPreset({ name, workflow_version_id: workflowId, overrides: params });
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

  async function stopCompute() {
    await action('stop', async () => {
      await stopOwnGpuCompute();
      setConfirm(null);
      setError('已发出取消任务请求；未自动释放没有任务的保留实例。');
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
    changeRuntimeChoice({ ...runtimeChoice, accountId: instance.account_id || null, instanceId: id });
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
    const dailyCap = Number(usage?.daily_limit || settings?.budget?.daily_units || 0) || 100;
    const patch: Record<string, unknown> = { allow_allocation: true };
    if (isAccountBudgetMissing(account)) {
      patch.budget = { daily: dailyCap, daily_units: dailyCap };
    }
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

  async function executeRetry(job: GpuJob, executionPolicy?: Record<string, unknown>) {
    const id = job.id;
    const key = retryKeys.current[id] || `attempt:${id}:${keyId()}`;
    retryKeys.current[id] = key;
    try {
      if (job.state === 'completed') {
        await retryGpuJob(id, key, executionPolicy);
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

  function retryJobById(id: string) {
    const job = jobs.find((item) => item.id === id);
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
      setJobError('工作流冒烟任务请到「设置 › 工作流 + 模型设置 › 一键启用」重新触发。');
      return;
    }
    if (job.provider === 'colab' && job.error_code === 'gpu_timeout' && !job.prep && (job.resolved_params || job.params)) {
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
      setError('上次运行超时。已带回生成参数，请调整时限或生成参数后再提交。');
      setAgainJob(job);
      return;
    }
    if (job.provider === 'colab') {
      setRetryError('');
      setRetryTarget(job);
      return;
    }
    void action('retry', async () => {
      await executeRetry(job);
    });
  }

  async function confirmRetry(job: GpuJob, executionPolicy: Record<string, unknown>) {
    setRetryError('');
    setLoading('retry');
    try {
      await executeRetry(job, executionPolicy);
      setRetryTarget(null);
    } catch (cause) {
      setRetryError(apiMessage(cause));
    } finally {
      setLoading('');
    }
  }

  async function archiveJob(job: GpuJob, archived: boolean) {
    const updated = await setGpuJobArchived(job.id, archived);
    setJobs((current) => current.map((item) => item.id === job.id ? { ...item, ...updated, archived_at: updated.archived_at || null } : item));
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
    await action('stop-instance', async () => {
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

  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        if (viewer) setViewer(null);
        else if (detail) setDetail(null);
        else if (stopTarget) setStopTarget(null);
        else if (confirm) setConfirm(null);
        else if (showNewProject) setShowNewProject(false);
        else if (showProjectSheet) setShowProjectSheet(false);
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [viewer, detail, stopTarget, confirm, showProjectSheet, showNewProject]);

  function handleLogout() {
    void action('logout', logoutSession);
  }

  if (!loggedIn) {
    return (
      <main>
        <p role="status">{profileError || '正在读取账号信息…'}</p>
        {profileError && <button type="button" onClick={() => {
          setProfileError('');
          setLoginRefresh((count) => count + 1);
        }}>重试</button>}
      </main>
    );
  }

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="brandMark"><Triangle size={16} strokeWidth={1.6} aria-hidden /></span>
          <span className="brandText">
            <strong>Colab GPU Studio</strong>
            <small>
              {currentUser
                ? `${currentUser.display_name || currentUser.username}${isAdmin ? ' · 超级管理员' : ''}`
                : settings?.offline_mode ? '离线演示' : 'Colab 多用户工作台'}
            </small>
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
            onStopInstance={(instance) => setStopTarget(instance)}
            onEmergencyStop={() => setConfirm('stop')}
            onOpenCompute={() => openSettings('usage')}
            onOpenSettings={() => openSettings(isAdmin ? 'accounts' : 'resources')}
          />
          <button className="projectChip" type="button" aria-label="切换项目" onClick={() => setShowProjectSheet(true)}>
            <Folder size={15} strokeWidth={1.6} aria-hidden />
            <span>{activeProject ? projectOptionLabel(activeProject, projects) : '选择项目'}</span>
            <ChevronDown size={14} strokeWidth={1.6} aria-hidden />
          </button>
          <button className="iconButton" type="button" aria-label="新建项目" title="新建项目" onClick={() => setShowNewProject(true)}>
            <Plus size={18} strokeWidth={1.6} aria-hidden />
          </button>
          <button className="iconButton mobileSettings" aria-label="打开设置" onClick={() => openSettings(isAdmin ? 'accounts' : 'resources')}>
            <SettingsIcon size={18} strokeWidth={1.6} aria-hidden />
          </button>
        </div>
      </header>

      <nav className="workspaceNav" aria-label="工作区导航">
        {tabs.map((item) => {
          const Icon = tabIcons[item];
          return (
            <button key={item} type="button" className={item === '设置' ? 'navSettingsItem' : undefined}
              aria-label={item === '设置' ? '打开设置' : undefined}
              aria-current={tab === item ? 'page' : undefined}
              onClick={() => {
                if (item === '设置') openSettings(isAdmin ? 'accounts' : 'resources');
                else setTab(item);
              }}>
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
      />
      <NewProjectDialog open={showNewProject} onClose={() => setShowNewProject(false)} onCreate={createLocalProject} />

      {/* 主工作区 */}
      <main className={styles.page}>
        {tab === '创作' && (
          <CreatePanel
            projectId={projectId}
            models={models}
            workflows={workflows}
            presets={presets}
            settings={settings}
            manifest={manifest}
            params={params}
            setParams={setParams}
            gallery={projectReferenceAssets}
            outputs={gallery}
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
            onOpenAsset={setViewer}
            onFavoriteAsset={(asset) => void favorite(asset)}
            onReuseAsset={(asset) => void reuseAsset(asset)}
            onOpenJobDetail={(job) => void action('inspect', async () => setDetail(await getGpuJob(job.id)))}
            onCancelJob={(id) => void action('cancel', async () => { await cancelGpuJob(id); await refreshJobs(); })}
            onRetryJob={retryJobById}
            onRetainJob={(job) => void retainJob(job)}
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
          <TasksPanel
            jobs={enrichedJobs}
            error={jobError}
            refreshing={refreshingJobs}
            onRefresh={() => void refreshJobs()}
            onCancel={(id) => void action('cancel', async () => { await cancelGpuJob(id); await refreshJobs(); })}
            onRetry={retryJobById}
            onDetail={(job) => void action('inspect', async () => setDetail(await getGpuJob(job.id)))}
            onRetain={(job) => void retainJob(job)}
            onCancelRetain={(job) => void cancelRetainJob(job)}
            onArchive={archiveJob}
            onRelease={releaseJobInstance}
            onInstance={(job) => { const instance = instances.find((item) => instanceIdOf(item) === String(job.instance_id || '')); if (instance) { const id = instanceIdOf(instance); setRuntimeChoice((curr) => ({ ...curr, accountId: instance.account_id || null, instanceId: id, lifecycle: curr.lifecycle, retainIdleMinutes: curr.retainIdleMinutes })); openSettings('resources'); } }}
          />
        )}

        {tab === '作品' && (
          <GalleryPanel
            gallery={gallery}
            uploadedAssets={uploadedAssets}
            source={gallerySource}
            onSourceChange={setGallerySource}
            error={error}
            uploadProgress={uploadProgress}
            onUpload={(file) => handleUpload(file, { autoSelect: false })}
            onFavorite={(asset) => void favorite(asset)}
            onRename={rename}
            onDelete={remove}
            onBatchDelete={removeBatch}
            onOpen={setViewer}
            onReuse={(asset) => void reuseAsset(asset)}
            onGoCreate={() => setTab('创作')}
          />
        )}

        {tab === '设置' && (
          <SettingsPanel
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
            oauthJustConnected={oauthJustConnected}
            hasUsableColab={hasUsableColab}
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
              void getGpuJob(jobId).then(setDetail).catch((cause) => setError(apiMessage(cause)));
            }}
            onUseProject={(id) => { chooseProject(id); setTab('任务'); }}
            onActivated={() => { void getGpuWorkflows().then(setWorkflows); void getGpuModels().then(setModels).catch(() => undefined); }}
            onLogout={handleLogout}
            onBack={() => setTab('创作')}
          />
        )}
      </main>

      {/* 确认释放单台实例 */}
      {stopTarget && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setStopTarget(null)}>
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
              <button className="button secondary" type="button" disabled={loading === 'stop-instance'} onClick={() => setStopTarget(null)}>取消</button>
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
          key={retryTarget.id}
          job={retryTarget}
          fallbackChoice={runtimeChoice}
          accounts={accounts}
          instances={instances}
          specs={specs}
          loadingCheck={loading === 'check'}
          onCheckGpu={() => void checkGpu()}
          runtimeCap={runtimeCap}
          busy={loading === 'retry'}
          error={retryError}
          onClose={() => {
            if (loading !== 'retry') {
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
          onConfirm={(policy) => void confirmRetry(retryTarget, policy)}
        />
      )}

      {/* 确认急停弹窗 */}
      {confirm === 'stop' && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setConfirm(null)}>
          <section
            className={styles.dialog}
            role="dialog"
            aria-modal="true"
            aria-label="确认停止"
            onClick={(e) => e.stopPropagation()}
          >
            <h2>停止全部任务？</h2>
            <p className="muted">会取消所有正在跑的任务，并关闭对应的 Colab GPU 机器。已经花掉的 CU 不会退回。</p>
            <div className="actions">
              <button className="button secondary" type="button" onClick={() => setConfirm(null)}>取消</button>
              <button className="button danger" type="button" onClick={() => void stopCompute()}>确认停止</button>
            </div>
          </section>
        </div>
      )}

      {/* 任务详情 */}
      {detail && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setDetail(null)}>
          <section className={`${styles.dialog} ${styles.detailDialog}`} role="dialog" aria-modal="true" aria-label="任务详情" onClick={(e) => e.stopPropagation()}>
            <div className={styles.cardHead}>
              <h2>任务详情 · {detail.id.slice(0, 8)}</h2>
              <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={() => setDetail(null)}><X size={18} strokeWidth={1.6} aria-hidden /></button>
            </div>
            <dl className={styles.kv}>
              <dt>状态</dt><dd>{jobStateLabel(detail.state, detail)}</dd>
              <dt>运行方式</dt><dd>{detail.provider === 'mock' ? '离线模拟' : detail.provider === 'colab' ? detail.prep ? 'Colab CPU（缓存准备）' : 'Colab GPU' : shown(detail.provider)}</dd>
              <dt>创建时间</dt><dd>{formatInstanceTime(detail.created_at)}</dd>
            </dl>
            <p className="muted small">{taskStatusNote(detail)}</p>
            {Array.isArray(detail.attempts) && <details className="foldable" open>
              <summary>执行记录</summary>
              <div className="foldContent">
                {detail.attempts.length ? detail.attempts.map((attempt: Record<string, unknown>) => <p key={String(attempt.id)}>
                  第 {String(attempt.attempt)} 次 · {jobStateLabel(String(attempt.state))}
                  {attempt.error_code ? ` · ${String(attempt.error_code)}` : ''}
                </p>) : <p className="muted">还没有开始执行</p>}
              </div>
            </details>}
            {detailError && <p className="status error" role="status">日志刷新失败 · {detailError}</p>}
            <JobHistoryDetails job={detail} live={!terminalStates.has(String(detail.state || '').toLowerCase())} onOpenJob={(jobId) => void action('inspect', async () => setDetail(await getGpuJob(jobId)))} />
            {stageSecondsTotal(jobDetailTimings(detail)) ? <p className="muted small">各阶段相加约 {stageSecondsTotal(jobDetailTimings(detail))}。阶段按秒独立计时，可能重叠，不是工作流发布又额外等了这么久。</p> : null}
            {detail.resolved_params ? (
              <details className="foldable">
                <summary>本次使用的参数</summary>
                <div className="foldContent">
                  <dl className={styles.kv}>
                    {paramRows(detail.resolved_params).map((row) => <Fragment key={row.key}><dt>{row.label}</dt><dd>{row.value}</dd></Fragment>)}
                  </dl>
                </div>
              </details>
            ) : null}
          </section>
        </div>
      )}

      {/* 作品 / 素材查看 */}
      {viewer && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setViewer(null)}>
          <section className={`${styles.dialog} ${styles.viewerDialog}`} role="dialog" aria-modal="true" aria-label="查看作品" onClick={(e) => e.stopPropagation()}>
            <div className={`${styles.cardHead} ${styles.viewerHead}`}>
              <h2>{viewer.filename || viewer.id}</h2>
              <div className={styles.viewerHeadActions}>
                <button className="button secondary small" type="button" onClick={async (event) => {
                  const panel = event.currentTarget.closest('section');
                  try {
                    if (document.fullscreenElement) await document.exitFullscreen();
                    else if (panel?.requestFullscreen) await panel.requestFullscreen();
                    else throw new Error('当前浏览器不支持全屏');
                  } catch (error) { setError(apiMessage(error)); }
                }}><Maximize2 size={14} strokeWidth={1.6} aria-hidden />全屏查看</button>
                <button className="button secondary small" type="button" onClick={async () => {
                  if (document.fullscreenElement) await document.exitFullscreen().catch(() => {});
                  setViewer(null);
                }}>关闭</button>
              </div>
            </div>
            <div className={styles.viewerMeta}>
              <span className="pill">{viewer.source_job_id || viewer.gpu_job_id ? '生成作品' : '上传素材'}</span>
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
            {viewer.mime.startsWith('video/') ? (
              <video className={styles.viewerVideo} src={assetUrl(viewer)} controls autoPlay playsInline />
            ) : viewer.mime.startsWith('image/') ? (
              <img className={styles.viewerImage} src={assetUrl(viewer)} alt="" />
            ) : viewer.mime.startsWith('audio/') ? (
              <audio className={styles.viewerAudio} src={assetUrl(viewer)} controls />
            ) : (
              <p className="muted">这是诊断文件，不能直接预览，请下载查看。</p>
            )}
            <div className={styles.viewerActions}>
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
                <button className="button secondary small" type="button" onClick={() => void reuseAsset(viewer)}>
                  <RotateCcw size={14} strokeWidth={1.6} aria-hidden />用同样参数再来一次
                </button>
              )}
              <a className="button secondary small" href={assetUrl(viewer)} download={viewer.filename || viewer.id} target="_blank" rel="noreferrer">
                <Download size={14} strokeWidth={1.6} aria-hidden />下载
              </a>
              <button
                className="button danger small"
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
    </div>
  );
}
