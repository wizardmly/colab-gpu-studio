import { formatBytes } from '../lib/ui-helpers';
import { useRef, useState } from 'react';
import { Check, FileUp, Link2, Plus, RefreshCw, Sparkles, Trash2 } from 'lucide-react';
import {
  analyzeComfyWorkflow,
  apiMessage,
  importComfyWorkflow,
  resolveHfWeight,
  type ComfyAnalysisResult,
  type ComfyAnalyzedParameter,
  type ComfyAnalyzedWeight,
  type ComfyCustomNodeEntry,
  type GpuModel,
  type GpuWorkflow,
} from '../lib/gpu-api';
import styles from '../gpu.module.css';

interface WeightRow extends ComfyAnalyzedWeight {
  _id: string;
  resolving?: boolean;
  resolveError?: string;
}

interface CustomNodeRow extends ComfyCustomNodeEntry {
  _id: string;
}

const GPU_PRESETS = [
  { id: 'T4:SHAPE_STANDARD', label: 'T4 标准 (16GB VRAM)', accelerator: 'T4', shape: 'SHAPE_STANDARD' },
  { id: 'T4:SHAPE_HIGHMEM', label: 'T4 大内存 (HIGHMEM)', accelerator: 'T4', shape: 'SHAPE_HIGHMEM' },
  { id: 'L4:SHAPE_STANDARD', label: 'L4 标准 (24GB VRAM)', accelerator: 'L4', shape: 'SHAPE_STANDARD' },
  { id: 'A100:SHAPE_STANDARD', label: 'A100 标准 (40GB VRAM)', accelerator: 'A100', shape: 'SHAPE_STANDARD' },
];

const SHA256_RE = /^[0-9a-fA-F]{64}$/;
const COMMIT_RE = /^[0-9a-fA-F]{40}$/;

let rowSeq = 0;
const nextId = (prefix: string) => `${prefix}-${++rowSeq}`;

function emptyWeightRow(): WeightRow {
  return {
    _id: nextId('w'),
    target: 'checkpoints/model.safetensors',
    filename: 'model.safetensors',
    folder: 'checkpoints',
    source: 'huggingface',
    repo_id: '',
    revision: '',
    sha256: '',
    size: null,
    url: '',
  };
}

function isWeightReady(row: WeightRow): boolean {
  if (!row.target.trim() || !SHA256_RE.test(row.sha256.trim())) return false;
  if (row.source === 'drive') {
    return Boolean(row.drive_file_id?.trim() && Number(row.size) > 0);
  }
  return Boolean(row.repo_id.trim() && row.filename.trim() && COMMIT_RE.test(row.revision.trim()));
}

