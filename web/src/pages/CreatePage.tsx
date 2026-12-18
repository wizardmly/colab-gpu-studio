import { MusicCreatePanel, MusicEmpty, type MusicDraft } from '../components/MusicCreatePanel';
import { AudioPlayButton } from '../components/AudioTrackCard';
import { isMusicWorkflow, musicBudget } from '../lib/music-params';
import { LoraPicker } from '../components/VideoLoras';
import { supportsLoras, type SelectedLora } from '../lib/video-loras';
import { JobCancelButton } from '../components/JobCancelButton';
import { useEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  Music, Sparkles, Image as ImageIcon, Film, Pencil, SlidersHorizontal, Play, Monitor, Cloud,
  Minus, Plus, RotateCcw, Cpu, Bookmark, ChevronDown, ChevronRight, Expand, Check, Star,
} from 'lucide-react';
import {
  assetUrl, type ComputeSpec,
  type GalleryAsset,
  type GpuJob,
  type GpuManifest,
  type GpuModel,
  type GpuPreset,
  type GpuSettings,
  type GpuWorkflow,
  type Provider,
} from '../lib/gpu-api';
import { formatGpuSpecLabel } from '../lib/colab-check';
import { GpuParamForm, initialValue, optionSummary, splitParams, typicalMinutes } from '../components/GpuParamForm';
import { ReferencePicker, supportsReferences } from '../components/ReferencePicker';
import { VisualAssetSlots } from '../components/VisualAssetSlots';
import { canAutoReuse, keepaliveLabel, sharedCandidate, sharedGpu, sharedIncompatibility, sharedState, sharedWorkflow } from '../lib/shared-instance';
import { RuntimeSelection } from '../components/RuntimeSelection';
import { lifecycleSummary } from '../components/ColabRuntimeBar';
import type { RuntimeSelectionValue } from '../components/RuntimeSelection';
import type { GpuAccount, GpuInstance } from '../components/AccountDirectory';
import { InfoTip, Segmented } from '../components/ui';
import { colabPipelineSteps, describeColabRuntime, shortGpuName, swapReferenceTags } from '../lib/colab-studio';
import { instanceIdentity, instanceQueueable, instanceReusable } from '../lib/instance-submission';
import { errorSummary } from '../lib/job-detail-copy';
import { jobStageLabel } from '../lib/job-stage-rows';
import { friendlyLabel, RUNTIME_HELP } from '../lib/labels';
import { parameterKey, parameterList, progressPercent, terminalStates } from '../lib/ui-helpers';
import {
  groupWorkflowFamilies,
  pickableWorkflows,
  pickDefaultWorkflow,
  pickPreferredFamily,
  specBadgeText,
  workflowCategory,
  workflowTitle,
  workflowUsage,
  type CreationCategory,
} from '../lib/workflow-copy';
import styles from '../gpu.module.css';
import ui from './CreatePage.module.css';
import { CreationSheet, usePhoneLayout } from './CreationSheet';

const panelTitles = {
  parameters: '生成参数', advanced: '高级参数', runtime: '机器分配与运行设置', presets: '参数预设',
  model: '模型选择', prompt: '编辑提示词',
};
type Panel = keyof typeof panelTitles;

type Category = CreationCategory;
export type RuntimeChoice = RuntimeSelectionValue;

export { workflowCategory, type CreationCategory } from '../lib/workflow-copy';

const categoryMeta = {
  image: { label: '图片生成', Icon: ImageIcon },
  video: { label: '视频生成', Icon: Film },
  audio: { label: '音乐生成', Icon: Music },
} as const;

/** 常用画幅。图片使用固定尺寸表；视频等小分辨率工作流按工作流默认像素量等比换算。 */
const RATIOS = [
  { label: '1:1', rw: 1, rh: 1, size: [992, 992] },
  { label: '2:3', rw: 2, rh: 3, size: [832, 1248] },
  { label: '3:4', rw: 3, rh: 4, size: [768, 1024] },
  { label: '9:16', rw: 9, rh: 16, size: [576, 1024] },
  { label: '4:3', rw: 4, rh: 3, size: [1024, 768] },
  { label: '16:9', rw: 16, rh: 9, size: [1024, 576] },
] as const;

export function snapSide(value: number, step: number, min: number, max: number) {
  const steps = Math.max(0, Math.min(Math.floor((max - min) / step), Math.round((value - min) / step)));
  return min + steps * step;
}

export function buildSizes(defW: number, defH: number, step: number, min: number, max: number) {
  const area = defW * defH;
  const scale = area > 0 && area < 700_000;
  const clamp = (v: number) => snapSide(v, step, min, max);
  return RATIOS.map((ratio) => {
    let [w, h]: number[] = [...ratio.size];
    if (scale) {
      h = Math.sqrt(area * ratio.rh / ratio.rw);
      w = h * ratio.rw / ratio.rh;
    }
    return { ...ratio, w: clamp(w), h: clamp(h) };
  });
}

export function Pipeline({ job }: { job: GpuJob }) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);
  const start = job.started_at || job.created_at;
  const epoch = typeof start === 'number' ? start * 1000 : Date.parse(String(start));
  const elapsed = Math.max(0, Math.floor((now - epoch) / 1000));
  const labels = ['申请 GPU', '恢复模型', '采样生成', '保存作品'];
  return <span className={ui.pipeline}>
    {colabPipelineSteps(job).map((step, i) =>
      <span key={step.key} data-stage={step.status} aria-current={step.status === 'active' ? 'step' : undefined}>{labels[i]}</span>)}
    {Number.isFinite(elapsed) && <span>已用 {Math.floor(elapsed / 60)}:{String(elapsed % 60).padStart(2, '0')}</span>}
  </span>;
}

