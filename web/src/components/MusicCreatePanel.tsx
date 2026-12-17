import { useRef, useState, type ReactNode } from 'react';
import { AudioLines, Music, SlidersHorizontal, Text } from 'lucide-react';
import type { Attribution, GpuManifest } from '../lib/gpu-api';
import { composeMusicParams, languages, musicBudget, musicPayload, parseMusicParams, type MusicForm } from '../lib/music-params';
import { defaultParams, parameterKey, parameterList } from '../lib/ui-helpers';
import { coerceDraftValue } from '../lib/workflow-draft';
import ui from './MusicCreatePanel.module.css';

const stylePresets = [
  ['华语抒情', 'Mandarin pop ballad'],
  ['City Pop', '80s Japanese City Pop, funky bass'],
  ['Lo-Fi 轻音乐', 'chill Lo-Fi hip hop, vinyl crackle, Rhodes piano'],
  ['史诗配乐', 'cinematic orchestral strings, epic drums'],
  ['国风电音', 'guzheng, bamboo flute, modern electronic beat'],
];
const sections = ['Intro', 'Verse', 'Pre-Chorus', 'Chorus', 'Bridge', 'Outro'];
const keys = ['C', 'C#', 'D', 'Eb', 'E', 'F', 'F#', 'G', 'Ab', 'A', 'Bb', 'B']
  .flatMap(note => [note + ' major', note + ' minor']);

export function MusicEmpty({ isAdmin, onOpen }: { isAdmin: boolean; onOpen?: () => void }) {
  return <section className={ui.empty}>
    <Music size={30} aria-hidden />
    <h2>尚未启用音乐生成工作流</h2>
    <p>ACE Music V1 Flash 默认处于草稿状态。{isAdmin
      ? '请确认社区许可，完成首次冒烟测试后发布工作流。'
      : '请联系管理员确认社区许可，完成首次冒烟测试后发布工作流。'}</p>
    {isAdmin && onOpen && <button type="button" className="button" onClick={onOpen}>工作流 + 模型设置</button>}
  </section>;
}

function MusicCredit({ attribution }: { attribution?: Attribution }) {
  const { text, url } = attribution ?? {};
  if (typeof text === 'string' && text.trim() && typeof url === 'string'
    && /^https:\/\//i.test(url) && !/[\s\x00-\x1f\x7f]/.test(url)) {
    try {
      const link = new URL(url);
      if (link.protocol === 'https:' && !link.username && !link.password) {
        return <a href={url} target="_blank" rel="noopener noreferrer">{text}</a>;
      }
    } catch {
      // Invalid imported credits fall back to the built-in attribution.
    }
  }
  return <a href="https://acemusic.ai" target="_blank" rel="noopener noreferrer">Powered by ACE Music</a>;
}

