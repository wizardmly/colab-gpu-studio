import { workflowCategory } from './workflow-copy';
import type { GpuManifest, GpuWorkflow } from './gpu-api';
import { parameterKey, parameterList } from './ui-helpers';
import { coerceDraftValue } from './workflow-draft';

export const languages = [
  ['zh', '中文', 'Mandarin Chinese'], ['en', '英语', 'English'], ['ja', '日语', 'Japanese'],
  ['ko', '韩语', 'Korean'], ['es', '西班牙语', 'Spanish'], ['pt', '葡萄牙语', 'Portuguese'],
  ['fr', '法语', 'French'], ['de', '德语', 'German'], ['ru', '俄语', 'Russian'],
  ['it', '意大利语', 'Italian'], ['th', '泰语', 'Thai'], ['vi', '越南语', 'Vietnamese'],
  ['id', '印尼语', 'Indonesian'], ['sv', '瑞典语', 'Swedish'], ['pl', '波兰语', 'Polish'],
  ['ms', '马来语', 'Malay'], ['uk', '乌克兰语', 'Ukrainian'], ['ro', '罗马尼亚语', 'Romanian'],
  ['tl', '菲律宾语', 'Tagalog'], ['hu', '匈牙利语', 'Hungarian'], ['tr', '土耳其语', 'Turkish'],
  ['da', '丹麦语', 'Danish'], ['cs', '捷克语', 'Czech'], ['hi', '印地语', 'Hindi'],
  ['nl', '荷兰语', 'Dutch'], ['sr', '塞尔维亚语', 'Serbian'], ['af', '南非荷兰语', 'Afrikaans'],
  ['bg', '保加利亚语', 'Bulgarian'], ['no', '挪威语', 'Norwegian'], ['el', '希腊语', 'Greek'],
] as const;

export function isMusicWorkflow(workflow: GpuWorkflow) {
  if (workflow.workflow_key === 'ace-music-v1-flash') return true;
  if (workflowCategory(workflow) !== 'audio') return false;
  const names = parameterList(workflow.manifest ?? null).map(parameterKey);
  return names.includes('caption') && names.includes('lyrics') && names.every(key => fields.includes(key));
}

type Params = Record<string, unknown>;
const fields = ['caption', 'lyrics', 'duration', 'output_format', 'steps', 'cfg', 'use_abc', 'loop_depth', 'seed'];
export function musicPayload(params: Params, manifest?: GpuManifest | null) {
  const keys = manifest ? parameterList(manifest).map(parameterKey) : fields;
  return Object.fromEntries(fields.filter(k => keys.includes(k) && params[k] !== undefined).map(k => [k, params[k]]));
}

export interface MusicForm {
  styleText: string;
  lyrics: string;
  instrumental: boolean;
  language: string;
  bpm: string;
  keyscale: string;
}

// Only parse our final line. A free-form caption may already mention a tempo or key.
export function composeMusicParams(form: MusicForm, baseParams: Params = {}) {
  const language = languages.find(([code]) => code === form.language);
  const tags = [
    !form.instrumental && language && `${language[2]} vocals`,
    form.bpm && `${form.bpm} BPM`,
    form.keyscale && `Key: ${form.keyscale}`,
  ].filter(Boolean);
  return {
    ...musicPayload(baseParams),
    caption: form.styleText + (tags.length ? '\nArrangement: ' + tags.join(', ') : ''),
    lyrics: form.instrumental ? '[Instrumental]' : form.lyrics,
  };
}

export function parseMusicParams(params: Params) {
  const caption = String(params.caption ?? '');
  const lyrics = String(params.lyrics ?? '');
  const instrumental = lyrics.trim() === '[Instrumental]';
  const split = caption.lastIndexOf('\nArrangement: ');
  const tags = split < 0 ? '' : caption.slice(split + '\nArrangement: '.length);
  const language = languages.find(([, , name]) => tags.startsWith(name + ' vocals'))?.[0] ?? '';
  const bpm = tags.match(/(?:^|, )(\d+) BPM(?:, |$)/)?.[1] ?? '';
  const keyscale = tags.match(/(?:^|, )Key: (.*)$/)?.[1] ?? '';
  const form = {
    styleText: split < 0 ? caption : caption.slice(0, split), lyrics: instrumental ? '' : lyrics,
    instrumental, language, bpm, keyscale,
  };
  if (composeMusicParams(form).caption !== caption) {
    Object.assign(form, { styleText: caption, language: '', bpm: '', keyscale: '' });
  }
  return { ...musicPayload(params), ...form };
}

export function musicBudget(params: Params) {
  // "# Caption\n" + "\n\n# Lyric\n" + "\n"
  const lyrics = String(params.lyrics ?? '');
  const length = String(params.caption ?? '').length + (lyrics.trim() ? lyrics : '[Instrumental]').length + 21;
  return { length, limit: 4096, warning: length > 3800, exceeded: length > 4096 };
}

export function sanitizeMusicReuseParams(raw: Params, manifest?: GpuManifest | null): Params {
  const allowed = musicPayload(raw, manifest);
  const result: Params = {};
  const specs = parameterList(manifest ?? null);
  if (!specs.length) Object.assign(result, allowed);
  specs.forEach((spec, index) => {
    const key = parameterKey(spec, index);
    if (allowed[key] === undefined || !fields.includes(key)) return;
    const value = coerceDraftValue(spec, allowed[key]);
    if (value !== undefined) result[key] = value;
  });
  // Preserve the complete text for editing. Over-budget drafts cannot be submitted.
  if (!manifest || specs.some((spec, index) => parameterKey(spec, index) === 'seed')) result.seed = -1;
  return result;
}
