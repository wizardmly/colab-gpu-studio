import { useMemo, useRef, useState } from 'react';
import type { GalleryAsset, GpuManifest, GpuParameter } from '../lib/gpu-api';
import { videoDurationPresets } from '../lib/colab-studio';
import { friendlyHint, friendlyLabel, MODE_HELP, modeHelp } from '../lib/labels';
import { InfoTip } from './ui';
import styles from '../gpu.module.css';

export type ParamSection = 'assets' | 'options' | 'advanced';

type Props = {
  workflowKey?: string;
  manifest?: GpuManifest | null;
  values: Record<string, unknown>;
  assets: GalleryAsset[];
  uploadProgress: Record<string, number>;
  onChange: (key: string, value: unknown) => void;
  onUpload: (file: File) => Promise<GalleryAsset | null | void>;
  /** 已由别处处理的字段（提示词、宽高），这里不再渲染，避免重复。 */
  excludeKeys?: string[];
  /** assets=素材文件；options=常用选项（时长/模式/画风解码等，直接展示）；advanced=其余全部（默认折叠）。 */
  section: ParamSection;
};

type Entry = { param: GpuParameter; key: string };

export function parametersOf(manifest?: GpuManifest | null): GpuParameter[] {
  const raw = manifest?.parameters;
  if (Array.isArray(raw)) return raw;
  if (!raw || typeof raw !== 'object') return [];
  return Object.entries(raw).map(([key, parameter]) => {
    const normalized = parameter as GpuParameter;
    return { ...normalized, key, id: normalized.id || key };
  });
}

function keyOf(parameter: GpuParameter, index: number) {
  return parameter.key || parameter.id || parameter.name || `parameter_${index + 1}`;
}

function optionOf(option: unknown): { value: string; label: string } {
  if (typeof option === 'object' && option !== null && 'value' in option) {
    return {
      value: String(option.value),
      label: 'label' in option && option.label ? String(option.label) : String(option.value),
    };
  }
  return { value: String(option), label: String(option) };
}

export function initialValue(parameter: GpuParameter): unknown {
  if (parameter.default !== undefined) return parameter.default;
  if (parameter.widget === 'checkbox' || parameter.type === 'boolean') return false;
  if (parameter.type === 'integer' || parameter.type === 'number' || parameter.widget === 'number') return parameter.min ?? 0;
  return '';
}

function widgetOf(parameter: GpuParameter): string {
  const hasOptions = Boolean(parameter.options?.length);
  return (
    parameter.widget ||
    (parameter.type === 'text' ? 'textarea'
      : parameter.type === 'boolean' ? 'checkbox'
      : parameter.type === 'integer' || parameter.type === 'number' ? 'number'
      : ['image', 'video', 'audio', 'file'].includes(parameter.type) ? 'file'
      : hasOptions ? 'select'
      : 'text')
  );
}

const TECH_KEYS = /(^|_)(steps?|seed|cfg|cfg_scale|sampler|sampler_name|scheduler|denoise|clip_skip|negative|strength|weight|vae)(_|$)/i;
const COMMON_KEYS = /(^|_)(mode|duration|seconds|length|quality|fps)(_|$)/i;

function isFrameCount({ key, param }: Entry) {
  return key === 'length' && widgetOf(param) === 'number' && Number(param.max) >= 60;
}

/** 使用表单的真实选项标签，避免模型切换后仍显示上一工作流的单位。 */
export function optionSummary(entries: Entry[], values: Record<string, unknown>, audio = false) {
  return entries.flatMap(({ param, key }) => {
    const current = values[key] ?? initialValue(param);
    if (audio && /^(duration|seconds|length)$/.test(key)) return [`${current} 秒`];
    if (isFrameCount({ key, param })) return Number(current) > 0 ? [`约 ${Math.max(1, Math.round(Number(current) / 24))} 秒`] : [];
    const option = param.options?.map(optionOf).find(item => item.value === String(current));
    if (!option) return [];
    return [option.label === option.value && /(^|_)mode$/i.test(key) ? modeHelp(current)?.name || option.label : option.label];
  });
}

