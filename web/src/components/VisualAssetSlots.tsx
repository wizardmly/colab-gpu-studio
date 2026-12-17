import { useEffect, useRef, useState, type DragEvent } from 'react';
import { Check, FolderOpen, ImagePlus, Images, RefreshCw, Upload, X } from 'lucide-react';
import { assetUrl, type GalleryAsset, type GpuParameter } from '../lib/gpu-api';
import { fillAssetSlots, removeAndCompactAssetSlot } from '../lib/colab-studio';
import { friendlyLabel } from '../lib/labels';
import { InfoTip } from './ui';
import styles from '../gpu.module.css';

export interface AssetSlotEntry {
  key: string;
  param: GpuParameter;
}

type PickerState =
  | { mode: 'refs-add' }
  | { mode: 'slot'; key: string; acceptType: string; isRefGroup: boolean }
  | null;

const ALLOWED_IMAGE_MIME = new Set(['image/png', 'image/jpeg', 'image/webp']);

function isCompatibleAsset(asset: GalleryAsset, expectedType: string): boolean {
  const mime = String(asset.mime || '').toLowerCase();
  if (expectedType === 'image') return ALLOWED_IMAGE_MIME.has(mime);
  if (expectedType === 'video' || expectedType === 'audio') return mime.startsWith(`${expectedType}/`);
  return mime.startsWith('image/') || mime.startsWith('video/') || mime.startsWith('audio/');
}

function acceptAttr(expectedType: string): string | undefined {
  if (expectedType === 'image') return [...ALLOWED_IMAGE_MIME].join(',');
  if (expectedType === 'video') return 'video/*';
  if (expectedType === 'audio') return 'audio/*';
  return 'image/*,video/*,audio/*';
}

function isMultiRefEntry({ key, param }: AssetSlotEntry): boolean {
  return param.slot_group === 'refs' || /^ref_\d+$/i.test(key);
}