type Params = Record<string, unknown>;
export type MusicDraft = { form: MusicForm; caption: string; lyrics: string };
export function MusicCreatePanel({ manifest, params: values, onChange, quantity, recent, sidebar, draftKey, drafts }: {
  manifest: GpuManifest;
  draftKey: string;
  drafts?: Map<string, MusicDraft>;
  params: Params;
  onChange: (params: Params) => void;
  quantity: ReactNode;
  recent?: ReactNode;
  sidebar?: ReactNode;
}) {
  const specs = Object.fromEntries(parameterList(manifest).map((spec, i) => [parameterKey(spec, i), spec]));
  const defaults = defaultParams(manifest);
  const params = { ...defaults, ...musicPayload(values, manifest) };
  // The disabled lyrics stay in this session, separate from presets and requests.
  const [edit, setEdit] = useState(() => drafts?.get(draftKey));
  const form = edit && edit.caption === params.caption && edit.lyrics === params.lyrics
    ? edit.form : parseMusicParams(params);
  const lyrics = useRef<HTMLTextAreaElement>(null);
  const budget = musicBudget(params);
  function update(delta: Partial<MusicForm>, fields?: Params) {
    const next = { ...form, ...delta };
    const payload = composeMusicParams(next, { ...params, ...fields });
    const draft = { form: next, caption: payload.caption, lyrics: payload.lyrics };
    setEdit(draft);
    if (next.instrumental) drafts?.set(draftKey, draft);
    else drafts?.delete(draftKey);
    onChange(musicPayload(payload, manifest));
  }
  function insert(tag: string) {
    const input = lyrics.current;
    if (!input) return;
    const before = form.lyrics.slice(0, input.selectionStart);
    const prefix = before + (before && !before.endsWith('\n') ? '\n' : '') + '[' + tag + ']\n';
    update({ lyrics: prefix + form.lyrics.slice(input.selectionEnd) });
    requestAnimationFrame(() => {
      input.focus();
      input.setSelectionRange(prefix.length, prefix.length);
    });
  }
  const duration = Number(params.duration);
  const durations = specs.duration ? [30, 60, 120, 180, 300, 600].filter(seconds =>
    coerceDraftValue(specs.duration, seconds) !== undefined) : [];
  const format = specs.output_format;
  const formats = format?.options ?? (Array.isArray(format?.choices) ? format.choices : Object.keys(format?.variants ?? {}));
  function numeric(key: string, label: string) {
    const spec = specs[key];
    if (!spec) return null;
    // The API accepts -1 as the random seed sentinel even when fixed seeds start at zero.
    const min = key === 'seed' && spec.default === -1 ? -1 : spec.min;
    return <label>{label}
      <input name={key} type="number" min={min} max={spec.max} step={spec.step ?? (spec.type === 'integer' ? 1 : 'any')}
        value={String(params[key] ?? '')}
        onChange={e => update({}, { [key]: e.target.value === '' ? '' : e.target.valueAsNumber })}
        onBlur={e => {
          if (!e.target.value || !e.target.validity.valid) update({}, { [key]: defaults[key] });
        }} />
    </label>;
  }
  return <>
    <section className={ui.editor} aria-label="歌曲创作">
      {specs.caption && <>
        <h2><AudioLines size={18} />音乐风格与编曲描述</h2>
        <textarea aria-label="音乐风格与编曲描述" rows={3} value={form.styleText}
          placeholder="描述曲风、情绪、乐器和编曲走向…" onChange={e => update({ styleText: e.target.value })} />
        <div className={ui.chips}>{stylePresets.map(([name, tag]) =>
          <button key={tag} type="button" onClick={() => {
            const existing = form.styleText.trim().replace(/[,，]+$/, '');
            if (!existing.toLowerCase().includes(tag.toLowerCase())) update({ styleText: [existing, tag].filter(Boolean).join(', ') });
          }}>+ {name}</button>)}</div>
      </>}
      {specs.lyrics && <>
        <div className={ui.heading}>
          <h2><Text size={17} />歌词</h2>
          <label><input type="checkbox" role="switch" checked={form.instrumental}
            onChange={e => update({ instrumental: e.target.checked })} />纯音乐 Instrumental</label>
        </div>
        <div className={ui.chips}>{sections.map(tag =>
          <button key={tag} type="button" disabled={form.instrumental} onClick={() => insert(tag)}>+ [{tag}]</button>)}</div>
        <textarea ref={lyrics} aria-label="歌词" rows={7} disabled={form.instrumental} value={form.lyrics}
          placeholder={'[Verse]\n在这里写下第一段歌词…\n\n[Chorus]'} onChange={e => update({ lyrics: e.target.value })} />
      </>}
      <div className={ui.foot}>
        <MusicCredit attribution={manifest?.attribution} />
        <span data-level={budget.exceeded ? 'error' : budget.warning ? 'warning' : undefined}>
          {budget.exceeded ? '请精简描述或歌词 · ' : budget.warning ? '接近上限 · ' : ''}{budget.length} / {budget.limit}
        </span>
      </div>
      {recent}
    </section>
    {sidebar ?? <aside className={ui.settings} aria-label="歌曲参数">
      <h2><SlidersHorizontal size={17} />歌曲参数</h2>
      {numeric('duration', '歌曲时长（秒）')}
      {durations.length > 0 && <div className={ui.options} role="group" aria-label="歌曲时长">
        {durations.map(seconds => <button type="button" key={seconds}
          aria-pressed={duration === seconds} onClick={() => update({}, { duration: seconds })}>
          {seconds < 60 ? '30秒' : seconds / 60 + '分'}
        </button>)}
      </div>}
      {specs.caption && <label>人声语言
        <select value={form.language} disabled={form.instrumental} onChange={e => update({ language: e.target.value })}>
          <option value="">自动识别</option>
          {languages.map(([code, label]) => <option key={code} value={code}>{label}</option>)}
        </select>
      </label>}
      {form.instrumental && <small>纯音乐模式无需人声语言，已保留歌词草稿。</small>}
      {formats.length > 0 && <>
        <div>输出格式</div>
        <div className={ui.options} role="group" aria-label="输出格式">
          {formats.map(option => {
            const { value, label } = typeof option === 'object' ? option : { value: option };
            return <button type="button" key={String(value)} aria-pressed={params.output_format === value}
              onClick={() => update({}, { output_format: value })}>
              {label || String(value).toUpperCase()}{value === format.default && ' · 推荐'}
            </button>;
          })}
        </div>
        {params.output_format === 'wav' && duration >= 300 && <small role="status">长音频 WAV 文件较大，传输耗时较长。</small>}
      </>}
      <div className={ui.row}>生成数量（首）{quantity}</div>
      <details>
        <summary>高级参数</summary>
        <div className={ui.advanced}>
          {numeric('steps', '采样步数')}
          {numeric('cfg', '引导强度 CFG')}
          {specs.caption && <label>BPM<input inputMode="numeric" placeholder="自动" value={form.bpm} maxLength={3}
            onChange={e => update({ bpm: e.target.value.replace(/\D/g, '') })} /></label>}
          {specs.caption && <label>调式<select value={form.keyscale} onChange={e => update({ keyscale: e.target.value })}>
            <option value="">自动</option>{keys.map(key => <option key={key}>{key}</option>)}
          </select></label>}
          {specs.use_abc && <label className={ui.abc}><input type="checkbox" checked={Boolean(params.use_abc)}
            onChange={e => update({}, { use_abc: e.target.checked })} />ABC 乐谱规划</label>}
          {numeric('loop_depth', '思考深度')}
          {numeric('seed', '随机种子（-1 随机）')}
        </div>
      </details>
    </aside>}
  </>;
}