/** 把参数分成素材、常用选项和高级参数。 */
export function splitParams(manifest: GpuManifest | null | undefined, excludeKeys: string[] = []) {
  const assets: Entry[] = [];
  const options: Entry[] = [];
  const advanced: Entry[] = [];
  parametersOf(manifest).forEach((param, index) => {
    const key = keyOf(param, index);
    if (excludeKeys.includes(key)) return;
    const widget = widgetOf(param);
    const flaggedAdvanced = Boolean(param.advanced) || param.group === 'advanced';
    if (widget === 'file') assets.push({ param, key });
    else if (!flaggedAdvanced && (key === 'video_vae' || !TECH_KEYS.test(key)) && (widget === 'select' || (COMMON_KEYS.test(key) && widget === 'number'))) options.push({ param, key });
    else advanced.push({ param, key });
  });
  options.sort((a, b) => Number(isFrameCount(b)) - Number(isFrameCount(a)));
  return { assets, options, advanced };
}

export function typicalMinutes(manifest: GpuManifest | null | undefined, values: Record<string, unknown>) {
  for (const [i, p] of parametersOf(manifest).entries()) {
    const table = p.typical_minutes;
    if (!table || typeof table !== 'object') continue;
    const minutes = Number((table as Record<string, unknown>)[String(values[keyOf(p, i)] ?? p.default)]);
    if (minutes > 0) return minutes;
  }
  return Number(manifest?.typical_minutes) || null;
}