export function ComfyImportWizard({
  onImported,
}: {
  onImported: (workflow: GpuWorkflow, model?: GpuModel) => void;
}) {
  const [rawText, setRawText] = useState('');
  const [analyzing, setAnalyzing] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');
  const [analysis, setAnalysis] = useState<ComfyAnalysisResult | null>(null);

  const [title, setTitle] = useState('');
  const [workflowKey, setWorkflowKey] = useState('');
  const [version, setVersion] = useState('1.0.0');
  const [description, setDescription] = useState('');
  const [modality, setModality] = useState<'image' | 'video' | 'audio'>('image');
  const [gpuPreset, setGpuPreset] = useState('L4:SHAPE_STANDARD');
  const [maxRuntime, setMaxRuntime] = useState(30);
  const [license, setLicense] = useState('other');
  const [sourceUrl, setSourceUrl] = useState('');
  const [comfyCommit, setComfyCommit] = useState('');
  const [batch, setBatch] = useState<{ done: number; total: number } | null>(null);
  const [weights, setWeights] = useState<WeightRow[]>([]);
  const [parameters, setParameters] = useState<ComfyAnalyzedParameter[]>([]);
  const [customNodes, setCustomNodes] = useState<CustomNodeRow[]>([]);
  const fileRef = useRef<HTMLInputElement>(null);

  async function runAnalyze(sourceText: string) {
    const trimmed = sourceText.trim();
    if (!trimmed) {
      setError('请先粘贴或选择 ComfyUI API 格式 JSON 文件');
      return;
    }
    setAnalyzing(true);
    setError('');
    setSuccess('');
    try {
      const result = await analyzeComfyWorkflow(trimmed);
      setAnalysis(result);
      setTitle(result.suggested_title || result.suggested_key);
      setWorkflowKey(result.suggested_key);
      setVersion('1.0.0');
      setDescription('');
      setModality(result.modality || 'image');
      const presetKey = `${result.default_gpu?.accelerator || 'T4'}:${result.default_gpu?.shape || 'SHAPE_STANDARD'}`;
      setGpuPreset(GPU_PRESETS.some((p) => p.id === presetKey) ? presetKey : 'T4:SHAPE_STANDARD');
      setMaxRuntime(result.modality === 'image' ? 30 : 60);
      setLicense('other');
      setSourceUrl('');
      setComfyCommit(result.comfyui_commit);
      const nextWeights: WeightRow[] = result.weights.length
        ? result.weights.map((item) => ({ ...item, _id: nextId('w'), url: '' }))
        : [emptyWeightRow()];
      setWeights(nextWeights);
      setParameters(result.parameters);
      setCustomNodes([]);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setAnalyzing(false);
    }
  }

  function updateWeight(id: string, patch: Partial<WeightRow>) {
    setWeights((curr) => curr.map((row) => (row._id === id ? { ...row, ...patch } : row)));
  }

  async function handleResolveHf(row: WeightRow) {
    const queryUrl = (row.url || '').trim();
    if (!queryUrl && !(row.repo_id.trim() && row.filename.trim())) {
      updateWeight(row._id, { resolveError: '请先粘贴 Hugging Face 文件链接（blob 或 resolve 链接）' });
      return;
    }
    updateWeight(row._id, { resolving: true, resolveError: '' });
    try {
      const resolved = await resolveHfWeight(
        queryUrl
          ? { url: queryUrl }
          : { repo_id: row.repo_id.trim(), filename: row.filename.trim(), revision: row.revision.trim() || undefined },
      );
      updateWeight(row._id, {
        resolving: false,
        resolveError: '',
        source: 'huggingface',
        repo_id: resolved.repo_id,
        filename: resolved.filename,
        revision: resolved.revision,
        sha256: resolved.sha256,
        size: resolved.size,
        license: resolved.license,
        source_url: resolved.source_url,
      });
      if ((!license || license === 'other') && resolved.license && resolved.license !== 'other') {
        setLicense(current => !current || current === 'other' ? resolved.license! : current);
      }
      if (!sourceUrl && resolved.source_url) {
        setSourceUrl(current => current || resolved.source_url!);
      }
    } catch (cause) {
      updateWeight(row._id, { resolving: false, resolveError: apiMessage(cause) });
    }
  }

  const pendingUrls = weights.filter(row => row.source !== 'drive' && row.url?.trim() && !isWeightReady(row));
  const resolving = !!batch || weights.some(row => row.resolving);
  async function resolveAll() {
    if (resolving || !pendingUrls.length) return;
    setBatch({ done: 0, total: pendingUrls.length });
    try {
      for (const [index, row] of pendingUrls.entries()) {
        await handleResolveHf(row);
        setBatch({ done: index + 1, total: pendingUrls.length });
      }
    } finally {
      setBatch(null);
    }
  }

  async function handleImport() {
    if (!analysis || submitting || resolving) return;
    setSubmitting(true);
    setError('');
    setSuccess('');
    const preset = GPU_PRESETS.find((p) => p.id === gpuPreset) || GPU_PRESETS[0];
    try {
      const payload = {
        api_graph: analysis.api_graph,
        workflow_key: workflowKey.trim(),
        title: title.trim() || workflowKey.trim(),
        description: description.trim() || undefined,
        version: version.trim() || '1.0.0',
        modality,
        comfyui_commit: comfyCommit.trim(),
        compute_spec: {
          variant: 'VARIANT_GPU',
          accelerator: preset.accelerator,
          shape: preset.shape,
        },
        max_runtime_minutes: Number(maxRuntime) || (modality === 'image' ? 30 : 60),
        license: license.trim() || 'other',
        source_url: sourceUrl.trim() || undefined,
        weights: weights.map((w) => (
          w.source === 'drive'
            ? {
                source: 'drive' as const,
                target: w.target.trim(),
                drive_file_id: (w.drive_file_id || '').trim(),
                sha256: w.sha256.trim(),
                size: Number(w.size) || 0,
              }
            : {
                source: 'huggingface' as const,
                target: w.target.trim(),
                repo_id: w.repo_id.trim(),
                filename: w.filename.trim(),
                revision: w.revision.trim(),
                sha256: w.sha256.trim(),
                size: w.size ?? undefined,
              }
        )),
        custom_nodes: customNodes
          .filter((n) => n.repo.trim() || n.commit.trim())
          .map((n) => ({
            repo: n.repo.trim(),
            commit: n.commit.trim(),
            dir: n.dir.trim(),
            ...(n.install_requirements ? { install_requirements: true } : {}),
          })),
        parameters,
      };
      const result = await importComfyWorkflow(payload);
      setSuccess(`已导入「${title.trim() || result.workflow.workflow_key}」v${result.workflow.workflow_version} 并自动注册模型，已展开「一键启用」向导。`);
      setAnalysis(null);
      setRawText('');
      onImported(result.workflow, result.model);
    } catch (cause) {
      setError(apiMessage(cause));
    } finally {
      setSubmitting(false);
    }
  }

  const readyWeightCount = weights.filter(isWeightReady).length;
  const allWeightsReady = weights.length > 0 && readyWeightCount === weights.length;

  return (
    <div className={styles.importWizard}>
      <ol className={styles.importSteps} aria-label="导入步骤">
        {['① 上传 ComfyUI API JSON', '② 锁定模型权重', '③ 确认参数并导入'].map((label, index) =>
          <li key={label} aria-current={index === (!analysis ? 0 : allWeightsReady ? 2 : 1) ? 'step' : undefined}>{label}</li>)}
      </ol>
      {success && <p className="status ok" role="status">{success}</p>}
      {error && <p className="status error" role="alert">{error}</p>}

      {!analysis ? (
        <div className={styles.stack}>
          <p className="muted small">
            直接上传或粘贴标准 ComfyUI <strong>API 格式 JSON</strong>（在 ComfyUI 设置里开启 Dev Mode，点击「Save (API Format)」导出）。系统会自动提取模型权重、创作页参数与图校验信息，无需手写 Manifest。
          </p>
          <textarea
            className={styles.code}
            placeholder='粘贴 ComfyUI API JSON（例如 {"3": {"class_type": "KSampler", "inputs": {...}}, ...}）'
            value={rawText}
            onChange={(e) => setRawText(e.target.value)}
          />
          <div className="actions">
            <button
              className="button secondary small"
              type="button"
              disabled={analyzing}
              onClick={() => fileRef.current?.click()}
            >
              <FileUp size={14} aria-hidden />选择 ComfyUI JSON 文件
            </button>
            <input
              ref={fileRef}
              hidden
              type="file"
              accept="application/json,.json"
              onChange={async (e) => {
                const file = e.target.files?.[0];
                e.target.value = '';
                if (!file) return;
                const content = await file.text();
                setRawText(content);
                await runAnalyze(content);
              }}
            />
            <button
              className="button small"
              type="button"
              disabled={!rawText.trim() || analyzing}
              onClick={() => void runAnalyze(rawText)}
            >
              <Sparkles size={14} aria-hidden />
              {analyzing ? '正在解析…' : '解析 ComfyUI 工作流'}
            </button>
          </div>
        </div>
      ) : (
        <div className={styles.stack}>
          <div className={styles.wizardSummary}>
            <span>
              <strong>解析完成</strong>
              <span className="muted small">
                {analysis.node_count} 个节点 · {analysis.node_types.length} 种节点类型 · 识别到 {weights.length} 个权重与 {parameters.length} 个参数
              </span>
            </span>
            <button
              className="button ghost small"
              type="button"
              disabled={resolving || submitting}
              onClick={() => { setAnalysis(null); setError(''); }}
            >
              重新选择 JSON
            </button>
          </div>

          <section className={styles.wizardSection}>
            <h4 className={styles.wizardTitle}>1. 工作流基础信息</h4>
            <div className={styles.wizardGrid}>
              <label className={styles.wizardField}>
                <span>工作流名称</span>
                <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="例如 Flux.1 Dev 文生图" />
              </label>
              <label className={styles.wizardField}>
                <span>生成类型</span>
                <select value={modality} onChange={(e) => {
                  setModality(e.target.value as typeof modality);
                  setMaxRuntime(e.target.value === 'image' ? 30 : 60);
                }}>
                  <option value="image">图片生成</option>
                  <option value="video">视频生成</option>
                  <option value="audio">音乐生成</option>
                </select>
              </label>
              <label className={styles.wizardField}>
                <span>推荐 Colab GPU 规格</span>
                <select value={gpuPreset} onChange={(e) => setGpuPreset(e.target.value)}>
                  {GPU_PRESETS.map((p) => (
                    <option key={p.id} value={p.id}>{p.label}</option>
                  ))}
                </select>
              </label>
              <label className={styles.wizardField}>
                <span>简短说明（可选）</span>
                <input value={description} onChange={(e) => setDescription(e.target.value)} placeholder="展示在创作页与工作流列表中" />
              </label>
            </div>
            <details className={styles.inlineFold}>
              <summary>标识、版本、许可与运行时限</summary>
              <div className={styles.wizardGrid}>
                <label className={styles.wizardField}>
                  <span>唯一标识 (workflow_key)</span>
                  <input value={workflowKey} onChange={(e) => setWorkflowKey(e.target.value)} placeholder="flux1-dev-t2i" />
                </label>
                <label className={styles.wizardField}>
                  <span>版本号</span>
                  <input value={version} onChange={(e) => setVersion(e.target.value)} placeholder="1.0.0" />
                </label>
                <label className={styles.wizardField}>
                  <span>单次最长运行（分钟）</span>
                  <input
                    type="number"
                    min={5}
                    max={240}
                    value={maxRuntime}
                    onChange={(e) => setMaxRuntime(Number(e.target.value) || 30)}
                  />
                </label>
                <label className={styles.wizardField}>
                  <span>开源许可协议（解析 HF 后自动填入）</span>
                  <input value={license} onChange={(e) => setLicense(e.target.value)} placeholder="apache-2.0 / mit / other" />
                </label>
              </div>
            </details>
          </section>

          <section className={styles.wizardSection}>
            <div className={styles.wizardSectionHead}>
              <h4 className={styles.wizardTitle}>
                2. 模型权重来源（{readyWeightCount}/{weights.length} 已锁定 SHA256）
              </h4>
              <button className="button secondary small" type="button" disabled={!pendingUrls.length || resolving || submitting}
                onClick={() => void resolveAll()}>
                {batch ? `解析中 ${batch.done} / ${batch.total}` : '一键解析全部链接'}
              </button>
              <button
                className="button secondary small"
                type="button"
                disabled={resolving || submitting}
                onClick={() => setWeights((curr) => [...curr, emptyWeightRow()])}
              >
                <Plus size={13} aria-hidden />添加权重
              </button>
            </div>
            <p className="muted small">
              粘贴 Hugging Face 模型文件链接（如 <code>https://huggingface.co/.../blob/main/xxx.safetensors</code>）并点「自动解析」，将自动锁定精确 commit、SHA256 与文件大小；也可切换到 Google Drive 文件 ID。
            </p>
            <fieldset disabled={resolving || submitting} className={styles.wizardList}>
              {weights.map((row) => {
                const ready = isWeightReady(row);
                return (
                  <div key={row._id} className={styles.weightCard} data-ready={ready}>
                    <div className={styles.weightCardHead}>
                      <input
                        className={styles.weightTargetInput}
                        aria-label="ComfyUI 目标相对路径"
                        value={row.target}
                        onChange={(e) => updateWeight(row._id, { target: e.target.value })}
                        placeholder="diffusion_models/model.safetensors"
                      />
                      {row.class_type && (
                        <span className="pill">{`#${row.node_id} ${row.class_type}`}</span>
                      )}
                      <select
                        aria-label="权重来源"
                        value={row.source}
                        onChange={(e) => updateWeight(row._id, {
                          source: e.target.value === 'drive' ? 'drive' : 'huggingface',
                          resolveError: '',
                        })}
                      >
                        <option value="huggingface">Hugging Face</option>
                        <option value="drive">Google Drive</option>
                      </select>
                      {weights.length > 1 && (
                        <button
                          className="button ghost small"
                          type="button"
                          aria-label="移除该权重"
                          onClick={() => setWeights((curr) => curr.filter((w) => w._id !== row._id))}
                        >
                          <Trash2 size={13} aria-hidden />
                        </button>
                      )}
                    </div>

                    {row.source === 'huggingface' ? (
                      <div className={styles.weightBody}>
                        <div className={styles.hfResolveRow}>
                          <input
                            value={row.url || ''}
                            onChange={(e) => updateWeight(row._id, { url: e.target.value, sha256: '', resolveError: '' })}
                            placeholder={`粘贴 ${row.filename || '模型文件'} 的 Hugging Face 链接`}
                          />
                          <button
                            className="button secondary small"
                            type="button"
                            disabled={row.resolving}
                            onClick={() => void handleResolveHf(row)}
                          >
                            {row.resolving ? <RefreshCw size={13} aria-hidden /> : <Link2 size={13} aria-hidden />}
                            {row.resolving ? '解析中…' : '自动解析'}
                          </button>
                        </div>
                        {row.resolveError && <p className={styles.errorText}>{row.resolveError}</p>}
                        {ready ? (
                          <p className={styles.weightReadyNote}>
                            <Check size={13} aria-hidden />
                            已锁定：{row.repo_id}/{row.filename} @ {row.revision.slice(0, 8)}
                            {row.size ? ` · ${formatBytes(row.size)}` : ''}
                            {' · '}SHA256 {row.sha256.slice(0, 10)}…
                          </p>
                        ) : (
                          <details className={styles.inlineFold}>
                            <summary className="muted small">或手动填写 Repo / Commit / SHA256</summary>
                            <div className={styles.wizardGrid}>
                              <input
                                value={row.repo_id}
                                onChange={(e) => updateWeight(row._id, { repo_id: e.target.value })}
                                placeholder="repo_id（如 owner/repo）"
                              />
                              <input
                                value={row.filename}
                                onChange={(e) => updateWeight(row._id, { filename: e.target.value })}
                                placeholder="仓库内文件路径（如 model.safetensors）"
                              />
                              <input
                                value={row.revision}
                                onChange={(e) => updateWeight(row._id, { revision: e.target.value })}
                                placeholder="40 位 Git commit SHA"
                              />
                              <input
                                value={row.sha256}
                                onChange={(e) => updateWeight(row._id, { sha256: e.target.value })}
                                placeholder="64 位文件 SHA256"
                              />
                            </div>
                          </details>
                        )}
                      </div>
                    ) : (
                      <div className={styles.wizardGrid}>
                        <input
                          value={row.drive_file_id || ''}
                          onChange={(e) => updateWeight(row._id, { drive_file_id: e.target.value })}
                          placeholder="Google Drive 文件 ID"
                        />
                        <input
                          type="number"
                          min={1}
                          value={row.size ?? ''}
                          onChange={(e) => updateWeight(row._id, { size: e.target.value ? Number(e.target.value) : null })}
                          placeholder="文件字节数 (size)"
                        />
                        <input
                          value={row.sha256}
                          onChange={(e) => updateWeight(row._id, { sha256: e.target.value })}
                          placeholder="64 位文件 SHA256"
                        />
                      </div>
                    )}
                  </div>
                );
              })}
            </fieldset>
          </section>

          <section className={styles.wizardSection}>
            <h4 className={styles.wizardTitle}>
              3. 创作页可调参数（已勾选 {parameters.filter((p) => p.selected).length}/{parameters.length} 项）
            </h4>
            {parameters.length ? (
              <div className={styles.paramCheckList}>
                {parameters.map((param, idx) => (
                  <div key={`${param.key}-${idx}`} className={styles.paramCheckRow}>
                    <label className={styles.checkline}>
                      <input
                        type="checkbox"
                        checked={param.selected !== false}
                        onChange={(e) => setParameters((curr) => curr.map((item, i) => (
                          i === idx ? { ...item, selected: e.target.checked } : item
                        )))}
                      />
                      <code>{param.key}</code>
                    </label>
                    <input
                      aria-label={`参数 ${param.key} 显示名称`}
                      value={param.label}
                      onChange={(e) => setParameters((curr) => curr.map((item, i) => (
                        i === idx ? { ...item, label: e.target.value } : item
                      )))}
                    />
                    <span className="muted small">
                      {param.type} · #{param.binding.node} {param.node_class ? `${param.node_class}.` : ''}{param.binding.input}
                    </span>
                  </div>
                ))}
              </div>
            ) : (
              <p className="muted small">未检测到常见文本/尺寸/采样参数，导入时将自动绑定图中的首个常量输入。</p>
            )}
          </section>

          <details className={styles.inlineFold}>
            <summary className="small">自定义节点与高级运行版本（可选，已配置 {customNodes.length} 个自定义节点）</summary>
            <div className={styles.stack} style={{ marginTop: 8 }}>
              <label className={styles.wizardField}>
                <span>ComfyUI 源码 Commit（默认与内置工作流一致，可复用 Drive 环境缓存）</span>
                <input value={comfyCommit} onChange={(e) => setComfyCommit(e.target.value)} />
              </label>

              <div className={styles.wizardSectionHead}>
                <span className="muted small">自定义节点（仅允许锁定 40 位 commit 的 GitHub 仓库）</span>
                <button
                  className="button secondary small"
                  type="button"
                  onClick={() => setCustomNodes((curr) => [
                    ...curr,
                    { _id: nextId('cn'), repo: '', commit: '', dir: '', install_requirements: false },
                  ])}
                >
                  <Plus size={13} aria-hidden />添加自定义节点
                </button>
              </div>
              {customNodes.map((node) => (
                <div key={node._id} className={styles.weightCard}>
                  <div className={styles.wizardGrid}>
                    <input
                      value={node.repo}
                      onChange={(e) => setCustomNodes((curr) => curr.map((n) => (
                        n._id === node._id ? { ...n, repo: e.target.value } : n
                      )))}
                      placeholder="https://github.com/owner/ComfyUI-CustomNode"
                    />
                    <input
                      value={node.commit}
                      onChange={(e) => setCustomNodes((curr) => curr.map((n) => (
                        n._id === node._id ? { ...n, commit: e.target.value } : n
                      )))}
                      placeholder="40 位 Git commit SHA"
                    />
                    <input
                      value={node.dir}
                      onChange={(e) => setCustomNodes((curr) => curr.map((n) => (
                        n._id === node._id ? { ...n, dir: e.target.value } : n
                      )))}
                      placeholder="目录名（留空自动取仓库名）"
                    />
                    <div className="actions">
                      <label className={styles.checkline}>
                        <input
                          type="checkbox"
                          checked={Boolean(node.install_requirements)}
                          onChange={(e) => setCustomNodes((curr) => curr.map((n) => (
                            n._id === node._id ? { ...n, install_requirements: e.target.checked } : n
                          )))}
                        />
                        安装 requirements.txt
                      </label>
                      <button
                        className="button ghost small"
                        type="button"
                        onClick={() => setCustomNodes((curr) => curr.filter((n) => n._id !== node._id))}
                      >
                        移除
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          </details>

          <div className={styles.wizardFooter}>
            <span className="muted small">
              {allWeightsReady
                ? '所有权重已锁定 SHA256，可直接导入并自动完成结构校验与模型注册。'
                : '请先为所有权重完成 Hugging Face「自动解析」或填写 Drive 校验信息。'}
            </span>
            <button
              className="button small"
              type="button"
              disabled={submitting || resolving || !allWeightsReady || !workflowKey.trim()}
              onClick={() => void handleImport()}
            >
              {submitting ? '导入中…' : '一键导入并校验'}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
