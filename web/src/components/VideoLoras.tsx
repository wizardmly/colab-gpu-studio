import { useEffect, useState } from 'react';
import { ApiError, apiMessage, getGpuLoras, uploadDriveLora, validLoraFile, type LoraCatalog } from '../lib/gpu-api';
import { h3Workflows, insertTrigger, triggerFor, type SelectedLora } from '../lib/video-loras';
import styles from '../gpu.module.css';

function useCatalog(key?: string) {
  const [catalog, setCatalog] = useState<LoraCatalog>();
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let alive = true;
    setError('');
    setCatalog(undefined);
    // An unfiltered GET returns no curated entries. Combine both H3 catalogs for settings.
    Promise.all((key ? [key] : h3Workflows).map(getGpuLoras)).then(results => {
      if (!alive) return;
      const curated = new Map(results.flatMap(row => row.curated).map(item => [item.id, item]));
      setCatalog({ ...(results.find(row => !row.error) || results[0]), curated: [...curated.values()] });
    }).catch(e => { if (alive) setError(apiMessage(e)); });
    return () => { alive = false; };
  }, [key, revision]);
  return { catalog, error, reload: () => setRevision(n => n + 1) };
}

function DriveHint({ catalog, isAdmin }: { catalog: LoraCatalog; isAdmin: boolean }) {
  if (catalog.error) return <p className="status" role="status">{catalog.error}。{isAdmin
    ? '请在 Google 账号设置中连接 Drive 并授权写入。'
    : '请联系管理员在 Google 账号设置中连接 Drive。'}</p>;
  return !catalog.files.length ? <p className="muted small">还没有可用文件。可在「工作流 + 模型设置 › LoRA 资源」上传 H3 权重。</p> : null;
}

export function LoraPicker({ workflowKey, picks, onChange, prompt, onPrompt, mock, isAdmin = false }: {
  workflowKey: string; picks: SelectedLora[]; onChange: (next: SelectedLora[]) => void;
  prompt: string; onPrompt: (next: string) => void; mock: boolean; isAdmin?: boolean;
}) {
  const { catalog, error, reload } = useCatalog(workflowKey);
  const [drive, setDrive] = useState(false);
  const full = picks.length >= 3;
  const rows = drive ? catalog?.files.map(file => ({
    id: file.id, label: file.name, note: '自定义 H3 权重，请按作者说明设置强度和触发词。', strength: 0.8,
    unavailable: !validLoraFile(file, catalog.max_bytes) || mock,
  })) : catalog?.curated;
  const missing = catalog && !error && !catalog.error
    ? picks.filter(p => !catalog.curated.some(item => item.id === p.id) && !catalog.files.some(item => item.id === p.id))
    : [];
  return <details className="foldable">
    <summary>风格 / 动作 LoRA · 已选 {picks.length} / 3</summary>
    <div className={`foldContent ${styles.loraOptions}`}>
      <div className={styles.importModeTabs}>
        <button type="button" className="button secondary small" aria-pressed={!drive} onClick={() => setDrive(false)}>内置精选</button>
        <button type="button" className="button secondary small" aria-pressed={drive} onClick={() => setDrive(true)}>我的 Drive LoRA</button>
      </div>
      <p className="muted small" role="status">{full ? '已选满 3 个，取消一项后可更换。' : '可选，最多叠加 3 个。'}</p>
      {error && <p role="alert">{error} <button className="button secondary small" type="button" onClick={reload}>重试</button></p>}
      {!catalog && !error && <small>正在读取 LoRA…</small>}
      {drive && mock && <p className="muted small">使用 Drive LoRA 请切换到 Colab GPU。</p>}
      {drive && catalog && <DriveHint catalog={catalog} isAdmin={isAdmin} />}
      {drive && catalog?.error && <button type="button" className="button secondary small" onClick={reload}>重新读取 Drive</button>}
      {missing.map(p => <button type="button" className="button secondary small" key={p.id}
        onClick={() => onChange(picks.filter(item => item.id !== p.id))}>移除未找到的 LoRA · {p.id}</button>)}
      {rows?.map(item => {
        const { id, label, note } = item;
        const pick = picks.find(p => p.id === id);
        const strength = pick?.strength ?? item.strength;
        const disabled = !pick && (full || ('unavailable' in item && item.unavailable));
        function toggle() {
          if (disabled) return;
          if (pick) onChange(picks.filter(p => p.id !== id));
          else onChange([...picks, drive ? { id, strength, drive } : { id, strength }]);
        }
        return <div className={styles.loraRow} key={id} data-selected={!!pick}>
          <label><input type="checkbox" checked={!!pick} disabled={disabled}
            onChange={toggle} />{label}</label>
          <small>{note}</small>
          <div className={styles.numberPair}>
            <input type="range" min="-3" max="3" step="0.05" aria-label={label + ' 强度'} disabled={!pick} value={strength}
              onChange={e => onChange(picks.map(p => p.id === id ? { ...p, strength: Number(e.target.value) } : p))} />
            <output>{strength.toFixed(2)}</output>
          </div>
          {!drive && triggerFor(id) && <button type="button" className="button secondary small"
            disabled={insertTrigger(prompt, id) === prompt} onClick={() => onPrompt(insertTrigger(prompt, id))}>一键插入触发词</button>}
        </div>;
      })}
    </div>
  </details>;
}