export function GpuParamForm({ workflowKey, manifest, values, assets, uploadProgress, onChange, onUpload, excludeKeys = [], section }: Props) {
  const inputRefs = useRef<Record<string, HTMLInputElement | null>>({});
  const [customNumeric, setCustomNumeric] = useState<Record<string, boolean>>({});
  const entries = useMemo(() => splitParams(manifest, excludeKeys)[section], [manifest, excludeKeys, section]);
  if (!entries.length) return null;
  const style = parametersOf(manifest).find((p, i) => keyOf(p, i) === 'style_preset');
  const presetActive = workflowKey === 'krea2-moss-dual-t2i' && style && (values.style_preset ?? style.default) !== 'custom';
  const locked = (key: string) => Boolean(presetActive && /^(rebalance_preset$|lora_krea_|lora_moss_realism$)/.test(key));
  const minutes = typicalMinutes(manifest, values);

  function renderField({ param: parameter, key }: Entry) {
    const isDurationField = manifest?.modality !== 'audio' && isFrameCount({ param: parameter, key });
    const label = isDurationField ? '视频时长' : key === 'mode' ? '生成模式' : key === 'video_vae' ? '画风解码' : friendlyLabel(key, parameter.label || parameter.name || key);
    const current = values[key] === undefined ? initialValue(parameter) : values[key];
    const options = (parameter.options || []).map(optionOf);
    const widget = widgetOf(parameter);
    const hasRange = parameter.min !== undefined || parameter.max !== undefined;
    const hint = parameter.description || friendlyHint(key);
    const isMode = /(^|_)mode$/i.test(key);
    const selectedHelp = isMode ? modeHelp(current) : undefined;
    const durationPresets = isDurationField
      ? videoDurationPresets(Number(parameter.min ?? 22), Number(parameter.max), Number(parameter.step || 1), 24)
      : [];
    const frameValue = Number(current) || Number(parameter.min ?? 22);
    const matchedDuration = durationPresets.find((item) => item.frames === frameValue);
    const showCustomDuration = isDurationField && (Boolean(customNumeric[key]) || (durationPresets.length > 0 && !matchedDuration));
    const useChipSelect = widget === 'select' && !isMode && options.length >= 2 && options.length <= 6;
    const isSeed = key === 'seed' && Number(parameter.default) === -1;
    const slider = !isSeed && parameter.min != null && parameter.max != null
      && parameter.max > parameter.min && parameter.max - parameter.min <= 1000;
    const help = hint || selectedHelp?.text;
    const hasModeHelp = isMode && options.some((o) => MODE_HELP[o.value.toLowerCase()]);

    return (
      <fieldset className={styles.paramField} key={key} disabled={locked(key)}>
        <div className={styles.paramLabel}>
          {useChipSelect || (isDurationField && !showCustomDuration) ? (
            <span className={styles.paramLabelText}>
              {label}
              {parameter.required && <b className={styles.requiredMark} aria-label="必填">*</b>}
            </span>
          ) : (
            <label htmlFor={`gpu-${key}`}>
              {label}
              {parameter.required && <b className={styles.requiredMark} aria-label="必填">*</b>}
            </label>
          )}
          <span className={styles.paramLabelRight}>
            {(isMode || key === 'style_preset') && minutes && <small>约 {minutes} 分钟</small>}
            {isDurationField ? (
              <small className="muted">约 {Math.max(1, Math.round(frameValue / 24))} 秒（{frameValue} 帧）</small>
            ) : (
              hasRange && <small className="muted">范围 {parameter.min ?? 0} ~ {parameter.max ?? '∞'}</small>
            )}
            {help && !hasModeHelp && <InfoTip label={`${label}说明`} text={help} />}
            {hasModeHelp && (
              <InfoTip
                label={`${label}说明`}
                text={<>{hint && <span>{hint}</span>}{options.filter((o) => MODE_HELP[o.value.toLowerCase()]).map((o) => (
                  <span key={o.value} className={styles.tipLine}><b>{MODE_HELP[o.value.toLowerCase()].name}</b>：{MODE_HELP[o.value.toLowerCase()].text}</span>
                ))}</>}
              />
            )}
          </span>
        </div>

        {widget === 'textarea' ? (
          <textarea id={`gpu-${key}`} value={String(current ?? '')} rows={2} onChange={(e) => onChange(key, e.target.value)} />
        ) : useChipSelect ? (
          <div id={`gpu-${key}`} className={styles.optionChips} role="group" aria-label={label}>
            {options.map((option) => {
              const active = String(current ?? '') === option.value;
              const chipLabel = option.label !== option.value
                ? option.label
                : (modeHelp(option.value) && isMode ? modeHelp(option.value)!.name : option.label);
              return (
                <button
                  key={option.value}
                  type="button"
                  className={styles.optionChip}
                  data-active={active || undefined}
                  aria-pressed={active}
                  onClick={() => onChange(key, option.value)}
                >
                  {chipLabel}
                </button>
              );
            })}
          </div>
        ) : widget === 'select' ? (
          <select id={`gpu-${key}`} value={String(current ?? '')} onChange={(e) => onChange(key, e.target.value)}>
            {!options.some((o) => o.value === String(current ?? '')) && <option value="">请选择</option>}
            {options.map((option) => (
              <option key={option.value} value={option.value}>{modeHelp(option.value) && isMode && option.label === option.value ? `${modeHelp(option.value)!.name}（${option.value}）` : option.label}</option>
            ))}
          </select>
        ) : widget === 'checkbox' ? (
          <label className={styles.checkRow}>
            <input id={`gpu-${key}`} type="checkbox" checked={Boolean(current)} onChange={(e) => onChange(key, e.target.checked)} />
            <span>开启</span>
          </label>
        ) : isDurationField ? (
          <div className={styles.railGroup}>
            <div className={styles.durationOptions} role="group" aria-label={label}>
              {durationPresets.map((preset) => {
                const active = !showCustomDuration && matchedDuration?.frames === preset.frames;
                return (
                  <button
                    key={preset.frames}
                    type="button"
                    className={styles.optionChip}
                    data-active={active || undefined}
                    aria-pressed={active}
                    onClick={() => {
                      setCustomNumeric((prev) => ({ ...prev, [key]: false }));
                      onChange(key, preset.frames);
                    }}
                  >
                    {preset.label}
                  </button>
                );
              })}
              <button
                type="button"
                className={styles.optionChip}
                data-active={showCustomDuration || undefined}
                aria-pressed={showCustomDuration}
                onClick={() => setCustomNumeric((prev) => ({ ...prev, [key]: true }))}
              >
                自定义
              </button>
            </div>
            {showCustomDuration && (
              <input
                id={`gpu-${key}`}
                type="number"
                inputMode="numeric"
                value={String(current ?? '')}
                min={parameter.min}
                max={parameter.max}
                step={parameter.step || 1}
                onChange={(e) => onChange(key, e.target.value === '' ? '' : Number.parseInt(e.target.value, 10))}
              />
            )}
          </div>
        ) : widget === 'number' ? (
          <div className={styles.numberPair}>
            {isSeed && <button type="button" className={styles.optionChip} aria-pressed={current === -1}
              onClick={() => onChange(key, current === -1 ? Math.max(0, parameter.min ?? 0) : -1)}>
              {current === -1 ? '随机（-1） · 改为固定种子' : '固定种子 · 改为随机'}
            </button>}
            {slider && <input type="range" aria-label={`${label}滑块`} min={parameter.min} max={parameter.max}
              step={parameter.step || (parameter.type === 'integer' ? 1 : 0.01)}
              value={Number(current)} onChange={event => onChange(key, Number(event.target.value))} />}
            {(!isSeed || current !== -1) && <input
              id={`gpu-${key}`}
              type="number"
              inputMode="decimal"
              value={String(current ?? '')}
              min={parameter.min}
              max={parameter.max}
              step={parameter.step || (parameter.type === 'integer' ? 1 : 'any')}
              onChange={(e) => onChange(key, e.target.value === '' ? '' : parameter.type === 'integer' ? Number.parseInt(e.target.value, 10) : Number(e.target.value))}
            />}
          </div>
        ) : widget === 'file' ? (
          <div className={styles.fileControl}>
            <select id={`gpu-${key}`} value={String(current ?? '')} onChange={(e) => onChange(key, e.target.value)}>
              <option value="">从素材库选择…</option>
              {assets
                .filter((asset) => !parameter.type || parameter.type === 'file' || asset.mime.startsWith(`${parameter.type}/`))
                .map((asset) => <option key={asset.id} value={asset.id}>{asset.filename || asset.id}</option>)}
            </select>
            <button type="button" className="button secondary" onClick={() => inputRefs.current[key]?.click()}>上传</button>
            <input
              ref={(node) => { inputRefs.current[key] = node; }}
              type="file"
              hidden
              accept={parameter.type === 'image' ? 'image/*' : parameter.type === 'video' ? 'video/*' : parameter.type === 'audio' ? 'audio/*,.flac' : undefined}
              onChange={async (event) => {
                const file = event.target.files?.[0];
                event.target.value = '';
                if (!file) return;
                const uploaded = await onUpload(file);
                if (uploaded && typeof uploaded === 'object' && 'id' in uploaded) {
                  onChange(key, uploaded.id);
                }
              }}
            />
            {Object.entries(uploadProgress).map(([name, progress]) => (
              <small className={styles.hint} key={name}>正在上传 {name}：{progress}%</small>
            ))}
          </div>
        ) : (
          <input id={`gpu-${key}`} type="text" value={String(current ?? '')} onChange={(e) => onChange(key, e.target.value)} />
        )}

      </fieldset>
    );
  }

  return <div className={styles.paramList}>
    {entries.some(({ key }) => locked(key)) && <div className={styles.presetNote}>
      当前由风格预设自动控制，切换为「自定义 LoRA」即可手动微调
      <button type="button" className="button secondary small" onClick={() => onChange('style_preset', 'custom')}>切换为自定义 LoRA</button>
    </div>}
    {entries.map(renderField)}
  </div>;
}
