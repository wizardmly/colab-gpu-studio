import { useEffect, useRef, useState } from 'react';
import { Copy, Share2, X } from 'lucide-react';
import { ApiError, apiFetch, apiMessage, type GalleryAsset } from '../lib/gpu-api';
import { Segmented } from './ui';
import styles from './share.module.css';

type TTL = '24h' | '7d' | '30d' | 'never';
type Config = { ttl: TTL; allow_download: boolean; show_prompt: boolean };
export type ShareSummary = { asset_id: string; expires_at: string | null };
type Share = ShareSummary & Config & { url: string };
const defaults: Config = { ttl: '7d', allow_download: false, show_prompt: false };
const periods: Array<{ value: TTL; label: string }> = [
  { value: '24h', label: '24 小时' }, { value: '7d', label: '7 天' },
  { value: '30d', label: '30 天' }, { value: 'never', label: '永久' },
];

export function canShare(asset: GalleryAsset) {
  return /^(image|video|audio)\//.test(asset.mime);
}

export function ShareAssetDialog({ asset, close, changed }: {
  asset: GalleryAsset;
  close: () => void;
  changed: (share: ShareSummary | null) => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [share, setShare] = useState<Share | null>();
  const [config, setConfig] = useState(defaults);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [keyError, setKeyError] = useState(false);
  const [confirm, setConfirm] = useState<'reset' | 'revoke'>();
  const path = '/api/assets/' + encodeURIComponent(asset.id) + '/share';

  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    setKeyError(false);
    apiFetch<{ share: Share | null }>(path, { signal: controller.signal }).then(({ share }) => {
      if (controller.signal.aborted) return;
      setShare(share);
      if (share) setConfig({ ttl: share.ttl, allow_download: share.allow_download, show_prompt: share.show_prompt });
    }).catch(err => {
      if (controller.signal.aborted) return;
      setKeyError(err instanceof ApiError && err.code === 'SHARE_KEY_UNAVAILABLE');
      setError(apiMessage(err));
    });
    return () => controller.abort();
  }, [path, retry]);

  async function copy(link: Share) {
    setError('');
    try {
      await navigator.clipboard.writeText(window.location.origin + link.url);
      setMessage('链接已复制');
    } catch {
      setMessage('请选中上方链接手动复制');
    }
  }

  async function save(regenerate = false) {
    setBusy(true);
    setMessage('');
    setError('');
    try {
      const next = await apiFetch<Share>(path, {
        method: 'POST', body: JSON.stringify({ ...config, regenerate }),
      });
      changed(next);
      setShare(next);
      setKeyError(false);
      setConfirm(undefined);
      if (share?.url !== next.url) await copy(next);
      else setMessage('设置已保存，链接保持不变');
    } catch (err) {
      setError(apiMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function revoke() {
    setBusy(true);
    try {
      await apiFetch(path, { method: 'DELETE' });
      changed(null);
      close();
    } catch (err) {
      setError(apiMessage(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <dialog ref={dialog} className={styles.dialog} aria-labelledby="share-heading"
      onCancel={e => { e.preventDefault(); if (!busy) close(); }}>
      <header>
        <h2 id="share-heading"><Share2 size={19} />公开分享</h2>
        <button type="button" className="button ghost small" aria-label="关闭分享" disabled={busy} onClick={close}><X size={18} /></button>
      </header>
      <p className={styles.name}>{asset.filename || '作品'}</p>
      {share === undefined && !keyError ? (!error ? <p role="status">正在读取分享设置…</p>
        : <button type="button" className="button secondary" disabled={busy} onClick={() => setRetry(retry + 1)}>重试</button>) : (
        <fieldset disabled={busy}>
          {keyError && <small>无法读取旧链接。请重新选择分享设置后重置链接，或取消分享。</small>}
          {share && <section>
            <div className={styles.link}>
              <input aria-label="分享链接" readOnly value={window.location.origin + share.url} onFocus={e => e.target.select()} />
              <button type="button" className="button secondary" onClick={() => void copy(share)}><Copy size={16} />复制</button>
            </div>
            <small>{share.expires_at ? new Date(share.expires_at).toLocaleString('zh-CN') + ' 到期' : '永久有效'}</small>
          </section>}
          <section>
            <strong>有效期</strong>
            <Segmented value={config.ttl} options={periods} ariaLabel="有效期"
              onChange={ttl => { setConfig({ ...config, ttl }); setMessage(''); }} />
            {share && <small>保存后从当前时间重新计时。</small>}
          </section>
          <section>
            <label><input type="checkbox" checked={config.allow_download}
              onChange={e => { setConfig({ ...config, allow_download: e.target.checked }); setMessage(''); }} />允许下载</label>
            <label><input type="checkbox" checked={config.show_prompt}
              onChange={e => { setConfig({ ...config, show_prompt: e.target.checked }); setMessage(''); }} />展示提示词（Prompt）</label>
            <small>任何获得链接的人都可以查看作品{asset.mime.startsWith('audio/') ? '和已有歌词' : ''}。关闭下载也无法阻止录屏或保存媒体。</small>
          </section>
          {confirm ? <>
            <p role="alert">{confirm === 'reset' ? '重置后旧链接立即失效，并保存当前设置。' : '取消后所有人都无法再使用此链接。'}</p>
            <footer>
              <button type="button" className="button secondary" onClick={() => setConfirm(undefined)}>返回</button>
              <button type="button" className="button danger" onClick={() => confirm === 'reset' ? void save(true) : void revoke()}>
                {confirm === 'reset' ? '确认重置' : '确认取消分享'}
              </button>
            </footer>
          </> : <>
            {keyError
              ? <button type="button" className="button secondary" onClick={() => setRetry(retry + 1)}>重试</button>
              : <button type="button" className="button block" onClick={() => void save()}>{busy ? '正在保存…' : share ? '保存设置' : '创建并复制链接'}</button>}
            {(share || keyError) && <footer>
              <button type="button" className="button secondary small" onClick={() => setConfirm('reset')}>重置链接</button>
              <button type="button" className="button danger small" onClick={() => setConfirm('revoke')}>取消分享</button>
            </footer>}
          </>}
        </fieldset>
      )}
      {message && <p role="status">{message}</p>}
      {error && <p role="alert">{error}</p>}
    </dialog>
  );
}
