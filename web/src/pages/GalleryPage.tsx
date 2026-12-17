import { canShare } from '../components/ShareAssetDialog';
import { AudioTrackCard } from '../components/AudioTrackCard';
import { useEffect, useMemo, useRef, useState, type DragEvent, type FormEvent } from 'react';
import {
  Check,
  CheckSquare,
  Download,
  Eye,
  Film,
  FolderOpen,
  Image as ImageIcon,
  Music,
  Pencil,
  Play,
  RotateCcw,
  Search,
  Share2,
  Star,
  Trash2,
  Upload,
  X,
} from 'lucide-react';
import { describeJob, searchGallery, sourceId, type GallerySort } from '../lib/gallery';
import type { VideoSlot } from '../lib/colab-studio';
import { assetUrl, type GalleryAsset, type GpuJob, type GpuWorkflow } from '../lib/gpu-api';
import { formatBytes, formatDateTime } from '../lib/ui-helpers';
import styles from '../gpu.module.css';

export type GallerySource = 'generated' | 'uploaded' | 'all';
type MediaFilter = 'all' | 'image' | 'video' | 'audio' | 'favorite';

function isGeneratedAsset(asset: GalleryAsset): boolean {
  return Boolean(asset.source_job_id || asset.gpu_job_id);
}

function dims(asset: GalleryAsset): string {
  const meta = (asset.metadata || {}) as Record<string, unknown>;
  const w = Number(meta.width ?? asset.width);
  const h = Number(meta.height ?? asset.height);
  return w > 0 && h > 0 ? `${w} × ${h}` : '';
}

function fileExtension(filename?: string): string {
  if (!filename) return '';
  const dot = filename.lastIndexOf('.');
  return dot > 0 && dot < filename.length - 1 ? filename.slice(dot) : '';
}

export function LazyVideoTile({ src, ariaLabel }: { src: string; ariaLabel: string }) {
  const ref = useRef<HTMLVideoElement | null>(null);
  const [inView, setInView] = useState(typeof IntersectionObserver === 'undefined');

  useEffect(() => {
    const el = ref.current;
    if (!el || inView || typeof IntersectionObserver === 'undefined') return;
    const obs = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          setInView(true);
          obs.disconnect();
        }
      },
      { rootMargin: '200px' },
    );
    obs.observe(el);
    return () => obs.disconnect();
  }, [inView]);

  return (
    <video
      ref={ref}
      src={src}
      preload={inView ? 'metadata' : 'none'}
      muted
      playsInline
      aria-label={ariaLabel}
    />
  );
}