export function LoraResources({ isAdmin = false }: { isAdmin?: boolean }) {
  const { catalog, error, reload } = useCatalog();
  const [progress, setProgress] = useState<number | null>(null);
  const [notice, setNotice] = useState<{ message: string; error: boolean }>();
  const [copyInfo, setCopyInfo] = useState('');
  async function upload(file: File) {
    setNotice(undefined);
    setProgress(0);
    try {
      await uploadDriveLora(file, setProgress, catalog?.max_bytes);
      setNotice({ message: file.name + ' 已上传到 Google Drive。', error: false });
      reload();
    } catch (e) {
      const message = e instanceof ApiError && e.status === 403
        ? '当前账号没有 Drive 上传权限，请重新授权或联系管理员。' : apiMessage(e);
      setNotice({ message, error: true });
    } finally { setProgress(null); }
  }
  return <div className={styles.stack}>
    <div className={styles.cardHead}><h3>我的 Google Drive LoRA</h3>
      <button className="button secondary small" type="button" disabled={progress !== null} onClick={reload}>刷新列表</button></div>
    {error && <p role="alert">{error}</p>}
    {notice && <p className={notice.error ? 'status error' : 'status'} role={notice.error ? 'alert' : 'status'}>{notice.message}</p>}
    {!catalog && !error && <p role="status">正在读取 LoRA…</p>}
    {catalog && <>
      <label className={styles.loraUpload}>上传 .safetensors 文件 · 最大 1.5 GB
        <small>直传至 {catalog.folder}</small>
        <input type="file" accept=".safetensors" disabled={!!catalog.error || progress !== null} onChange={e => {
          const file = e.currentTarget.files?.[0];
          e.currentTarget.value = '';
          if (file) void upload(file);
        }} />
        {progress !== null && <span><progress max={100} value={progress} /> {progress}%</span>}
      </label>
      <DriveHint catalog={catalog} isAdmin={isAdmin} />
      {catalog.files.map(file => <div className={styles.loraRow} key={file.id}>
        <strong>{file.name}</strong><small>{(file.size / 1e6).toFixed(1)} MB · {validLoraFile(file, catalog.max_bytes) ? '可用' : '文件大小不符合要求'}</small>
      </div>)}
      <h3>内置精选 LoRA</h3>
      <div className={styles.loraGrid}>
        {catalog.curated.map(item => {
          const trigger = triggerFor(item.id);
          return <article key={item.id} className={styles.loraRow}>
            <strong>{item.label}</strong>
            <div className="actions">{item.workflows.map(key => <span key={key} className="pill">{key.endsWith('ref2v') ? 'H3 多参考图' : 'H3 图生视频'}</span>)}</div>
            <small>{item.note}</small>
            <small>推荐强度 {item.strength} · {trigger || '无需指定触发词'}</small>
            {trigger && <button type="button" className="button secondary small" onClick={async () => {
              try { await navigator.clipboard.writeText(trigger); setCopyInfo(item.id); }
              catch { setCopyInfo('failed-' + item.id); }
            }}>{copyInfo === item.id ? '已复制' : copyInfo === 'failed-' + item.id ? '复制失败，请手动复制' : '一键复制触发词'}</button>}
          </article>;
        })}
      </div>
    </>}
  </div>;
}