export function CreatePanel({
  projectId, category: controlledCategory, onCategoryChange, models, workflows, presets, settings, manifest, params, setParams, musicDrafts, loras = [], setLoras, gallery,
  jobs = [], highlightedJobId = null, outputs = [], completedIds, onOpenAsset, onFavoriteAsset, onInfo,
  selectedAssets, setSelectedAssets, uploadProgress, onUpload, setModelId, workflowId, setWorkflowId,
  runtime, setRuntime, maxRuntime, setMaxRuntime, runtimeCap, runtimeError, timeoutRisk, batchCount, setBatchCount, batchMode,
  runtimeChoice, accounts, instances, specs = [], loadingCheck = false, onCheckGpu, onRuntimeChoiceChange,
  loading, error, onSubmit, onApplyPreset, onSavePreset,
  onOpenJobDetail, onCancelJob, onRetryJob,
  onOpenGallery, onOpenAssets, onOpenJobs, onOpenSettings, onOpenWorkflows, onQuickEnableAccount, isAdmin = false,
}: {
  projectId: string;
  category?: Category;
  onCategoryChange?: (next: Category) => void;
  musicDrafts?: Map<string, MusicDraft>;
  models: GpuModel[];
  workflows: GpuWorkflow[];
  presets: GpuPreset[];
  settings: GpuSettings | null;
  manifest: GpuManifest | null;
  loras?: SelectedLora[];
  setLoras?: (picks: SelectedLora[]) => void;
  params: Record<string, unknown>;
  setParams: Dispatch<SetStateAction<Record<string, unknown>>>;
  gallery: GalleryAsset[];
  outputs?: GalleryAsset[];
  completedIds?: Set<string>;
  onInfo?: (message: string) => void;
  jobs?: GpuJob[];
  highlightedJobId?: string | null;
  selectedAssets: string[];
  setSelectedAssets: (value: string[]) => void;
  uploadProgress: Record<string, number>;
  onUpload: (file: File) => Promise<GalleryAsset | null>;
  modelId: string;
  setModelId: (value: string) => void;
  workflowId: string;
  setWorkflowId: (value: string) => void;
  runtime: Provider;
  setRuntime: (value: Provider) => void;
  maxRuntime: number;
  setMaxRuntime: (value: number) => void;
  runtimeCap: number;
  runtimeError: string;
  timeoutRisk: string;
  batchCount: number;
  setBatchCount: (n: number) => void;
  batchMode: 'save' | 'smart' | 'batch' | 'retain';
  setBatchMode: (m: 'save' | 'smart' | 'batch' | 'retain') => void;
  runtimeChoice: RuntimeChoice;
  accounts: GpuAccount[];
  instances: GpuInstance[];
  specs?: ComputeSpec[];
  loadingCheck?: boolean;
  onCheckGpu?: () => void;
  onRuntimeChoiceChange: (value: RuntimeChoice) => void;
  loading: string;
  error: string;
  onSubmit: () => void;
  onApplyPreset: (preset: GpuPreset) => void;
  onSavePreset: (name: string) => void;
  onOpenAsset?: (asset: GalleryAsset, list: GalleryAsset[]) => void;
  onFavoriteAsset?: (asset: GalleryAsset) => void;
  onOpenJobDetail?: (job: GpuJob) => void;
  onCancelJob?: (id: string) => void;
  onRetryJob?: (id: string) => void;
  onOpenGallery?: () => void;
  onOpenAssets?: () => void;
  onOpenJobs?: () => void;
  onOpenSettings?: () => void;
  onOpenWorkflows?: () => void;
  onQuickEnableAccount?: (account: GpuAccount) => void;
  isAdmin?: boolean;
}) {
  const phone = usePhoneLayout();
  const [panel, setPanel] = useState<Panel | null>(null);
  const closePanel = () => setPanel(null);
  const lastWorkflow = useRef(new Map<string, string>());
  const recent = useMemo(() => {
    const items = outputs.filter(a => (!a.project_id || a.project_id === projectId) && /^(image|video|audio)\//.test(a.mime));
    const unique = new Map(items.map(asset => [asset.id, asset]));
    return [...unique.values()].sort((a, b) => String(b.created_at).localeCompare(String(a.created_at))).slice(0, 6);
  }, [outputs, projectId]);
  const [recentOpen, setRecentOpen] = useState(true);
  const [undoPrompt, setUndoPrompt] = useState('');
  const [attempted, setAttempted] = useState(false);
  const mediaRef = useRef<HTMLDivElement>(null);
  const [customSize, setCustomSize] = useState(false);
  const [sizeHelp, setSizeHelp] = useState('');
  useEffect(() => {
    if (!sizeHelp) return;
    const timer = window.setTimeout(() => setSizeHelp(''), 4000);
    return () => window.clearTimeout(timer);
  }, [sizeHelp]);
  const [presetName, setPresetName] = useState('');
  const expandedPrompt = useRef<HTMLTextAreaElement | null>(null);
  const promptRef = useRef<HTMLTextAreaElement | null>(null);
  const workflowIdRef = useRef(workflowId);
  workflowIdRef.current = workflowId;

  const safeUpload = async (file: File): Promise<GalleryAsset | null> => {
    const originWorkflowId = workflowIdRef.current;
    const asset = await onUpload(file);
    if (asset && workflowIdRef.current !== originWorkflowId) return null;
    return asset;
  };

  /* ───── 工作流分组：同一个 workflow_key 的所有版本归为一族 ───── */
  const families = useMemo(() => groupWorkflowFamilies(workflows), [workflows]);

  const activeWorkflow = workflows.find((item) => item.id === workflowId);
  const currentFamily = activeWorkflow ? families.find((f) => f.key === activeWorkflow.workflow_key) : undefined;
  const [showMusicEmpty, setShowMusicEmpty] = useState(false);
  const audioFamilyCount = families.filter(f => f.category === 'audio').length;
  const derivedEmptyMusic = !audioFamilyCount && (showMusicEmpty || (activeWorkflow && workflowCategory(activeWorkflow) === 'audio'));
  const category: Category = controlledCategory ?? (derivedEmptyMusic ? 'audio' : currentFamily?.category || 'image');
  const emptyMusic = category === 'audio' && !audioFamilyCount;
  const music = category === 'audio' && !emptyMusic && activeWorkflow && isMusicWorkflow(activeWorkflow);
  const maxCount = category === 'audio' ? 4 : 100;
  const imageFamilyCount = useMemo(() => families.filter((f) => f.category === 'image').length, [families]);
  const videoFamilyCount = useMemo(() => families.filter((f) => f.category === 'video').length, [families]);
  useEffect(() => {
    if (!emptyMusic && workflowId && currentFamily) lastWorkflow.current.set(`${projectId}:${category}`, workflowId);
  }, [category, currentFamily, workflowId, projectId, emptyMusic]);

  const categoryFamilies = families.filter((f) => f.category === category);
  const activeVersions = currentFamily ? pickableWorkflows(currentFamily) : [];
  const workflowPresets = presets.filter((p) => p.workflow_version_id === workflowId);
  const modelName = (id?: string) => models.find((m) => m.model_id === id)?.display_name || id || '';

  function chooseWorkflow(wf: GpuWorkflow) {
    setModelId(wf.model_id);
    setWorkflowId(wf.id);
  }
  function chooseFamily(fam: typeof families[number]) {
    const target = pickDefaultWorkflow(fam);
    if (target) chooseWorkflow(target);
  }
  function switchCategory(next: Category) {
    if (next === category) return;
    closePanel();
    if (onCategoryChange) {
      onCategoryChange(next);
      return;
    }
    setShowMusicEmpty(next === 'audio' && !audioFamilyCount);
    const previous = lastWorkflow.current.get(`${projectId}:${next}`);
    const previousWorkflow = families.filter(f => f.category === next).flatMap(pickableWorkflows).find(wf => wf.id === previous);
    if (previousWorkflow) return chooseWorkflow(previousWorkflow);
    const fam = pickPreferredFamily(families.filter((f) => f.category === next));
    if (fam) chooseFamily(fam);
  }

  const subtitle = activeWorkflow
    ? String(workflowUsage(activeWorkflow) || activeWorkflow.description || activeWorkflow.manifest?.description || manifest?.description || modelName(activeWorkflow.model_id))
    : '';

  /* ───── 提示词、尺寸 ───── */
  const plist = useMemo(() => parameterList(manifest), [manifest]);
  const keys = useMemo(() => plist.map((p, i) => parameterKey(p, i)), [plist]);
  const promptKey = keys.find((k) => k === 'prompt') || keys.find((k) => /prompt|caption/i.test(k) && !/negative/i.test(k)) || 'prompt';
  const hasSize = keys.includes('width') && keys.includes('height');
  const wParam = plist.find((p, i) => parameterKey(p, i) === 'width');
  const hParam = plist.find((p, i) => parameterKey(p, i) === 'height');
  const step = Number(wParam?.step) > 1 ? Number(wParam?.step) : 16;
  const minSide = Math.max(Number(wParam?.min) || 0, Number(hParam?.min) || 0, 256);
  const maxSide = Math.min(Number(wParam?.max) || 2048, Number(hParam?.max) || 2048);
  const sizes = useMemo(
    () => buildSizes(Number(wParam?.default) || 0, Number(hParam?.default) || 0, step, minSide, maxSide),
    [wParam, hParam, step, minSide, maxSide],
  );
  const curW = Number(params.width) || 0;
  const curH = Number(params.height) || 0;
  const matched = sizes.find((s) => s.w === curW && s.h === curH);
  const showCustom = customSize || !matched;

  useEffect(() => { setCustomSize(false); setSizeHelp(''); setPanel(null); setPresetName(''); setUndoPrompt(''); setAttempted(false); }, [workflowId, projectId]);
  useEffect(() => { setPanel(null); }, [phone, category]);

  const excluded = useMemo(() => [promptKey, ...(hasSize ? ['width', 'height'] : [])], [promptKey, hasSize]);
  const split = useMemo(() => splitParams(manifest, excluded), [manifest, excluded]);
  const missingRequiredAssets = useMemo(
    () => split.assets.filter(({ key, param }) => {
      if (param.required !== true) return false;
      const value = params[key];
      return value === undefined || value === null || (typeof value === 'string' && value.trim() === '');
    }),
    [split.assets, params],
  );
  const missingAssetNotice = missingRequiredAssets.length > 0
    ? `请先选择或上传必填参考图：${missingRequiredAssets.map(({ key, param }) => friendlyLabel(key, param.label || param.name || key)).join('、')}`
    : '';
  useEffect(() => { if (!missingAssetNotice) setAttempted(false); }, [missingAssetNotice]);
  const refSlots = split.assets.filter(({ key, param }) => param.slot_group === 'refs' || /^ref_\d+$/i.test(key));
  const multiRef = refSlots.length > 1;
  const rawPrompt = String(params[promptKey] ?? '');
  // 编辑器用短标签，预设、草稿和任务始终保留工作流原生的引用格式。
  const promptValue = multiRef ? rawPrompt.replace(/<Picture (\d+)>/g, '@图$1') : rawPrompt;
  const patch = (next: Record<string, unknown>) => setParams((curr) => ({ ...curr, ...next }));
  function changePrompt(value: string) {
    setUndoPrompt('');
    patch({ [promptKey]: multiRef ? value.replace(/@图(\d+)/g, '<Picture $1>') : value });
  }
  function insertPromptTag(tag: string) {
    const target = expandedPrompt.current ?? promptRef.current;
    const start = target?.selectionStart ?? promptValue.length;
    const end = target?.selectionEnd ?? start;
    const token = tag.replace(/<Picture (\d+)>/g, '@图$1') + ' ';
    changePrompt(promptValue.slice(0, start) + token + promptValue.slice(end));
    target?.focus();
    requestAnimationFrame(() => target?.setSelectionRange(start + token.length, start + token.length));
  }
  function patchAssets(delta: Record<string, unknown>, removed?: number | 'all' | [number, number]) {
    if (removed === undefined) return patch(delta);
    setUndoPrompt('');
    if (Array.isArray(removed)) return patch({ ...delta, [promptKey]: swapReferenceTags(rawPrompt, ...removed) });
    const prompt = rawPrompt.replace(/<Picture (\d+)>( *)/g, (tag, num, space) => {
      if (removed === 'all' || Number(num) === removed) return '';
      return Number(num) > removed ? `<Picture ${Number(num) - 1}>${space}` : tag;
    });
    patch({ ...delta, [promptKey]: prompt });
  }

  /* ───── Colab 运行时与运行态提醒数据 ───── */
  const summary = useMemo(
    () => describeColabRuntime({ runtime, settings, accounts, instances, runtimeChoice }),
    [runtime, settings, accounts, instances, runtimeChoice],
  );
  const realAvailable = Boolean(settings?.real_enabled) && settings?.offline_mode !== true;
  const effectiveQueueMode = runtimeChoice.queueMode === 'new_instance' ? 'new_instance' : 'queue';
  const pinnedReusable = runtimeChoice.instanceId && effectiveQueueMode !== 'new_instance'
    ? summary.reusableInstances.find((item) => instanceIdentity(item) === runtimeChoice.instanceId) || null
    : null;
  const pinnedInstance = runtimeChoice.instanceId && effectiveQueueMode !== 'new_instance'
    ? instances.find((item) => instanceIdentity(item) === runtimeChoice.instanceId && instanceQueueable(item)) || null
    : null;
  const workflowUnpublished = !activeWorkflow || activeWorkflow.state !== 'published';
  const selectedWorkflow = activeWorkflow && sharedWorkflow(activeWorkflow, models, manifest);
  const shared = sharedCandidate(instances, runtime, selectedWorkflow, runtimeChoice);
  const warmed = shared?.warmup?.warmed_workflows?.includes(selectedWorkflow?.workflow_key || '');
  const selectedShared = instances.find(item => item.is_shared && instanceIdentity(item) === runtimeChoice.instanceId);
  const sharedError = selectedShared && (!instanceQueueable(selectedShared) ? '所选共享机已不可用'
    : selectedShared.provider !== runtime ? '所选共享机与运行方式不匹配' : sharedIncompatibility(selectedShared, selectedWorkflow));
  const missingPin = runtimeChoice.instanceId && !instances.some(item => instanceIdentity(item) === runtimeChoice.instanceId);
  const warmInstance = !summary.primaryInstance?.is_shared && summary.primaryInstance && instanceReusable(summary.primaryInstance)
    ? summary.primaryInstance
    : null;
  const specificGpu = runtimeChoice.gpuSelection === 'specific' && !runtimeChoice.instanceId
    ? runtimeChoice.requestedSpec || null
    : null;
  const unmatched = !shared && !runtimeChoice.instanceId && effectiveQueueMode === 'queue' && selectedWorkflow
    ? instances.find(item => item.is_shared && item.provider === runtime && instanceQueueable(item)
      && (!runtimeChoice.accountId || runtimeChoice.accountId === item.account_id)) : undefined;
  const mismatch = unmatched && sharedIncompatibility(unmatched, selectedWorkflow, specificGpu);
  const accountNotice = !workflowUnpublished && !shared && !sharedError && !missingPin && !mismatch
    && realAvailable && !summary.usableAccounts.length;
  const workflowGpu = shared ? sharedGpu(shared) : pinnedInstance
    ? shortGpuName(pinnedInstance)
    : specificGpu?.accelerator?.toUpperCase()
      || (runtimeChoice.gpuSelection === 'auto' ? 'GPU' : specBadgeText(manifest ?? activeWorkflow?.manifest) || 'GPU');

  const activeJobs = useMemo(
    () => jobs.filter((job) => !job.archived_at && !terminalStates.has(String(job.state || 'queued').toLowerCase())),
    [jobs],
  );
  const activeUserJobs = useMemo(
    () => activeJobs.filter((job) => !job.prep),
    [activeJobs],
  );

  const latestFailedJob = useMemo(() => {
    const failedJob = [...jobs]
      .filter((job) => !job.archived_at && ['failed', 'failed_final', 'blocked'].includes(String(job.state || '').toLowerCase()))
      .sort((a, b) => String(b.updated_at || b.created_at || '').localeCompare(String(a.updated_at || a.created_at || '')))[0];
    if (!failedJob) return null;
    const newestCompleted = [...jobs]
      .filter((job) => ['completed', 'succeeded'].includes(String(job.state || '').toLowerCase()))
      .sort((a, b) => String(b.updated_at || b.created_at || '').localeCompare(String(a.updated_at || a.created_at || '')))[0];
    const failedStamp = String(failedJob.updated_at || failedJob.created_at || '');
    const doneStamp = String(newestCompleted?.updated_at || newestCompleted?.created_at || '');
    if (failedJob.id === highlightedJobId || (failedStamp && (!doneStamp || failedStamp >= doneStamp))) {
      return failedJob;
    }
    return null;
  }, [jobs, highlightedJobId]);

  const activeLeadJob = activeJobs.find(j => j.id === highlightedJobId) ?? activeUserJobs[0] ?? activeJobs[0];
  const activeLeadPct = activeLeadJob ? progressPercent(activeLeadJob.progress) : null;
  const activeAccountAlias = summary.activeAccount?.alias || '自动账号';
  const hasCompute = summary.usableAccounts.length > 0 || Boolean(shared && (runtimeChoice.instanceId || canAutoReuse(shared)));
  const colabBlocked = runtime === 'colab' && !hasCompute;
  function allocationLabel() {
    if (effectiveQueueMode === 'new_instance') return specificGpu ? `新开 ${formatGpuSpecLabel(specificGpu, true)} 并行` : '新开机器并行';
    if (pinnedReusable) return `复用热机 ${shortGpuName(pinnedReusable)}`;
    if (pinnedInstance) return `排队接力 ${shortGpuName(pinnedInstance)}`;
    if (runtimeChoice.instanceId) return '所选机器不可用，请重新选择';
    if (specificGpu) return `指定 ${formatGpuSpecLabel(specificGpu, true)}`;
    return runtimeChoice.gpuSelection === 'auto' ? '按列表自动选 GPU' : '自动分配 GPU';
  }
  const summaryLine = shared ? `${runtime === 'mock' ? '模拟 · ' : ''}共享热机 · ${sharedGpu(shared)} · ${sharedState(shared)}`
    : runtime === 'mock'
    ? '离线模拟 · 不连接 Colab、不扣 CU'
    : summary.usableAccounts.length > 0
      ? `Colab GPU · ${activeAccountAlias} · ${allocationLabel()} · ${lifecycleSummary[runtimeChoice.lifecycle]}`
      : '需先完成 Google 账号授权或开启算力分配';

  if (!projectId) {
    return (
      <div className="empty">
        <strong>请先选择或新建项目</strong>
        <span>点右上角的项目名称，项目用来归档你的参数预设、素材和作品。</span>
      </div>
    );
  }

  const sizeLabel = hasSize ? (showCustom ? `${curW} × ${curH}` : matched?.label) : '';
  const optionLabels = optionSummary(split.options, params, category === 'audio');
  const settingsSummary = [sizeLabel, ...optionLabels].filter(Boolean).join(' · ');
  const bannerBlocked = workflowUnpublished || (realAvailable && !hasCompute);
  const advancedDefaults = Object.fromEntries(split.advanced.map(({ key, param }) => [key, initialValue(param)]));
  const changed = Object.keys(advancedDefaults).filter(k => params[k] !== undefined && params[k] !== advancedDefaults[k]).length;
  const minutes = typicalMinutes(manifest, params);
  const disabled = (music && (musicBudget(params).exceeded || !String(params.caption ?? '').trim())) || workflowUnpublished || !manifest || loading === 'submit' || loading === 'schema'
    || Boolean(runtimeError || sharedError) || colabBlocked;
  function submit() {
    if (disabled) return;
    closePanel();
    if (!missingAssetNotice) return onSubmit();
    setAttempted(true);
    requestAnimationFrame(() => {
      mediaRef.current?.focus({ preventScroll: true });
      mediaRef.current?.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
  }
  function snap(key: 'width' | 'height') {
    const value = snapSide(Number(params[key]) || 0, step, minSide, maxSide);
    if (value === params[key]) return;
    patch({ [key]: value });
    const message = `已按 ${step} 像素步长将${key === 'width' ? '宽度' : '高度'}调整为 ${value} px`;
    if (phone) setSizeHelp(message);
    else onInfo?.(message);
  }
  function fitFrame(ratio: number) {
    const area = curW * curH;
    const h = Math.min(maxSide, maxSide / ratio, Math.max(minSide, minSide / ratio, Math.sqrt(area / ratio)));
    setCustomSize(false);
    patch({ width: snapSide(h * ratio, step, minSide, maxSide), height: snapSide(h, step, minSide, maxSide) });
  }
  const modeCount = { image: imageFamilyCount, video: videoFamilyCount, audio: audioFamilyCount };
  const choices = categoryFamilies.map(family => {
    const list = pickableWorkflows(family);
    const sample = list.find(wf => wf.active) ?? list[0];
    const spec = specBadgeText(sample.manifest);
    return { family, name: workflowTitle(sample), spec };
  });
  const queueCount = batchCount > 1 ? `（共 ${batchCount} 条）` : '';
  const queueLabel = effectiveQueueMode === 'new_instance'
    ? `新开机器并行生成${queueCount}`
    : runtime === 'colab' ? `加入 ${workflowGpu} 排队${queueCount || '（自动接力热机）'}` : `加入排队生成${queueCount}`;
  const quantity = (
    <div className={styles.stepper}>
      <button type="button" aria-label="减少数量" disabled={batchCount <= 1} onClick={() => setBatchCount(Math.max(1, batchCount - 1))}><Minus size={16} strokeWidth={1.8} aria-hidden /></button>
      <input aria-label="生成数量" type="number" inputMode="numeric" min={1} max={maxCount} value={batchCount}
        onChange={(e) => setBatchCount(Math.max(1, Math.min(maxCount, Math.trunc(Number(e.target.value)) || 1)))} />
      <button type="button" aria-label="增加数量" disabled={batchCount >= maxCount} onClick={() => setBatchCount(Math.min(maxCount, batchCount + 1))}><Plus size={16} strokeWidth={1.8} aria-hidden /></button>
    </div>
  );
  const common = (
    <div className={ui.fields}>
      {hasSize && (
        <div className={styles.railGroup}>
          <div className={ui.line}><span>画幅比例</span><small>{curW || '—'} × {curH || '—'} px</small></div>
          <div className={styles.ratioGrid} role="group" aria-label="画幅比例">
            {sizes.map((s) => {
              const on = !showCustom && matched?.label === s.label;
              const box = 16;
              const bw = s.rw >= s.rh ? box : Math.round(box * s.rw / s.rh);
              const bh = s.rh >= s.rw ? box : Math.round(box * s.rh / s.rw);
              return (
                <button key={s.label} type="button" className={styles.ratioChip} data-active={on} aria-pressed={on}
                  title={`${s.label} (${s.w}×${s.h})`}
                  onClick={() => { setCustomSize(false); patch({ width: s.w, height: s.h }); }}>
                  <span className={styles.ratioShape} aria-hidden><i style={{ width: bw, height: bh }} /></span>
                  <strong>{s.label}</strong>
                </button>
              );
            })}
            <button type="button" className={styles.ratioChip} data-active={showCustom} aria-pressed={showCustom} onClick={() => setCustomSize(true)}>
              <span className={styles.ratioShape} aria-hidden><i className={styles.ratioDashed} style={{ width: 16, height: 12 }} /></span>
              <strong>自定义</strong>
            </button>
          </div>
          {showCustom && (
            <div className={styles.customSize}>
              <label className={styles.sizeInput}>
                <span>宽</span>
                <input type="number" inputMode="numeric" min={minSide} max={maxSide} step={step} value={String(params.width ?? '')} onBlur={() => snap('width')}
                  onChange={(e) => patch({ width: Number(e.target.value) || 0 })} />
                <em>px</em>
              </label>
              <span className="muted">×</span>
              <label className={styles.sizeInput}>
                <span>高</span>
                <input type="number" inputMode="numeric" min={minSide} max={maxSide} step={step} value={String(params.height ?? '')} onBlur={() => snap('height')}
                  onChange={(e) => patch({ height: Number(e.target.value) || 0 })} />
                <em>px</em>
              </label>
            </div>
          )}
          {showCustom && <p role="status" className="muted small">{sizeHelp || `建议取 ${step} 的倍数，范围 ${minSide}–${maxSide}。`}</p>}
        </div>
      )}
      <GpuParamForm key={`params:${workflowId}`} section="options" manifest={manifest} values={params}
        assets={gallery} uploadProgress={uploadProgress} onChange={(k, v) => patch({ [k]: v })}
        onUpload={safeUpload} excludeKeys={excluded} />
      {!phone && <div className={ui.line}><span>生成数量</span>{quantity}</div>}
      {split.advanced.length > 0 && (
        <button type="button" className={ui.advanced} onClick={() => setPanel('advanced')}>
          高级参数{changed > 0 && ` · 已改 ${changed} 项`}
          <small>{split.advanced.length <= 2
            ? split.advanced.map(({ key, param }) => /vae/i.test(key) ? 'VAE' : friendlyLabel(key, param.label || param.name || key)).join(' · ')
            : `${split.advanced.length} 项`}</small>
          <ChevronRight size={16} aria-hidden />
        </button>
      )}
      {activeWorkflow && supportsLoras(activeWorkflow.workflow_key) && manifest && setLoras && (
        <LoraPicker key={`loras:${workflowId}`} isAdmin={isAdmin} workflowKey={activeWorkflow.workflow_key} picks={loras} onChange={setLoras}
          mock={runtime === 'mock'} prompt={rawPrompt} onPrompt={value => patch({ [promptKey]: value })} />
      )}
    </div>
  );
  const advanced = (
    <div className={ui.fields}>
      <button type="button" className="button secondary small" disabled={!changed} onClick={() => patch(advancedDefaults)}>恢复全部默认参数</button>
      <GpuParamForm key={`advanced:${workflowId}`} workflowKey={activeWorkflow?.workflow_key} section="advanced" manifest={manifest} values={params} assets={gallery}
        uploadProgress={uploadProgress} onChange={(k, v) => patch({ [k]: v })} onUpload={safeUpload} excludeKeys={excluded} />
    </div>
  );
  const runtimeFields = (
    <div className={ui.fields} id="create-runtime">
      <div className={styles.cardHead}>
        <span className="muted small">运行方式</span>
        <InfoTip label="运行方式说明" text={<><span className={styles.tipLine}><b>离线模拟</b>：{RUNTIME_HELP.mock}</span><span className={styles.tipLine}><b>Colab GPU</b>：{RUNTIME_HELP.colab}</span></>} />
      </div>
      <Segmented<Provider>
        ariaLabel="运行方式"
        value={runtime}
        onChange={setRuntime}
        options={[
          { value: 'colab', label: 'Colab GPU', sub: settings?.real_enabled ? '真实出图' : '未启用', disabled: !settings?.real_enabled, icon: <Cloud size={16} strokeWidth={1.6} aria-hidden /> },
          { value: 'mock', label: '离线模拟', sub: '不扣 CU', icon: <Monitor size={16} strokeWidth={1.6} aria-hidden /> },
        ]}
      />
      <RuntimeSelection workflow={selectedWorkflow} value={runtimeChoice} accounts={accounts} instances={instances} provider={runtime}
        specs={specs} loadingCheck={loadingCheck} onCheckGpu={onCheckGpu}
        onChange={onRuntimeChoiceChange} />
      {!shared && batchMode === 'retain' && <p className="muted small">保留机器会继续产生 CU；Google 仍可能按配额回收空闲 VM。</p>}
      {runtime === 'colab' && (
        <div className="field">
          <label htmlFor="max-runtime">单个任务最长运行（分钟）</label>
          <input id="max-runtime" type="number" inputMode="numeric" min={1} max={runtimeCap} value={maxRuntime || ''}
            aria-invalid={Boolean(runtimeError)} aria-describedby="max-runtime-hint" onChange={(e) => setMaxRuntime(Number(e.target.value))} />
          <span id="max-runtime-hint" className={styles.hint}>服务器上限 {runtimeCap} 分钟（含环境恢复与采样时间）。</span>
          {runtimeError && <p className="status error" role="alert">{runtimeError}</p>}
          {timeoutRisk && <p className="status" role="status">{timeoutRisk}</p>}
        </div>
      )}
    </div>
  );
  const presetsForm = (
    <div className={ui.fields}>
      {workflowPresets.length > 0 && (
        <div className="field">
          <label htmlFor="preset-select">套用已存的参数预设</label>
          <select id="preset-select" defaultValue="" onChange={(e) => {
            const preset = presets.find((p) => p.id === e.target.value);
            if (preset) { onApplyPreset(preset); closePanel(); }
          }}>
            <option value="">选择预设…</option>
            {workflowPresets.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
        </div>
      )}
      <div className={styles.inlineForm}>
        <input aria-label="新预设名称" placeholder="保存当前参数为新预设" value={presetName} onChange={(e) => setPresetName(e.target.value)} />
        <button className="button secondary small" type="button" disabled={!presetName.trim() || !workflowId} onClick={() => { onSavePreset(presetName.trim()); setPresetName(''); }}>保存</button>
      </div>
    </div>
  );
  const promptTools = (
    <div className={ui.promptTools}>
      <small>{Array.from(promptValue).length} 字<span> · Ctrl+Enter 生成</span></small>
      {undoPrompt ? <button className={ui.expand} type="button" onClick={() => changePrompt(undoPrompt)}>撤回清空</button>
        : <button className={ui.expand} type="button" disabled={!promptValue} onClick={() => {
          setUndoPrompt(promptValue);
          patch({ [promptKey]: '' });
        }}>清空</button>}
    </div>
  );
  const promptEditor = (expanded: boolean) => (
    <textarea
      ref={expanded ? expandedPrompt : promptRef}
      aria-label={expanded ? '编辑提示词' : '提示词'}
      value={promptValue}
      disabled={loading === 'schema'}
      placeholder={category === 'audio' ? '描述曲风、乐器、节奏和情绪…' : category === 'video' ? `${multiRef ? '用 @图1 引用参考图，' : ''}描述画面动作、镜头运镜，可加「Audio: 轻柔风声与钢琴声」控制音频…` : '描述画面主体、风格、光线和构图…'}
      onKeyDown={event => {
        if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.nativeEvent.isComposing) {
          event.preventDefault();
          if (!event.repeat) submit();
        }
      }}
      rows={expanded ? 9 : 4}
      onChange={event => changePrompt(event.target.value)}
    />
  );
  const modelChoices = (
    <div className={ui.fields}>
      {choices.map(({ family, name, spec }) => (
        <button type="button" className={ui.modelOption} key={family.key}
          aria-pressed={family === currentFamily} onClick={() => { chooseFamily(family); closePanel(); }}>
          <span>{name}</span>{spec && <small>{spec}</small>}{family === currentFamily && <Check size={17} />}
        </button>
      ))}
    </div>
  );
  const panels = { parameters: common, runtime: runtimeFields, advanced, presets: presetsForm, model: modelChoices };
  const side = panel && panel !== 'prompt' ? panel : 'parameters';

  const recentStrip = recent.length > 0 && <section className={ui.recent} aria-label="近期作品">
    <div className={ui.line}>
      <button className={ui.expand} type="button" aria-expanded={recentOpen} onClick={() => setRecentOpen(!recentOpen)}>
        {recentOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}近期作品（{recent.length}）
      </button>
      <button className={ui.expand} type="button" onClick={onOpenGallery}>查看全部作品 →</button>
    </div>
    {recentOpen && <div className={ui.strip}>{recent.map(asset => (
      <div key={asset.id}>
        {asset.mime.startsWith('audio/') ? <>
          <AudioPlayButton asset={asset} />
          <button type="button" className={ui.trackName} aria-label={`查看 ${asset.filename || asset.id}`}
            onClick={() => onOpenAsset?.(asset, recent)}>{asset.filename || '音频详情'}</button>
        </> : <button type="button" aria-label={`查看 ${asset.filename || asset.id}`} onClick={() => onOpenAsset?.(asset, recent)}>
          {asset.mime.startsWith('image/') ? <img src={assetUrl(asset, true)} alt="" loading="lazy" />
            : asset.storage_location === 'drive_only' || asset.local_cached === false ? <Film size={20} /> : <video src={assetUrl(asset)} muted playsInline preload="metadata" />}
          {completedIds?.has(asset.source_job_id || asset.gpu_job_id || '') && <span>刚完成</span>}
        </button>}
        <button type="button" aria-label={asset.favorite ? '取消收藏' : '收藏'} aria-pressed={!!asset.favorite} onClick={() => onFavoriteAsset?.(asset)}>
          <Star size={14} fill={asset.favorite ? 'currentColor' : 'none'} />
        </button>
      </div>
    ))}</div>}
  </section>;

  const { label: categoryLabel, Icon: CategoryIcon } = categoryMeta[category];
  const modes = (
    <nav className={ui.mode} aria-label="创作类型">
      {(['image', 'video', 'audio'] as const).map(kind => (
        <button key={kind} type="button" disabled={kind !== 'audio' && !modeCount[kind]}
          aria-current={category === kind ? 'page' : undefined} onClick={() => switchCategory(kind)}>
          {kind === 'image' ? <ImageIcon size={17} aria-hidden /> : kind === 'audio' ? <Music size={17} aria-hidden /> : <Film size={17} aria-hidden />}
          {kind === 'image' ? '图片生成' : kind === 'audio' ? '音乐生成' : '视频生成'}
          <span className={ui.sr}>{modeCount[kind] ? `${modeCount[kind]} 个可用模型` : '暂未启用'}</span>
        </button>
      ))}
    </nav>
  );
  if (emptyMusic) return <div className={ui.studio}>
    <div className={ui.toolbar}>
      {modes}
      <div className={ui.emptyHeader}>
        <span className={ui.directionTitle}>
          <Music size={17} strokeWidth={1.8} aria-hidden />
          <span>音乐生成</span>
        </span>
      </div>
    </div>
    <MusicEmpty isAdmin={isAdmin} onOpen={onOpenWorkflows} />
  </div>;

  return (
    <div className={ui.studio}>
      <div className={ui.toolbar}>
        {modes}
        <div className={ui.toolbarMain}>
          <div className={ui.models}>
            <span className={ui.directionTitle}>
              <CategoryIcon size={17} strokeWidth={1.8} aria-hidden />
              <span>{categoryLabel}</span>
            </span>
            {choices.length ? (
              phone ? (
                <button type="button" className={ui.modelOption} aria-label="模型选择" onClick={() => setPanel('model')}>
                  <span>{activeWorkflow && workflowTitle(activeWorkflow)}</span><ChevronDown size={16} />
                </button>
              ) : (
                <select className={ui.modelSelect} aria-label="模型选择" value={currentFamily?.key ?? ''}
                  onChange={event => {
                    const family = categoryFamilies.find(f => f.key === event.target.value);
                    if (family) chooseFamily(family);
                  }}>
                  {choices.map(({ family, name, spec }) => (
                    <option key={family.key} value={family.key}>{name}{spec ? ` · ${spec}` : ''}</option>
                  ))}
                </select>
              )
            ) : <span className={`muted small ${ui.emptyWorkflow}`}>请先到设置启用工作流</span>}
            {(activeVersions.length > 1 || (isAdmin && activeVersions.length > 0)) && (
              <select className={ui.versionSelect} aria-label="切换工作流版本" value={workflowId} onChange={event => {
                const version = activeVersions.find(wf => wf.id === event.target.value);
                if (version) chooseWorkflow(version);
              }}>
                {activeVersions.map(wf => <option key={wf.id} value={wf.id}>v{wf.workflow_version}{wf.active ? ' · 当前' : ''}</option>)}
              </select>
            )}
            {activeWorkflow && (
              <InfoTip label="当前工作流说明" text={<>
                <span className={styles.tipLine}><b>{workflowTitle(activeWorkflow)}</b>（v{activeWorkflow.workflow_version}）</span>
                {subtitle && <span className={styles.tipLine}>{subtitle}</span>}
                <span className={styles.tipLine}>标识 {activeWorkflow.workflow_key}</span>
              </>} />
            )}
            <button type="button" className={ui.presets} aria-expanded={panel === 'presets'} disabled={!manifest}
              onClick={() => setPanel(panel === 'presets' ? null : 'presets')}>
              <Bookmark size={15} aria-hidden />预设{workflowPresets.length > 0 && ` (${workflowPresets.length})`}
            </button>
          </div>
          {activeWorkflow && <small className={ui.description} title={subtitle}>
            {specBadgeText(manifest ?? activeWorkflow.manifest) && `推荐 ${specBadgeText(manifest ?? activeWorkflow.manifest)} · `}
            {(workflowUsage({ workflow_key: activeWorkflow.workflow_key }) || subtitle).split('。')[0]}
          </small>}
        </div>
      </div>
      {workflowUnpublished && (
        <div className={styles.railAlert}>
          <span className="small">此工作流尚未发布，可编辑草稿，启用后即可提交。</span>
          {onOpenWorkflows && (
            <button type="button" className="button secondary small" onClick={onOpenWorkflows}>
              去启用工作流
            </button>
          )}
        </div>
      )}
      {accountNotice && summary.needsAllocationAccount && (
        <div className={styles.warmBanner} data-tone="attention">
          <span>Google 账号「{summary.needsAllocationAccount.alias}」已连接，开启算力分配即可开始 Colab 创作。</span>
          {onQuickEnableAccount && (
            <button type="button" className="button secondary small" onClick={() => onQuickEnableAccount(summary.needsAllocationAccount!)}>
              立即启用账号
            </button>
          )}
        </div>
      )}

      {accountNotice && !summary.needsAllocationAccount && (
        <div className={styles.warmBanner} data-tone="attention">
          <span>
            {summary.needsDriveAccount
              ? (isAdmin
                ? `账号「${summary.needsDriveAccount.alias}」还差 Google Drive 授权，完成后才能用 Colab 创作。`
                : `已分配账号「${summary.needsDriveAccount.alias}」尚缺 Google Drive 授权，请联系超级管理员处理。`)
              : (isAdmin
                ? '尚未连接可用的 Google Colab 账号。授权后将自动切回真实 Colab GPU。'
                : '尚未分配可用的 Google Colab 算力账号，请联系超级管理员分配算力资源。')}
          </span>
          {isAdmin && onOpenSettings && (
            <button type="button" className="button secondary small" onClick={onOpenSettings}>前往连接 Google 账号</button>
          )}
        </div>
      )}

      {mismatch && unmatched && <div className={styles.warmBanner} data-tone="attention">
        <span>共享热机 {sharedGpu(unmatched)} · {mismatch}，不支持当前选择。</span>
      </div>}
      {(sharedError || missingPin) && <div className={styles.warmBanner} data-tone="attention">
        <span>{sharedError || '所选机器已不可用'}，请更换机器或工作流。</span>
        <button type="button" className="button secondary small" onClick={() => onRuntimeChoiceChange({ ...runtimeChoice, instanceId: null })}>解除锁定</button>
      </div>}
      {!workflowUnpublished && shared && <div className={styles.warmBanner} data-tone={instanceReusable(shared) ? 'warm' : 'busy'}>
        <span>共享热机 {sharedGpu(shared)} · {keepaliveLabel(shared)} · 兼容 · {sharedState(shared)}
          {warmed && ' · 已预热当前工作流'}
          {!instanceReusable(shared) && `（前方排队 ${shared.queue_depth || 0} 个任务）`}
          {runtimeChoice.instanceId ? ' · 已锁定' : !canAutoReuse(shared) ? ' · 可手动锁定'
            : !instanceReusable(shared) ? warmed ? ' · 自动排队接力，免冷启动' : ' · 自动排队接力'
            : warmed ? ' · 自动秒复用' : ' · 自动优先复用'}
        </span>
        <button type="button" className="button secondary small" onClick={() => onRuntimeChoiceChange({
          ...runtimeChoice, instanceId: runtimeChoice.instanceId ? null : instanceIdentity(shared),
          accountId: runtimeChoice.instanceId ? null : shared.account_id || null, queueMode: 'queue',
        })}>{runtimeChoice.instanceId ? '解除锁定' : '锁定此热机'}</button>
      </div>}

      {!shared && !bannerBlocked && !latestFailedJob && !activeLeadJob && runtime === 'colab' && warmInstance && (
        <div className={styles.warmBanner} data-tone="warm">
          <span>
            <Cpu size={15} strokeWidth={1.8} aria-hidden />
            Colab 热机在线（{shortGpuName(warmInstance)} · {
              (warmInstance.account_id && accounts.find((a) => a.account_id === warmInstance.account_id)?.alias)
              || warmInstance.account_alias_snapshot
              || '已连接'
            }）— 现在生成可直接免冷启动复用
          </span>
          <button
            type="button"
            className={`button small ${runtimeChoice.instanceId === instanceIdentity(warmInstance) ? 'retained' : 'secondary'}`}
            onClick={() => {
              const warmId = instanceIdentity(warmInstance);
              const pinned = runtimeChoice.instanceId === warmId;
              onRuntimeChoiceChange({
                ...runtimeChoice,
                accountId: warmInstance.account_id || runtimeChoice.accountId,
                instanceId: pinned ? null : warmId,
              });
            }}
          >
            {runtimeChoice.instanceId === instanceIdentity(warmInstance) ? '已锁定此热机' : '优先复用此热机'}
          </button>
        </div>
      )}

      {!bannerBlocked && !latestFailedJob && activeLeadJob ? (
        <div className={styles.createJobNotice} data-tone="active" role="status">
          <span className={styles.createJobNoticeText}>
            <span className="pill solid">{activeJobs.length} 个运行中</span>
            <span>
              {activeLeadJob?.awaiting_prep
                ? '等待共享缓存准备完成'
                : String(activeLeadJob?.state || '').toLowerCase() === 'waiting_for_capacity' && activeLeadJob?.queue_message
                  ? activeLeadJob.queue_message
                  : activeLeadJob?.stage
                    ? jobStageLabel(activeLeadJob.stage)
                    : '正在排队或恢复运行时…'}
              {activeLeadPct !== null ? ` · ${activeLeadPct}%` : ''}
            </span>
          </span>
          <Pipeline job={activeLeadJob} />
          <span className={styles.createJobNoticeActions}>
            {activeLeadJob && onOpenJobDetail && (
              <button type="button" className="button secondary small" onClick={() => onOpenJobDetail(activeLeadJob)}>实时日志</button>
            )}
            {activeLeadJob && onCancelJob && (
              <JobCancelButton key={activeLeadJob.id} job={activeLeadJob} onCancel={onCancelJob} />
            )}
            {onOpenJobs && (
              <button type="button" className="button secondary small" onClick={onOpenJobs}>任务进度</button>
            )}
            {onOpenGallery && (
              <button type="button" className="button secondary small" onClick={onOpenGallery}>查看作品</button>
            )}
          </span>
        </div>
      ) : !bannerBlocked && latestFailedJob ? (
        <div className={styles.createJobNotice} data-tone="failed" role="alert">
          <span className={styles.createJobNoticeText}>
            <span className="pill danger">最近任务失败</span>
            <span>{errorSummary(latestFailedJob.error_message || latestFailedJob.error || '最近任务执行失败')}</span>
          </span>
          <span className={styles.createJobNoticeActions}>
            {onOpenJobDetail && (
              <button type="button" className="button secondary small" onClick={() => onOpenJobDetail(latestFailedJob)}>实时日志</button>
            )}
            {onRetryJob && (
              <button type="button" className="button secondary small" onClick={() => onRetryJob(latestFailedJob.id)}>
                <RotateCcw size={13} aria-hidden />{latestFailedJob.error_code === 'gpu_timeout' ? '调参重试' : '重新生成'}
              </button>
            )}
          </span>
        </div>
      ) : null}

      <div className={ui.columns}>
        {music ? manifest && <MusicCreatePanel key={`music:${projectId}:${workflowId}`}
          drafts={musicDrafts} draftKey={JSON.stringify([projectId, workflowId])}
          manifest={manifest} params={params} onChange={setParams} quantity={quantity} recent={recentStrip}
          sidebar={!phone && side !== 'parameters' ? <aside className={ui.sidebar} data-panel={side}>
            <div className={ui.line}><h2>{panelTitles[side]}</h2>
              <button className={ui.expand} type="button" onClick={closePanel}>返回歌曲参数<ChevronRight size={15} /></button>
            </div>
            <div className={ui.sideContent}>{panels[side]}</div>
          </aside> : undefined} /> : <section className={ui.editor}>
          {manifest && split.assets.length > 0 && (
            <div ref={mediaRef} className={ui.media} tabIndex={-1} data-invalid={Boolean(attempted && missingAssetNotice)}>
              {missingAssetNotice && <small role={attempted ? 'alert' : 'status'}>{missingAssetNotice}</small>}
              <VisualAssetSlots key={`assets:${workflowId}`}
                entries={split.assets}
                values={params}
                assets={gallery}
                uploadProgress={uploadProgress}
                onPatchParams={patchAssets}
                onFitFrame={hasSize ? fitFrame : undefined}
                onUpload={safeUpload}
                onInsertPromptTag={insertPromptTag}
                onManageAssets={onOpenAssets}
              />
            </div>
          )}
          {manifest && split.assets.length === 0 && supportsReferences(manifest) && (
            <div className={ui.media}>
              <ReferencePicker
                manifest={manifest}
                assets={gallery}
                selected={selectedAssets}
                onChange={setSelectedAssets}
                onUpload={async (file) => { await onUpload(file); }}
                onManageAssets={onOpenAssets}
              />
            </div>
          )}
          <div className={ui.line}>
            <h2><Pencil size={16} aria-hidden />提示词</h2>
            {promptTools}
            <button type="button" className={ui.expand} onClick={() => setPanel('prompt')}>
              <Expand size={15} aria-hidden />展开编辑
            </button>
          </div>
          {promptEditor(false)}
          {recentStrip}
        </section>}
        {phone ? (
          <div className={ui.shortcuts}>
            {!music && (hasSize || split.options.length + split.advanced.length > 0) && (
              <button type="button" onClick={() => setPanel('parameters')}>
                <SlidersHorizontal size={17} aria-hidden />生成参数
                <small>{settingsSummary || `${split.advanced.length} 项高级参数`}</small><ChevronRight size={16} />
              </button>
            )}
            <button type="button" data-warn={Boolean(runtimeError || colabBlocked)} onClick={() => setPanel('runtime')}>
              <Cpu size={17} aria-hidden />机器分配与运行设置
              <small>{runtimeError || (shared ? summaryLine : runtime === 'mock' ? '离线模拟 · 不扣 CU' : `${activeAccountAlias} · ${workflowGpu} · 限时 ${maxRuntime}m`)}</small>
              <ChevronRight size={16} />
            </button>
          </div>
        ) : !music && (
          <aside className={ui.sidebar} data-panel={side}>
            <div className={ui.line}>
              <h2>{side === 'runtime' ? <Cpu size={17} /> : side === 'presets' ? <Bookmark size={17} /> : <SlidersHorizontal size={17} />}{panelTitles[side]}</h2>
              {side !== 'parameters' && <button type="button" className={ui.expand} onClick={closePanel}>返回生成参数<ChevronRight size={15} /></button>}
            </div>
            <div className={ui.sideContent} key={side}>
              {Object.entries(panels).map(([key, body]) => key !== 'model' &&
                <div key={key} hidden={side !== key}>{body}</div>)}
            </div>
          </aside>
        )}
      </div>

      {panel && (phone || panel === 'prompt') && (
        <CreationSheet title={panelTitles[panel]} editor={panel === 'prompt'} onDone={closePanel}
          onBack={panel === 'advanced' ? () => setPanel('parameters') : undefined}>
          {panel === 'prompt' ? (
            <>
              {multiRef && <div className={styles.optionChips}>
                {refSlots.map(({ key }, i) => params[key] ? (
                  <button className={styles.optionChip} type="button" key={key}
                    onMouseDown={event => event.preventDefault()}
                    onClick={() => insertPromptTag(`<Picture ${i + 1}>`)}>@图{i + 1}</button>
                ) : null)}
              </div>}
              {promptEditor(true)}
              {promptTools}
            </>
          ) : panels[panel]}
        </CreationSheet>
      )}

      {timeoutRisk && (
        <div className={styles.timeoutBanner} role="status">
          <span className="small">{timeoutRisk}</span>
          {maxRuntime < runtimeCap && (
            <button
              type="button"
              className="button secondary small"
              onClick={() => setMaxRuntime(runtimeCap)}
            >
              调高至 {runtimeCap} 分钟
            </button>
          )}
        </div>
      )}
      {activeUserJobs.length > 0 && (
        <div className={styles.queueModeRow} role="group" aria-label="排队与开新机策略">
          <span className="muted small">已有 {activeUserJobs.length} 个任务在跑：</span>
          <div className={styles.optionChips}>
            <button
              type="button"
              className={styles.optionChip}
              data-active={effectiveQueueMode === 'queue'}
              aria-pressed={effectiveQueueMode === 'queue'}
              onClick={() => onRuntimeChoiceChange({ ...runtimeChoice, queueMode: 'queue' })}
            >
              {runtime === 'colab' ? `按 ${workflowGpu} 排队接力` : '串行排队等待'}
            </button>
            <button
              type="button"
              className={styles.optionChip}
              data-active={effectiveQueueMode === 'new_instance'}
              aria-pressed={effectiveQueueMode === 'new_instance'}
              onClick={() => onRuntimeChoiceChange({ ...runtimeChoice, queueMode: 'new_instance', instanceId: null })}
            >
              新开机器并行跑
            </button>
          </div>
        </div>
      )}
      {error && <p className="status error small" role="alert">{error}</p>}
      <div className={ui.dock}>
        {category === 'video' && batchCount >= 3 && <small>共 {batchCount} 条视频，{minutes ? `串行生成预计约 ${minutes * batchCount} 分钟，另需排队时间。` : '串行生成用时较长，请预留排队和生成时间。'}</small>}
        {runtimeError && <button type="button" className={ui.warning} onClick={() => setPanel('runtime')}>{runtimeError} · 调整限时</button>}
        {colabBlocked && accountNotice && onOpenSettings && <button type="button" className={ui.warning} onClick={onOpenSettings}>请先设置算力账号</button>}
        <div className={ui.actions}>
          {phone ? quantity : (
            <>
              <button type="button" className={ui.runtime} onClick={() => setPanel(panel === 'runtime' ? null : 'runtime')}
                aria-expanded={panel === 'runtime'}>
                <Cpu size={18} aria-hidden />
                <span><strong>机器分配与运行设置</strong><small>{summaryLine}{runtime === 'colab' && ` · 限时 ${maxRuntime}m`}</small></span>
                <ChevronDown size={15} aria-hidden />
              </button>
              {runtime === 'mock' && summary.usableAccounts.length > 0 && (
                <button type="button" className={styles.linkButton} onClick={() => setRuntime('colab')}>改用 Colab</button>
              )}
              <small className={ui.summary}>{settingsSummary}</small>
            </>
          )}
          <button type="button" className={`button ${ui.generate}`} onClick={submit} disabled={disabled}>
            <Sparkles size={18} strokeWidth={1.8} aria-hidden />
            {loading === 'submit' ? '正在提交…' : category === 'audio'
              ? batchCount === 1 ? '立即生成歌曲' : `立即生成 ${batchCount} 首歌曲`
              : activeUserJobs.length > 0 ? queueLabel
              : <>立即生成 {batchCount} {category === 'video' ? '条视频' : '张图片'}</>}
          </button>
        </div>
      </div>
    </div>
  );
}