export function VisualAssetSlots({
  entries,
  values,
  assets,
  uploadProgress,
  onPatchParams,
  onUpload,
  onInsertPromptTag,
  onManageAssets,
  onFitFrame,
}: {
  entries: AssetSlotEntry[];
  values: Record<string, unknown>;
  assets: GalleryAsset[];
  uploadProgress: Record<string, number>;
  onPatchParams: (patch: Record<string, unknown>, removed?: number | 'all' | [number, number]) => void;
  onUpload: (file: File) => Promise<GalleryAsset | null>;
  onInsertPromptTag?: (tag: string) => void;
  onFitFrame?: (ratio: number) => void;
  onManageAssets?: () => void;
}) {
  const [picker, setPicker] = useState<PickerState>(null);
  const [sourceFilter, setSourceFilter] = useState<'all' | 'generated' | 'uploaded'>('all');
  const [refWarning, setRefWarning] = useState('');
  const [frameSize, setFrameSize] = useState<{ id: string; w: number; h: number }>();
  const [dragOver, setDragOver] = useState(false);
  const refsUploadInputRef = useRef<HTMLInputElement | null>(null);
  const slotUploadInputRefs = useRef<Record<string, HTMLInputElement | null>>({});
  const pickerUploadInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!picker) return;
    setSourceFilter('all');
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.stopPropagation();
        setPicker(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [picker]);

  if (!entries.length) return null;

  const refEntries = entries.filter(isMultiRefEntry);
  const multiRefGroup = refEntries.length > 1 ? refEntries : [];
  const multiRefKeySet = new Set(multiRefGroup.map((item) => item.key));
  const individualEntries = entries.filter((item) => !multiRefKeySet.has(item.key));

  const refKeys = multiRefGroup.map((item) => item.key);
  const filledRefs = multiRefGroup
    .map((entry, index) => ({
      entry,
      index,
      assetId: String(values[entry.key] ?? ''),
    }))
    .filter((item) => item.assetId !== '');
  const hasRequiredRef = multiRefGroup.some((item) => item.param.required);

  function assetById(id: string): GalleryAsset | undefined {
    return assets.find((item) => item.id === id);
  }

  function onlyKeysDelta(keys: string[], nextValues: Record<string, unknown>): Record<string, unknown> {
    return Object.fromEntries(keys.map((key) => [key, nextValues[key] ?? '']));
  }

  function removeRef(key: string) {
    const index = refKeys.indexOf(key);
    onPatchParams(onlyKeysDelta(refKeys, removeAndCompactAssetSlot(refKeys, values, key, true)), index + 1);
  }

  async function uploadMultipleToRefs(files: FileList | File[], targetKey?: string) {
    const fileList = Array.from(files).filter((file) => ALLOWED_IMAGE_MIME.has(file.type.toLowerCase()));
    setRefWarning(fileList.length < files.length ? '已跳过不支持的文件。参考图仅支持 PNG、JPEG 和 WebP。' : '');
    if (!fileList.length) return;
    let working = { ...values };
    let nextTarget = targetKey;
    for (const file of fileList) {
      if (!nextTarget && refKeys.every(key => working[key])) {
        setRefWarning(`最多可添加 ${refKeys.length} 张参考图，已跳过多余图片。`);
        break;
      }
      const uploaded = await onUpload(file);
      if (!uploaded) continue;
      working = fillAssetSlots(refKeys, working, [uploaded.id], nextTarget);
      nextTarget = undefined;
      onPatchParams(onlyKeysDelta(refKeys, working));
    }
  }

  async function uploadToSingleSlot(key: string, file: File) {
    if (entries.find(e => e.key === key)?.param.type === 'image' && !ALLOWED_IMAGE_MIME.has(file.type.toLowerCase())) {
      setRefWarning('参考图仅支持 PNG、JPEG 和 WebP。');
      return;
    }
    setRefWarning('');
    const uploaded = await onUpload(file);
    if (uploaded) onPatchParams({ [key]: uploaded.id });
  }

  function handleRefsDrop(event: DragEvent<HTMLDivElement>) {
    event.preventDefault();
    setDragOver(false);
    if (event.dataTransfer?.files?.length) {
      void uploadMultipleToRefs(event.dataTransfer.files);
    }
  }

  const pickerAcceptType = picker?.mode === 'slot' ? picker.acceptType : 'image';
  const pickerAssets = assets.filter((item) => isCompatibleAsset(item, pickerAcceptType));
  const isGeneratedAsset = (asset: GalleryAsset) => Boolean(asset.source_job_id || asset.gpu_job_id);
  const generatedCount = pickerAssets.filter(isGeneratedAsset).length;
  const uploadedCount = pickerAssets.length - generatedCount;
  const filteredPickerAssets = pickerAssets.filter((item) => (
    sourceFilter === 'all' ? true : sourceFilter === 'generated' ? isGeneratedAsset(item) : !isGeneratedAsset(item)
  ));
  const refSelectedMap = new Map<string, number>();
  filledRefs.forEach((item, idx) => {
    if (!refSelectedMap.has(item.assetId)) refSelectedMap.set(item.assetId, idx + 1);
  });

  const first = assetById(String(values.first_frame ?? ''));
  const measured = frameSize?.id === first?.id ? frameSize : undefined;
  const fw = Number(first?.metadata?.width || first?.width || measured?.w);
  const fh = Number(first?.metadata?.height || first?.height || measured?.h);
  const mismatch = fw > 0 && fh > 0 && (fw - fh) * (Number(values.width) - Number(values.height)) < 0;
  const activeUploads = Object.entries(uploadProgress);

  return (
    <div className={styles.assetSlotsWrap} role="group" aria-label="参考素材槽位">
      {refWarning && <p className="status error small" role="alert">{refWarning}</p>}
      {multiRefGroup.length > 0 && (
        <div className={styles.assetGroupBlock}>
          <div className={styles.assetGroupHead}>
            <span className={styles.assetGroupTitle}>
              参考图
              <b>
                {filledRefs.length} / {multiRefGroup.length}
                {hasRequiredRef && !filledRefs.length ? ' · 必填' : ''}
              </b>
            </span>
            <div className={styles.assetGroupHeadActions}>
              <button type="button" className={styles.libraryButton} onClick={() => setPicker({ mode: 'refs-add' })}>
                <Images size={15} strokeWidth={1.8} aria-hidden />从图库选择
              </button>
              {filledRefs.length > 0 && (
                <button
                  type="button"
                  className={styles.linkButton}
                  onClick={() => onPatchParams(Object.fromEntries(refKeys.map((key) => [key, ''])), 'all')}
                >
                  清空
                </button>
              )}
            </div>
          </div>

          <div
            className={styles.assetRefGrid}
            data-dragover={dragOver || undefined}
            onDragOver={(event) => { event.preventDefault(); setDragOver(true); }}
            onDragLeave={() => setDragOver(false)}
            onDrop={handleRefsDrop}
          >
            {filledRefs.map(({ entry, assetId }, visibleIndex) => {
              const slotNum = visibleIndex + 1;
              const asset = assetById(assetId);
              return (
                <div className={styles.assetSlotTile} key={entry.key}>
                  <button
                    type="button"
                    className={styles.assetSlotThumb}
                    title={asset?.filename || `替换第 ${slotNum} 张参考图`}
                    aria-label={`替换参考图 ${slotNum}`}
                    onClick={() => setPicker({ mode: 'slot', key: entry.key, acceptType: String(entry.param.type || 'image'), isRefGroup: true })}
                  >
                    {asset && asset.mime.startsWith('image/') ? (
                      <img className={styles.assetThumbImg} src={assetUrl(asset, true)} alt={asset.filename || `参考图 ${slotNum}`} loading="lazy" decoding="async" />
                    ) : (
                      <span className={styles.refMedia}>已选</span>
                    )}
                  </button>
                  <span className={styles.assetSlotBadge}>#{slotNum}</span>
                  <button
                    type="button"
                    className={styles.assetSlotRemove}
                    aria-label={`移除参考图 ${slotNum}`}
                    onClick={() => removeRef(entry.key)}
                  >
                    <X size={12} strokeWidth={2.2} aria-hidden />
                  </button>
                  {filledRefs.length > 1 && <div className={styles.moveRef}>
                    {[-1, 1].map(dir => {
                      const other = filledRefs[visibleIndex + dir];
                      return <button key={dir} type="button" disabled={!other}
                        aria-label={`${dir < 0 ? '左移' : '右移'}参考图 ${slotNum}`}
                        onClick={() => onPatchParams({ [entry.key]: other.assetId, [other.entry.key]: assetId },
                          [slotNum, slotNum + dir])}>{dir < 0 ? '←' : '→'}</button>;
                    })}
                  </div>}
                  {onInsertPromptTag && (
                    <button
                      type="button"
                      className={styles.assetTagChip}
                      title={`点击插入 <Picture ${slotNum}> 到提示词`}
                      onClick={() => onInsertPromptTag(`<Picture ${slotNum}>`)}
                    >
                      @图{slotNum}
                    </button>
                  )}
                </div>
              );
            })}

            {filledRefs.length < multiRefGroup.length && (
              <div className={styles.assetAddTile}>
                <button
                  type="button"
                  className={styles.assetAddPrimary}
                  onClick={() => refsUploadInputRef.current?.click()}
                >
                  <ImagePlus size={18} strokeWidth={1.6} aria-hidden />
                  <span>上传图片</span>
                </button>
                <input
                  ref={refsUploadInputRef}
                  type="file"
                  hidden
                  multiple
                  accept={acceptAttr('image')}
                  onChange={async (event) => {
                    if (event.target.files?.length) {
                      await uploadMultipleToRefs(event.target.files);
                    }
                    event.target.value = '';
                  }}
                />
              </div>
            )}
          </div>

          <p className={`muted small ${styles.assetHint}`}>
            {filledRefs.length && onInsertPromptTag ? '点击 @图 插入提示词，点击缩略图替换。' : '支持拖入多张 PNG、JPEG 或 WebP 图片。'}
          </p>
        </div>
      )}

      {individualEntries.length > 0 && (
        <div
          className={styles.assetFrameGrid}
          data-single={individualEntries.length === 1 || undefined}
        >
          {individualEntries.map(({ key, param }) => {
            const label = friendlyLabel(key, param.label || param.name || key);
            const expectedType = String(param.type || 'image');
            const currentId = String(values[key] ?? '');
            const asset = currentId ? assetById(currentId) : undefined;
            const compatibleCount = assets.filter((item) => isCompatibleAsset(item, expectedType)).length;

            return (
              <div className={styles.assetFrameCard} key={key}
                onDragOver={event => event.preventDefault()}
                onDrop={event => {
                  event.preventDefault();
                  const file = event.dataTransfer.files[0];
                  if (file) void uploadToSingleSlot(key, file);
                }}>
                <div className={styles.assetFrameHead}>
                  <span>
                    {label}
                    {param.required && <b className={styles.requiredMark} aria-label="必填">*</b>}
                  </span>
                  <div className={styles.assetFrameHeadRight}>
                    {param.description && <InfoTip label={`${label}说明`} text={param.description} />}
                    {currentId && (
                      <button
                        type="button"
                        className={styles.iconGhost}
                        aria-label={`清除 ${label}`}
                        onClick={() => onPatchParams(
                          onlyKeysDelta([key], removeAndCompactAssetSlot([key], values, key, false)),
                        )}
                      >
                        <X size={13} strokeWidth={2} aria-hidden />
                      </button>
                    )}
                  </div>
                </div>

                {currentId ? (
                  <div className={styles.assetFrameFilled}>
                    <button
                      type="button"
                      className={styles.assetFrameThumbBtn}
                      aria-label={`更换 ${label}`}
                      onClick={() => setPicker({ mode: 'slot', key, acceptType: expectedType, isRefGroup: false })}
                    >
                      {asset && asset.mime.startsWith('image/') ? (
                        <img className={styles.assetThumbImg} src={assetUrl(asset, true)} alt={asset.filename || label} loading="lazy"
                          onLoad={event => {
                            if (key === 'first_frame') setFrameSize({ id: asset.id, w: event.currentTarget.naturalWidth, h: event.currentTarget.naturalHeight });
                          }} />
                      ) : (
                        <span className={styles.refMedia}>{asset?.filename || '已选素材'}</span>
                      )}
                    </button>
                    <div className={styles.assetFrameBtns}>
                      <button
                        type="button"
                        className={styles.libraryButton}
                        onClick={() => setPicker({ mode: 'slot', key, acceptType: expectedType, isRefGroup: false })}
                      >
                        <RefreshCw size={12} aria-hidden />换图
                      </button>
                      <button
                        type="button"
                        className="button secondary small"
                        onClick={() => slotUploadInputRefs.current[key]?.click()}
                      >
                        <Upload size={12} aria-hidden />上传
                      </button>
                    </div>
                  </div>
                ) : (
                  <div className={styles.assetFrameEmpty}>
                    <button
                      type="button"
                      className="button secondary small"
                      onClick={() => slotUploadInputRefs.current[key]?.click()}
                    >
                      <Upload size={13} aria-hidden />上传图片
                    </button>
                    {compatibleCount > 0 && (
                      <button
                        type="button"
                        className={styles.libraryButton}
                        onClick={() => setPicker({ mode: 'slot', key, acceptType: expectedType, isRefGroup: false })}
                      >
                        <Images size={13} aria-hidden />从图库选择
                      </button>
                    )}
                  </div>
                )}

                <input
                  ref={(node) => { slotUploadInputRefs.current[key] = node; }}
                  type="file"
                  hidden
                  accept={acceptAttr(expectedType)}
                  onChange={async (event) => {
                    const file = event.target.files?.[0];
                    event.target.value = '';
                    if (file) await uploadToSingleSlot(key, file);
                  }}
                />
              </div>
            );
          })}
        </div>
      )}

      {Boolean(values.first_frame && values.last_frame) && <button type="button" className={styles.libraryButton}
        onClick={() => onPatchParams({ first_frame: values.last_frame, last_frame: values.first_frame })}>⇄ 互换首尾帧</button>}
      {mismatch && onFitFrame && <div className={styles.presetNote}>
        首帧与视频方向不同，画面可能被裁切或拉伸。
        <button type="button" className={styles.libraryButton} onClick={() => onFitFrame(fw / fh)}>按首帧比例适配画幅</button>
      </div>}
      {activeUploads.length > 0 && (
        <div className={styles.assetUploadList}>
          {activeUploads.map(([name, progress]) => (
            <small className={styles.hint} key={name}>正在上传 {name}：{progress}%</small>
          ))}
        </div>
      )}

      {picker && (
        <div className={styles.dialogBackdrop} role="presentation" onClick={() => setPicker(null)}>
          <section
            className={`${styles.dialog} ${styles.assetPickerDialog}`}
            role="dialog"
            aria-modal="true"
            aria-label="选择参考图片"
            onClick={(event) => event.stopPropagation()}
          >
            <div className={styles.cardHead}>
              <h2>
                {picker.mode === 'refs-add'
                  ? `添加参考图（${filledRefs.length}/${multiRefGroup.length}）`
                  : '选择替换图片'}
              </h2>
              <div className={styles.assetGroupHeadActions}>
                {onManageAssets && (
                  <button
                    type="button"
                    className="button secondary small"
                    onClick={() => {
                      setPicker(null);
                      onManageAssets();
                    }}
                  >
                    <FolderOpen size={13} aria-hidden />管理素材
                  </button>
                )}
                <button
                  type="button"
                  className="button secondary small"
                  onClick={() => pickerUploadInputRef.current?.click()}
                >
                  <Upload size={13} aria-hidden />上传新图片
                </button>
                <button className={styles.iconGhost} type="button" aria-label="关闭" onClick={() => setPicker(null)}>
                  <X size={18} strokeWidth={1.6} aria-hidden />
                </button>
              </div>
            </div>
            {picker.mode === 'slot' && picker.isRefGroup && (
              <div className="actions">
                {onInsertPromptTag && <button type="button" className="button secondary" onClick={() => {
                  setPicker(null);
                  onInsertPromptTag(`<Picture ${refKeys.indexOf(picker.key) + 1}>`);
                }}>插入 @图{refKeys.indexOf(picker.key) + 1}</button>}
                <button type="button" className="button danger" onClick={() => {
                  removeRef(picker.key);
                  setPicker(null);
                }}>移除参考图</button>
              </div>
            )}
            <input
              ref={pickerUploadInputRef}
              type="file"
              hidden
              multiple={picker.mode === 'refs-add'}
              accept={acceptAttr(pickerAcceptType)}
              onChange={async (event) => {
                const selectedFiles = event.target.files;
                if (!selectedFiles?.length) return;
                if (picker.mode === 'refs-add') {
                  await uploadMultipleToRefs(selectedFiles);
                } else {
                  const file = selectedFiles[0];
                  if (picker.isRefGroup) {
                    await uploadMultipleToRefs([file], picker.key);
                  } else {
                    await uploadToSingleSlot(picker.key, file);
                  }
                  setPicker(null);
                }
                event.target.value = '';
              }}
            />

            {picker.mode === 'refs-add' && filledRefs.length === multiRefGroup.length &&
              <small role="status">参考图已满，点击已选图片可移除。</small>}
            {pickerAssets.length > 0 ? (
              <>
                <div className={styles.optionChips} role="group" aria-label="素材来源筛选">
                  {[
                    { id: 'all' as const, label: `全部 (${pickerAssets.length})` },
                    { id: 'generated' as const, label: `生成作品 (${generatedCount})` },
                    { id: 'uploaded' as const, label: `上传素材 (${uploadedCount})` },
                  ].map((tab) => (
                    <button
                      key={tab.id}
                      type="button"
                      className={styles.optionChip}
                      data-active={sourceFilter === tab.id || undefined}
                      aria-pressed={sourceFilter === tab.id}
                      onClick={() => setSourceFilter(tab.id)}
                    >
                      {tab.label}
                    </button>
                  ))}
                </div>
                {filteredPickerAssets.length > 0 ? (
                  <div className={styles.assetLibraryGrid}>
                    {filteredPickerAssets.map((asset) => {
                      const slotNum = picker.mode === 'refs-add' ? refSelectedMap.get(asset.id) : undefined;
                      const isCurrentSlot = picker.mode === 'slot' && String(values[picker.key] ?? '') === asset.id;
                      const selected = Boolean(slotNum || isCurrentSlot);
                      return (
                        <button
                          type="button"
                          key={asset.id}
                          className={styles.assetLibraryTile}
                          data-selected={selected || undefined}
                          disabled={picker.mode === 'refs-add' && !selected && filledRefs.length >= multiRefGroup.length}
                          title={asset.filename || asset.id}
                          onClick={() => {
                            if (picker.mode === 'refs-add') {
                              const existingEntry = multiRefGroup.find((item) => String(values[item.key] ?? '') === asset.id);
                              if (existingEntry) {
                                removeRef(existingEntry.key);
                              } else {
                                onPatchParams(
                                  onlyKeysDelta(refKeys, fillAssetSlots(refKeys, values, [asset.id])),
                                );
                              }
                            } else if (picker.isRefGroup) {
                              onPatchParams(
                                onlyKeysDelta(refKeys, fillAssetSlots(refKeys, values, [asset.id], picker.key)),
                              );
                              setPicker(null);
                            } else {
                              onPatchParams({ [picker.key]: asset.id });
                              setPicker(null);
                            }
                          }}
                        >
                          <span className={styles.assetLibraryThumb}>
                            {asset.mime.startsWith('image/') ? (
                              <img className={styles.assetLibraryImg} src={assetUrl(asset, true)} alt={asset.filename || '图片'} loading="lazy" decoding="async" />
                            ) : (
                              <span className={styles.refMedia}>{asset.filename || '素材'}</span>
                            )}
                            {slotNum && <span className={styles.assetSlotBadge}>#{slotNum}</span>}
                            {isCurrentSlot && (
                              <span className={styles.refCheck}><Check size={12} strokeWidth={2.4} aria-hidden /></span>
                            )}
                            {isGeneratedAsset(asset) && <span className={styles.assetOriginBadge}>作品</span>}
                          </span>
                          <small className={styles.assetLibraryName}>{asset.filename || '图片'}</small>
                        </button>
                      );
                    })}
                  </div>
                ) : (
                  <div className="empty">
                    <strong>该分类下暂无图片</strong>
                    <span>可切换到「全部」或点右上角上传新图片。</span>
                  </div>
                )}
              </>
            ) : (
              <div className="empty">
                <strong>当前项目还没有可选图片</strong>
                <span>点右上角「上传新图片」即可添加并自动填入槽位。</span>
              </div>
            )}

            {picker.mode === 'refs-add' && (
              <div className="actions" style={{ justifyContent: 'flex-end' }}>
                <button type="button" className="button small" onClick={() => setPicker(null)}>完成</button>
              </div>
            )}
          </section>
        </div>
      )}
    </div>
  );
}