export function GalleryPanel({
  gallery, jobs = [], workflows = [], initialSort = 'newest', sort: controlledSort, onSortChange, onVideo, onBatchFavorite,
  uploadedAssets = [],
  source = 'generated',
  onSourceChange,
  error,
  uploadProgress = {},
  onUpload,
  onFavorite,
  onRename,
  onShare,
  sharedIds,
  onDelete,
  onBatchDelete,
  onOpen,
  onReuse,
  onGoCreate,
}: {
  gallery: GalleryAsset[];
  jobs?: GpuJob[];
  workflows?: GpuWorkflow[];
  initialSort?: GallerySort;
  sort?: GallerySort;
  onSortChange?: (sort: GallerySort) => void;
  onVideo?: (assets: GalleryAsset[], slot: VideoSlot) => void;
  onBatchFavorite?: (assets: GalleryAsset[]) => Promise<void>;
  uploadedAssets?: GalleryAsset[];
  source?: GallerySource;
  onSourceChange?: (next: GallerySource) => void;
  error?: string;
  uploadProgress?: Record<string, number>;
  onUpload?: (file: File) => Promise<GalleryAsset | null>;
  onFavorite: (asset: GalleryAsset) => void;
  onShare?: (asset: GalleryAsset) => void;
  sharedIds?: Set<string>;
  onRename?: (asset: GalleryAsset, filename: string) => Promise<boolean>;
  onDelete: (asset: GalleryAsset) => Promise<void> | void;
  onBatchDelete?: (assets: GalleryAsset[]) => Promise<void>;
  onOpen: (asset: GalleryAsset, list: GalleryAsset[]) => void;
  onReuse?: (asset: GalleryAsset) => void;
  onGoCreate?: () => void;
}) {
  const [localSource, setLocalSource] = useState<GallerySource>(source);
  const activeSource = onSourceChange ? source : localSource;
  const setActiveSource = (next: GallerySource) => {
    setLocalSource(next);
    onSourceChange?.(next);
    setSelectedIds([]);
    setSelectMode(false);
    setConfirmDelete(false);
    setLimit(24);
  };

  const [localSort, setLocalSort] = useState<GallerySort>(initialSort);
  const sort = controlledSort ?? localSort;
  function setSort(next: GallerySort) {
    if (controlledSort === undefined) setLocalSort(next);
    onSortChange?.(next);
    setLimit(24);
  }
  const [favoriting, setFavoriting] = useState(false);
  const jobById = useMemo(() => new Map(jobs.map(job => [job.id, describeJob(job, workflows)])), [jobs, workflows]);
  const [filter, setFilter] = useState<MediaFilter>('all');
  const [query, setQuery] = useState('');
  const [limit, setLimit] = useState(24);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [selectMode, setSelectMode] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [dragOver, setDragOver] = useState(false);
  const [renameTarget, setRenameTarget] = useState<GalleryAsset | null>(null);
  const [renameDraft, setRenameDraft] = useState('');
  const [renaming, setRenaming] = useState(false);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);

  const allAssets = useMemo(() => {
    const seen = new Set<string>();
    const combined: GalleryAsset[] = [];
    for (const item of [...gallery, ...uploadedAssets]) {
      if (!item?.id || seen.has(item.id)) continue;
      seen.add(item.id);
      combined.push(item);
    }
    combined.sort((a, b) => String(b.created_at ?? '').localeCompare(String(a.created_at ?? '')));
    return combined;
  }, [gallery, uploadedAssets]);

  const sourceList = useMemo(() => {
    if (activeSource === 'generated') return gallery;
    if (activeSource === 'uploaded') return uploadedAssets;
    return allAssets;
  }, [activeSource, gallery, uploadedAssets, allAssets]);

  useEffect(() => {
    const valid = new Set(sourceList.map((item) => item.id));
    setSelectedIds((curr) => {
      const next = curr.filter((id) => valid.has(id));
      return next.length === curr.length ? curr : next;
    });
  }, [sourceList]);

  useEffect(() => {
    if (!renameTarget) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        setRenameTarget(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [renameTarget]);

  const filtered = useMemo(() => searchGallery(sourceList.filter((asset) => {
    const mime = String(asset.mime || '');
    const isVideo = mime.startsWith('video/');
    const isImage = mime.startsWith('image/');
    const isAudio = mime.startsWith('audio/');
    if (filter === 'image' && !isImage) return false;
    if (filter === 'video' && !isVideo) return false;
    if (filter === 'audio' && !isAudio) return false;
    if (filter === 'favorite' && !asset.favorite) return false;
    return true;
  }), jobById, query, sort), [sourceList, filter, query, jobById, sort]);

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);
  const selectedAssets = useMemo(() => {
    // Preserve click order when sending a hand-picked sequence of references.
    const byId = new Map(filtered.map(asset => [asset.id, asset]));
    return selectedIds.flatMap(id => byId.get(id) ?? []);
  }, [filtered, selectedIds]);
  const canReference = selectedAssets.length <= 6 && selectedAssets.every(asset => asset.mime.startsWith('image/'));
  const singleSelected = selectedAssets.length === 1 ? selectedAssets[0] : null;
  const totalBytes = useMemo(
    () => sourceList.reduce((sum, item) => sum + (Number(item.size) > 0 ? Number(item.size) : 0), 0),
    [sourceList],
  );
  const selectedBytes = useMemo(
    () => selectedAssets.reduce((sum, item) => sum + (Number(item.size) > 0 ? Number(item.size) : 0), 0),
    [selectedAssets],
  );

  const visibleFiltered = filtered.slice(0, limit);
  const allFilteredSelected = filtered.length > 0 && filtered.every((item) => selectedSet.has(item.id));
  const activeUploads = Object.entries(uploadProgress);

  function toggleSelected(id: string) {
    setConfirmDelete(false);
    setSelectedIds((curr) => (curr.includes(id) ? curr.filter((item) => item !== id) : [...curr, id]));
  }

  function clearSelection() {
    setSelectedIds([]);
    setSelectMode(false);
    setConfirmDelete(false);
  }

  function toggleSelectAllFiltered() {
    setConfirmDelete(false);
    if (allFilteredSelected) {
      setSelectedIds([]);
    } else {
      setSelectedIds(filtered.map((item) => item.id));
      setSelectMode(true);
    }
  }

  async function handleFiles(fileList: FileList | File[]) {
    if (!onUpload) return;
    const files = Array.from(fileList);
    if (!files.length) return;
    if (activeSource === 'generated') setActiveSource('uploaded');
    for (const file of files) {
      await onUpload(file);
    }
  }

  function handleDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragOver(false);
    if (event.dataTransfer?.files?.length) {
      void handleFiles(event.dataTransfer.files);
    }
  }

  function openRenameDialog(asset: GalleryAsset) {
    setRenameTarget(asset);
    setRenameDraft(asset.filename || '');
  }

  async function submitRename(event: FormEvent) {
    event.preventDefault();
    if (!renameTarget || !onRename || renaming) return;
    const nextName = renameDraft.trim();
    if (!nextName) return;
    setRenaming(true);
    try {
      const ok = await onRename(renameTarget, nextName);
      if (ok) {
        setRenameTarget(null);
        setRenameDraft('');
      }
    } finally {
      setRenaming(false);
    }
  }

  async function handleDeleteSelected() {
    if (!selectedAssets.length || deleting) return;
    if (!confirmDelete) {
      setConfirmDelete(true);
      return;
    }
    setDeleting(true);
    try {
      if (selectedAssets.length === 1) {
        await onDelete(selectedAssets[0]);
      } else if (onBatchDelete) {
        await onBatchDelete(selectedAssets);
      } else {
        for (const asset of selectedAssets) {
          await onDelete(asset);
        }
      }
      clearSelection();
    } finally {
      setDeleting(false);
    }
  }

  const chip = (value: MediaFilter, label: string, icon?: React.ReactNode) => (
    <button
      type="button"
      className={styles.chip}
      data-active={filter === value}
      onClick={() => { setFilter(value); setLimit(24); clearSelection(); }}
    >
      {icon}
      {label}
    </button>
  );

  const summaryText = activeSource === 'uploaded'
    ? `${uploadedAssets.length} 个上传素材${totalBytes > 0 ? ` · ${formatBytes(totalBytes)}` : ''}`
    : activeSource === 'generated'
      ? `${gallery.length} 件生成作品${totalBytes > 0 ? ` · ${formatBytes(totalBytes)}` : ''}`
      : `${allAssets.length} 项（${gallery.length} 作品 / ${uploadedAssets.length} 素材）${totalBytes > 0 ? ` · ${formatBytes(totalBytes)}` : ''}`;

  return (
    <div
      className={`${styles.stack} ${dragOver ? styles.galleryDropActive : ''}`}
      onDragOver={(event) => {
        if (!onUpload) return;
        event.preventDefault();
        setDragOver(true);
      }}
      onDragLeave={(event) => {
        if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
        setDragOver(false);
      }}
      onDrop={handleDrop}
    >
      <div className={`${styles.pageTitle} ${styles.galleryTitle}`}>
        <h2>
          {activeSource === 'uploaded'
            ? <FolderOpen size={20} strokeWidth={1.6} aria-hidden />
            : <ImageIcon size={20} strokeWidth={1.6} aria-hidden />}
          作品与素材
          <span className="pill">{summaryText}</span>
        </h2>
        <div className={styles.pageTitleActions}>
          {onUpload && (
            <>
              <button
                type="button"
                className="button small"
                onClick={() => uploadInputRef.current?.click()}
              >
                <Upload size={14} strokeWidth={1.8} aria-hidden />上传本地素材
              </button>
              <input
                ref={uploadInputRef}
                type="file"
                hidden
                multiple
                accept="image/png,image/jpeg,image/webp,image/gif,video/mp4,video/webm,audio/wav,audio/mpeg,audio/flac,.flac"
                onChange={(event) => {
                  const files = event.target.files;
                  if (files?.length) void handleFiles(files);
                  event.target.value = '';
                }}
              />
            </>
          )}
          {sourceList.length > 0 && (
            <button
              type="button"
              className="button secondary small"
              onClick={() => {
                if (selectMode || selectedIds.length > 0) {
                  clearSelection();
                } else {
                  setSelectMode(true);
                }
              }}
            >
              <CheckSquare size={14} strokeWidth={1.8} aria-hidden />
              {selectMode || selectedIds.length > 0 ? '退出多选' : '批量管理'}
            </button>
          )}
        </div>
      </div>

      {/* 来源切换：生成作品 / 上传素材 / 全部 */}
      <div className={styles.sourceTabs} role="tablist" aria-label="资源分类">
        {([
          { id: 'generated' as const, label: '生成作品', count: gallery.length },
          { id: 'uploaded' as const, label: '上传素材', count: uploadedAssets.length },
          { id: 'all' as const, label: '全部', count: allAssets.length },
        ]).map((item) => (
          <button
            key={item.id}
            type="button"
            role="tab"
            aria-selected={activeSource === item.id}
            className={styles.sourceTab}
            data-active={activeSource === item.id}
            onClick={() => setActiveSource(item.id)}
          >
            <span>{item.label}</span>
            <small>{item.count}</small>
          </button>
        ))}
      </div>

      {error && <p className="status error" role="alert">{error}</p>}

      {activeUploads.length > 0 && (
        <div className={styles.assetUploadList} role="status">
          {activeUploads.map(([name, progress]) => (
            <span className="pill" key={name}>正在上传 {name}：{progress}%</span>
          ))}
        </div>
      )}

      <div className={`${styles.browseToolbar} ${styles.galleryTools}`}>
        <label className={styles.searchBox}>
          <Search size={17} strokeWidth={1.6} aria-hidden />
          <input
            aria-label="搜索作品或素材"
            placeholder={activeSource === 'uploaded' ? '搜索上传素材（文件名）' : '搜文件名、提示词、工作流或任务编号'}
            value={query}
            onChange={(e) => { setQuery(e.target.value); setLimit(24); clearSelection(); }}
          />
        </label>

        <select aria-label="作品排序" value={sort} onChange={e => setSort(e.target.value as GallerySort)}>
          <option value="newest">最新优先</option>
          <option value="oldest">最早优先</option>
          <option value="largest">文件最大</option>
        </select>
        <div className={styles.chipRow}>
          {chip('all', '全部类型')}
          {chip('image', '图片')}
          {chip('video', '视频')}
          {chip('audio', '音频', <Music size={13} strokeWidth={1.8} aria-hidden />)}
          {chip('favorite', '收藏', <Star size={13} strokeWidth={1.8} aria-hidden />)}
        </div>
      </div>

      {(selectMode || selectedIds.length > 0) && filtered.length > 0 && (
        <div className={styles.selectionSummary} role="status">
          <span>
            {selectedAssets.length > 0
              ? `已选 ${selectedAssets.length} 项${selectedBytes > 0 ? `（共 ${formatBytes(selectedBytes)}）` : ''}`
              : '点击卡片右上角圆圈或直接点击卡片即可勾选多项'}
          </span>
          <div className={styles.assetGroupHeadActions}>
            <button type="button" className="button secondary small" onClick={toggleSelectAllFiltered}>
              {allFilteredSelected ? '取消全选' : `全选当前 (${filtered.length})`}
            </button>
            {selectedAssets.length > 0 && (
              <button type="button" className="button secondary small" onClick={clearSelection}>
                清空选择
              </button>
            )}
          </div>
        </div>
      )}

      {visibleFiltered.length ? (
        <div className={styles.galleryGrid} data-tracks={filter === 'audio'}>
          {visibleFiltered.map((asset) => {
            const mime = String(asset.mime || '');
            const isVideo = mime.startsWith('video/');
            const isAudio = mime.startsWith('audio/');
            const isJson = mime.includes('json') || asset.filename?.toLowerCase().endsWith('.json');
            const generated = isGeneratedAsset(asset);
            const on = selectedSet.has(asset.id);
            const sizeText = dims(asset);
            const bytesText = formatBytes(asset.size);
            const hudText = [sizeText, bytesText].filter(Boolean).join(' · ');
            const job = jobById.get(sourceId(asset));
            const title = isAudio ? job?.prompt : job && (Array.from(job.prompt).slice(0, 18).join('') || job.title);
            const time = asset.created_at && formatDateTime(asset.created_at).replace(/^\d{4}-/, '');
            const subLabel = [time, bytesText, job?.title || (generated ? `任务 ${sourceId(asset).slice(0, 6)}` : '上传素材')].filter(Boolean).join(' · ');
            const selecting = selectMode || selectedIds.length > 0;
            const open = () => selecting ? toggleSelected(asset.id) : onOpen(asset, filtered);
            return (
              <article className={styles.tile} key={asset.id} data-selected={on} data-selecting={selecting}>
                <div className={isAudio ? styles.audioMedia : styles.tileMedia}>
                  {isAudio ? <AudioTrackCard asset={asset}
                    onOpen={open} selecting={selecting}
                    showDownload={false}
                    onReuse={!selecting && generated && onReuse ? () => onReuse(asset) : undefined} />
                  : <>
                    <button
                      className={styles.tileCover}
                      type="button"
                      aria-label={selecting ? `勾选 ${asset.filename || '素材'}` : `查看 ${asset.filename || '作品'}`}
                      onClick={open}
                    >
                      {isVideo && (asset.storage_location === 'drive_only' || asset.local_cached === false) ? (
                        <span className={styles.tileJson}>
                          <Film size={26} strokeWidth={1.6} aria-hidden />
                          <small>云盘归档 · 点击播放</small>
                        </span>
                      ) : isVideo ? (
                        <LazyVideoTile src={assetUrl(asset)} ariaLabel={asset.filename || '视频'} />
                      ) : isJson ? (
                        <span className={styles.tileJson}>JSON<small>诊断文件</small></span>
                      ) : (
                        <img loading="lazy" src={assetUrl(asset, true)} alt={asset.filename || '素材'} />
                      )}
                    </button>
                    <span className={styles.tileType}>
                      {isVideo
                        ? <Film size={12} strokeWidth={1.8} aria-hidden />
                        : <ImageIcon size={12} strokeWidth={1.8} aria-hidden />}
                      {activeSource === 'all'
                        ? (generated ? '作品' : '素材')
                        : (isVideo ? '视频' : '图片')}
                    </span>
                  </>}
                  <button
                    type="button"
                    className={styles.tileCheck}
                    data-on={on}
                    aria-label={on ? '取消选中' : '选中'}
                    aria-pressed={on}
                    onClick={() => toggleSelected(asset.id)}
                  >
                    {on && <Check size={13} strokeWidth={2.6} aria-hidden />}
                  </button>
                  {!isAudio && (hudText || isVideo) && (
                    <span className={styles.tileHud}>
                      {isVideo && <Play size={10} strokeWidth={2} aria-hidden />}
                      {hudText || '视频'}
                    </span>
                  )}
                </div>
                <div className={styles.tileMeta}>
                  <div>
                    <strong title={asset.filename || asset.id}>{title || asset.filename || `素材 ${asset.id.slice(0, 6)}`}</strong>
                    <small className="muted" title={subLabel}>{subLabel}</small>
                  </div>
                  <div className={styles.tileMetaActions}>
                    <a
                      className={styles.starBtn}
                      href={assetUrl(asset)}
                      download={asset.filename || asset.id}
                      aria-label={`下载 ${asset.filename || '作品'}`}
                      title="下载"
                    >
                      <Download size={15} strokeWidth={1.6} aria-hidden />
                    </a>
                    {onShare && canShare(asset) && (
                      <button type="button" className={styles.starBtn} data-shared={sharedIds?.has(asset.id)}
                        aria-label={(sharedIds?.has(asset.id) ? '管理分享 ' : '分享 ') + (asset.filename || '作品')}
                        title={sharedIds?.has(asset.id) ? '已分享 · 管理链接' : '分享'}
                        onClick={() => onShare(asset)}>
                        <Share2 size={15} strokeWidth={1.6} aria-hidden />
                      </button>
                    )}
                    {onRename && (
                      <button
                        type="button"
                        className={styles.starBtn}
                        aria-label={`重命名 ${asset.filename || '素材'}`}
                        title="重命名"
                        onClick={() => openRenameDialog(asset)}
                      >
                        <Pencil size={15} strokeWidth={1.6} aria-hidden />
                      </button>
                    )}
                    <button
                      type="button"
                      className={styles.starBtn}
                      data-on={Boolean(asset.favorite)}
                      aria-label={asset.favorite ? '取消收藏' : '收藏'}
                      onClick={() => onFavorite(asset)}
                    >
                      <Star size={17} strokeWidth={1.6} fill={asset.favorite ? 'currentColor' : 'none'} aria-hidden />
                    </button>
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      ) : (
        <div className="empty">
          {query.trim() || filter !== 'all' ? (
            <>
              <strong>没有匹配的项目</strong>
              <span>尝试清空搜索词或切换类型筛选。</span>
            </>
          ) : activeSource === 'uploaded' ? (
            <>
              <strong>暂无上传素材</strong>
              <span>在创作页上传的参考图，或直接拖拽/点击上传的图片、视频和音频都会归档在这里统一管理。</span>
              {onUpload && (
                <button className="button secondary small" type="button" onClick={() => uploadInputRef.current?.click()}>
                  <Upload size={14} strokeWidth={1.8} aria-hidden />上传本地素材
                </button>
              )}
            </>
          ) : (
            <>
              <strong>{activeSource === 'generated' ? '暂无生成作品' : '当前项目暂无作品与素材'}</strong>
              <span>生成成功的图片、视频和音乐会自动保存在这里。</span>
              <div className={styles.assetGroupHeadActions}>
                {onGoCreate && <button className="button secondary small" type="button" onClick={onGoCreate}>去创作</button>}
                {onUpload && activeSource === 'all' && (
                  <button className="button secondary small" type="button" onClick={() => uploadInputRef.current?.click()}>
                    上传素材
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      )}

      {filtered.length > limit && (
        <button className="button secondary block" type="button" onClick={() => setLimit(limit + 24)}>
          加载更多（还有 {filtered.length - limit} 项）
        </button>
      )}

      {selectedAssets.length > 0 && (
        <div className={styles.floatBar} role="toolbar" aria-label="素材与作品批量操作">
          {confirmDelete ? (
            <>
              <span>将永久删除本站记录与本地缓存</span>
              <button type="button" disabled={deleting} onClick={() => setConfirmDelete(false)}>取消</button>
              <button type="button" disabled={deleting} data-danger onClick={() => void handleDeleteSelected()}>
                {deleting ? '删除中…' : `确认删除 ${selectedAssets.length} 项`}
              </button>
            </>
          ) : (
            <>
              {singleSelected ? (
                <>
                  <button type="button" onClick={() => onOpen(singleSelected, filtered)}><Eye size={16} />预览</button>
                  {onRename && <button type="button" onClick={() => openRenameDialog(singleSelected)}><Pencil size={16} />重命名</button>}
                  {isGeneratedAsset(singleSelected) && onReuse && (
                    <button type="button" onClick={() => onReuse(singleSelected)}><RotateCcw size={16} />{singleSelected.mime.startsWith('audio/') ? '同风格再创作' : '再次生成'}</button>
                  )}
                  <a className={styles.floatBarLink} href={assetUrl(singleSelected)}
                    download={singleSelected.filename || singleSelected.id} target="_blank" rel="noreferrer">
                    <Download size={16} />下载
                  </a>
                  {canReference && onVideo && <button type="button" onClick={() => onVideo([singleSelected], 'first_frame')}>
                    <Film size={16} />去生视频
                  </button>}
                </>
              ) : (
                <>
                  <button type="button" onClick={toggleSelectAllFiltered}>{allFilteredSelected ? '取消全选' : '全选'}</button>
                  <button type="button" onClick={clearSelection}>取消</button>
                  {onBatchFavorite && <button type="button" disabled={favoriting || selectedAssets.every(a => a.favorite)}
                    onClick={async () => {
                      setFavoriting(true);
                      try { await onBatchFavorite(selectedAssets.filter(a => !a.favorite)); }
                      finally { setFavoriting(false); }
                    }}><Star size={16} />{favoriting ? '收藏中…' : '批量收藏'}</button>}
                </>
              )}
              {canReference && onVideo && <button type="button" onClick={() => onVideo(selectedAssets, 'ref_1')}>
                {singleSelected ? '加入参考图生视频' : '批量加入参考图生视频'}
              </button>}
              <button type="button" onClick={() => void handleDeleteSelected()}><Trash2 size={16} />删除 ({selectedAssets.length})</button>
            </>
          )}
        </div>
      )}

      {renameTarget && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setRenameTarget(null)}>
          <form
            className={styles.dialog}
            role="dialog"
            aria-modal="true"
            aria-label="重命名素材"
            onClick={(event) => event.stopPropagation()}
            onSubmit={submitRename}
          >
            <div className={styles.cardHead}>
              <h2>重命名素材</h2>
              <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={() => setRenameTarget(null)}>
                <X size={18} strokeWidth={1.6} aria-hidden />
              </button>
            </div>
            <div className="field">
              <label htmlFor="asset-rename-input">新文件名</label>
              <input
                id="asset-rename-input"
                autoFocus
                maxLength={140}
                value={renameDraft}
                onChange={(event) => setRenameDraft(event.target.value)}
                placeholder="输入便于识别的素材名称"
              />
              {fileExtension(renameTarget.filename) && (
                <small className="muted">
                  不填写扩展名将自动保留 {fileExtension(renameTarget.filename)}
                </small>
              )}
            </div>
            <div className={styles.inlineForm}>
              <button className="button secondary" type="button" disabled={renaming} onClick={() => setRenameTarget(null)}>取消</button>
              <button className="button" type="submit" disabled={renaming || !renameDraft.trim()}>
                {renaming ? '保存中…' : '保存'}
              </button>
            </div>
          </form>
        </div>
      )}
    </div>
  );
}
