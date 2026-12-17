import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ChevronDown, HardDrive, Search } from 'lucide-react';
import { apiFetch, type GpuWorkflow } from '../lib/gpu-api';
import type { GpuAccount } from '../components/AccountDirectory';
import { ComfyImportWizard } from '../components/ComfyImportWizard';
import { LoraResources } from '../components/VideoLoras';
import { Pager } from '../components/ui';
import { WorkflowActivationPanel } from '../components/WorkflowActivation';
import { WorkflowCachePanel } from '../components/WorkflowCachePanel';
import { WorkflowGraphPreview, type WorkflowGraphPreviewData } from '../components/WorkflowGraphPreview';
import { isActiveSmokeState, readActivationWatch, writeActivationWatch, type ActivationWatch } from '../lib/activation-resume';
import { workflowCategory, specBadgeText, workflowSearchText, workflowTitle, workflowUsage } from '../lib/workflow-copy';
import styles from '../gpu.module.css';
import { workflowState } from '../lib/ui-helpers';

const GROUPS_PER_PAGE = 6;
const VERSIONS_SHOWN = 4;

const cmp = (a: GpuWorkflow, b: GpuWorkflow) =>
  String(b.workflow_version).localeCompare(String(a.workflow_version), undefined, { numeric: true });

async function fetchWorkflowGraphPreview(workflow: Pick<GpuWorkflow, 'workflow_key' | 'workflow_version' | 'state'>): Promise<WorkflowGraphPreviewData> {
  const query = new URLSearchParams({ version: String(workflow.workflow_version) });
  if (workflow.state !== 'published') query.set('draft', 'true');
  return apiFetch<WorkflowGraphPreviewData>(`/api/gpu/workflows/${encodeURIComponent(workflow.workflow_key)}/preview?${query}`);
}

export function WorkflowsPanel({
  workflows, projectId = '', projectTitle = '', accounts = [], readOnly = false, onCreateWorkflow, onImport, onValidate, onPublish, onRollback, onDeactivate, onActivated, onOpenJob, onUseProject,
}: {
  workflows: GpuWorkflow[];
  projectId?: string;
  projectTitle?: string;
  accounts?: GpuAccount[];
  readOnly?: boolean;
  onCreateWorkflow?: (workflow: GpuWorkflow) => void;
  onImport: (bundle: string) => void;
  onValidate: (workflow: GpuWorkflow) => void;
  onPublish: (workflow: GpuWorkflow) => void;
  onRollback: (workflow: GpuWorkflow) => void;
  onDeactivate?: (workflow: GpuWorkflow) => void;
  onActivated: () => void;
  onOpenJob?: (jobId: string, projectId?: string) => void;
  onUseProject?: (projectId: string) => void;
}) {
  // Keep both panels mounted once opened so changing tabs preserves the importer and upload progress.
  const [resources, setResources] = useState(false);
  const [visitedResources, setVisitedResources] = useState(false);
  const [importMode, setImportMode] = useState<'comfy' | 'bundle'>('comfy');
  const [text, setText] = useState('');
  const [query, setQuery] = useState('');
  const [page, setPage] = useState(0);
  const [activating, setActivating] = useState<string | null>(null);
  const [cacheInspecting, setCacheInspecting] = useState<string | null>(null);
  const [previewing, setPreviewing] = useState<GpuWorkflow | null>(null);
  const [openKeys, setOpenKeys] = useState<Set<string>>(new Set());
  const [showAll, setShowAll] = useState<Set<string>>(new Set());
  const [focusKey, setFocusKey] = useState<string | null>(null);
  const [watch, setWatch] = useState<Record<string, ActivationWatch>>(() => readActivationWatch());
  const fileRef = useRef<HTMLInputElement>(null);
  const rememberWatch = useCallback((workflowId: string, next: ActivationWatch | null) => {
    setWatch((current) => {
      const copy = { ...current };
      if (!next) delete copy[workflowId];
      else copy[workflowId] = next;
      writeActivationWatch(copy);
      return copy;
    });
  }, []);

  // 同一个 workflow_key（同一个模型流程）的所有版本收成一组，最新版本排最前
  const groups = useMemo(() => {
    const map = new Map<string, { key: string; modelId: string; items: GpuWorkflow[] }>();
    workflows.forEach((wf) => {
      const g = map.get(wf.workflow_key) || { key: wf.workflow_key, modelId: wf.model_id, items: [] };
      g.items.push(wf);
      map.set(wf.workflow_key, g);
    });
    const list = [...map.values()];
    list.forEach((g) => g.items.sort(cmp));
    return list.sort((a, b) => a.key.localeCompare(b.key));
  }, [workflows]);

  const q = query.trim().toLowerCase();
  const visible = groups.filter((g) => !q || g.items.some((item) => workflowSearchText(item).toLowerCase().includes(q)) || `${g.key} ${g.modelId}`.toLowerCase().includes(q));
  const pages = Math.max(1, Math.ceil(visible.length / GROUPS_PER_PAGE));
  const safePage = Math.min(page, pages - 1);
  const slice = visible.slice(safePage * GROUPS_PER_PAGE, (safePage + 1) * GROUPS_PER_PAGE);

  useEffect(() => {
    if (!focusKey) return;
    const idx = groups.findIndex((g) => g.key === focusKey);
    if (idx >= 0) {
      setPage(Math.floor(idx / GROUPS_PER_PAGE));
      setFocusKey(null);
    }
  }, [focusKey, groups]);

  const toggle = (set: Set<string>, setter: (s: Set<string>) => void, key: string) => {
    const next = new Set(set);
    if (next.has(key)) next.delete(key); else next.add(key);
    setter(next);
  };

  return (
    <div className={styles.stack}>
      <div className={styles.importModeTabs}>
        <button className="button secondary small" type="button" aria-pressed={!resources} onClick={() => setResources(false)}>模型工作流</button>
        <button className="button secondary small" type="button" aria-pressed={resources} onClick={() => { setVisitedResources(true); setResources(true); }}>LoRA 资源</button>
      </div>
      {visitedResources && <div hidden={!resources}><LoraResources isAdmin={!readOnly} /></div>}
      <div className={styles.stack} hidden={resources} data-activating={Boolean(activating) || undefined}>
      {!readOnly && (
      <details className="foldable">
        <summary>导入新工作流（ComfyUI 一键导入 / 高级 JSON）</summary>
        <div className="foldContent">
          <div className={styles.importModeTabs} role="tablist" aria-label="导入方式">
            <button
              type="button"
              role="tab"
              aria-selected={importMode === 'comfy'}
              className="button secondary small"
              onClick={() => setImportMode('comfy')}
            >
              ComfyUI API JSON 一键导入（推荐）
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={importMode === 'bundle'}
              className="button secondary small"
              onClick={() => setImportMode('bundle')}
            >
              高级 Studio Bundle JSON
            </button>
          </div>

          {importMode === 'comfy' ? (
            <ComfyImportWizard
              onImported={(wf) => {
                setQuery('');
                setFocusKey(wf.workflow_key);
                setOpenKeys((curr) => new Set(curr).add(wf.workflow_key));
                setActivating(wf.id);
                onActivated();
              }}
            />
          ) : (
            <div className={styles.stack}>
              <p className="muted small">粘贴或选择完整 Studio Bundle JSON（含 manifest、api_graph、object_info）。导入后只是草稿，需要校验、发布后才能使用。</p>
              <textarea className={styles.code} placeholder="在这里粘贴工作流 JSON" value={text} onChange={(e) => setText(e.target.value)} />
              <div className="actions">
                <button className="button secondary small" type="button" onClick={() => fileRef.current?.click()}>选择 JSON 文件</button>
                <input ref={fileRef} hidden type="file" accept="application/json,.json" onChange={async (e) => {
                  const file = e.target.files?.[0];
                  if (file) setText(await file.text());
                  e.target.value = '';
                }} />
                <button className="button small" type="button" disabled={!text.trim()} onClick={() => onImport(text)}>导入为草稿</button>
              </div>
            </div>
          )}
        </div>
      </details>
      )}

      <label className={styles.searchBox}>
        <Search size={17} strokeWidth={1.6} aria-hidden />
        <input aria-label="搜索工作流" placeholder="搜索工作流名称" value={query} onChange={(e) => { setQuery(e.target.value); setPage(0); }} />
      </label>

      {slice.length ? (
        <div className={styles.list}>
          {slice.map((g) => {
            const current = g.items.find((i) => i.active);
            const publishedVersion = current?.state === 'published' ? current : g.items.find(i => i.state === 'published');
            const sample = publishedVersion || g.items[0];
            const gpu = specBadgeText(sample.manifest);
            const modality = g.key === 'demo-mock' ? '模拟' : workflowCategory(sample) === 'audio' ? '音乐' : workflowCategory(sample) === 'video' ? '视频' : '图片';
            const isOpen = openKeys.has(g.key);
            const all = showAll.has(g.key);
            const shown = all ? g.items : g.items.slice(0, VERSIONS_SHOWN);
            const activeWatch = g.items.map((item) => watch[item.id]).find((item) => isActiveSmokeState(item?.state));
            return (
              <article className={styles.wfGroup} key={g.key} data-open={isOpen}>
                <div className={styles.workflowHeading}>
                  <button type="button" className={styles.wfGroupHead} aria-expanded={isOpen} onClick={() => toggle(openKeys, setOpenKeys, g.key)}>
                    <span>
                      <span className={styles.versionName}>
                        <strong>{workflowTitle(sample)}</strong>
                        <span className="pill">{modality}</span>
                        {gpu && <span className="pill">推荐 {gpu}</span>}
                      </span>
                      <small className="muted">{workflowUsage(sample)}</small>
                      <small className="muted">{g.key} · {g.items.length} 个版本</small>
                    </span>
                    {current ? <span className="pill">当前 v{current.workflow_version}</span> : g.items.some((item) => item.state === 'published') ? <span className="pill">未设为当前</span> : <span className="pill">未启用</span>}
                    <ChevronDown size={16} strokeWidth={1.6} aria-hidden className={styles.chev} />
                  </button>
                  {publishedVersion && onCreateWorkflow && <button type="button" className="button secondary small"
                    onClick={() => onCreateWorkflow(publishedVersion)}>去创作 →</button>}
                </div>
                {!readOnly && activeWatch && activating !== activeWatch.workflowId ? (
                  <p className={styles.workflowHint}>
                    首次试跑验证仍在进行（最长 {activeWatch.maxRuntimeMinutes ?? '以服务端为准'} 分钟）。收起后点「查看启用进度」即可继续看，不会重新提交。
                    <button className="button ghost small" type="button" onClick={() => { setOpenKeys((curr) => new Set(curr).add(g.key)); setActivating(activeWatch.workflowId); }}>查看启用进度</button>
                  </p>
                ) : null}
                {isOpen && (
                  <div className={styles.versionList}>
                    {shown.map((wf) => {
                      const published = wf.state === 'published';
                      return (
                        <Fragment key={wf.id}>
                        <div className={styles.versionItem}>
                          <span className={styles.versionName}>
                            <strong>v{wf.workflow_version}</strong>
                            <span className="pill" data-state={wf.active ? 'active' : wf.state}>{workflowState(wf.state, wf.active)}</span>
                          </span>
                          <div className={styles.versionActions}>
                            {published && onCreateWorkflow && wf !== publishedVersion &&
                              <button type="button" className="button secondary small" onClick={() => onCreateWorkflow(wf)}>去创作 →</button>}
                            <button className="button secondary small" type="button" onClick={() => setPreviewing(wf)}>离线预览</button>
                            {published && !readOnly && (
                              <button
                                className="button secondary small"
                                type="button"
                                onClick={() => setCacheInspecting(cacheInspecting === wf.id ? null : wf.id)}
                              >
                                <HardDrive size={13} aria-hidden />
                                {cacheInspecting === wf.id ? '收起缓存' : 'Drive 缓存'}
                              </button>
                            )}
                            {!readOnly && !published && (
                              <button className="button small" type="button" onClick={() => setActivating(activating === wf.id ? null : wf.id)}>
                                {activating === wf.id ? '收起启用向导' : isActiveSmokeState(watch[wf.id]?.state) ? '查看启用进度' : '一键启用'}
                              </button>
                            )}
                            {!readOnly && !published && <details className={styles.inlineFold}>
                              <summary>更多 ▾</summary>
                              <button className="button secondary small" type="button" onClick={() => onValidate(wf)}>校验</button>
                              <button className="button ghost small" type="button" onClick={() => onPublish(wf)} title="发布不会跳过首次试跑验证和模型启用检查">发布</button>
                            </details>}
                            {!readOnly && published && wf.active && onDeactivate ? <button className="button secondary small" type="button" title="不再作为默认版本。已经在跑的任务会继续完成。" onClick={() => onDeactivate(wf)}>停用</button> : null}
                            {!readOnly && published && !wf.active && <button className="button secondary small" type="button" onClick={() => onRollback(wf)}>设为当前</button>}
                          </div>
                        </div>
                        {published && readOnly && <WorkflowCachePanel compact workflow={wf} projectId={projectId} accounts={accounts} onOpenJob={onOpenJob} />}
                        {cacheInspecting === wf.id && (
                          <div className={styles.versionDetail}>
                            <WorkflowCachePanel
                              workflow={wf}
                              projectId={projectId}
                              accounts={accounts}
                              onOpenJob={onOpenJob}
                              onClose={() => setCacheInspecting(null)}
                            />
                          </div>
                        )}
                        {!readOnly && activating === wf.id && (
                          <div className={styles.versionDetail}>
                            <WorkflowActivationPanel
                              workflow={wf}
                              projectId={projectId}
                              projectTitle={projectTitle}
                              onClose={() => setActivating(null)}
                              onDone={onActivated}
                              onPreview={() => setPreviewing(wf)}
                              onOpenJob={onOpenJob}
                              onUseProject={onUseProject}
                              onWatch={(next) => rememberWatch(wf.id, next)}
                            />
                          </div>
                        )}
                        {!readOnly && !published && activating !== wf.id && (wf.manifest?.parameters && Object.values(wf.manifest.parameters).some((parameter) => parameter && typeof parameter === 'object' && (parameter as { type?: string }).type === 'image')) ? (
                          <p className={styles.workflowHint}>启用前要在向导里上传必填图片。直接发布不会跳过首次试跑验证，模型未启用时会被拒绝。</p>
                        ) : null}
                        </Fragment>
                      );
                    })}
                    {g.items.length > VERSIONS_SHOWN && (
                      <button type="button" className="button ghost small" onClick={() => toggle(showAll, setShowAll, g.key)}>
                        {all ? '收起旧版本' : `显示全部 ${g.items.length} 个版本`}
                      </button>
                    )}
                  </div>
                )}
              </article>
            );
          })}
        </div>
      ) : (
        <div className="empty"><strong>{workflows.length ? '没有匹配的工作流' : '还没有工作流'}</strong></div>
      )}

      <Pager page={safePage} pages={pages} onChange={setPage} />
      </div>
      {previewing && <WorkflowGraphPreview workflow={previewing} loadPreview={() => fetchWorkflowGraphPreview(previewing)} onClose={() => setPreviewing(null)} />}
    </div>
  );
}
