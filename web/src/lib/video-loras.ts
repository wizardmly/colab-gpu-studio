import type { GpuJob, LoraPick } from './gpu-api';
import { readWorkflowDraft, writeWorkflowDraft } from './workflow-draft';

export const h3Workflows = ['minimax-h3-i2v', 'minimax-h3-ref2v'];
export const supportsLoras = (key?: string) => h3Workflows.includes(key || '');

// The catalog describes trigger phrases in prose only. Both wallpaper variants share a prefix.
const wallpaper = 'live_wallpaper: Animate <Picture 1> with';
const triggers = new Map([
  ['camera-motion', 'camera motion,'],
  ['anime-motion', 'Anime-Motion'],
  ['live-wallpaper-r32', wallpaper],
  ['live-wallpaper-r64', wallpaper],
]);
export const triggerFor = (id: string) => triggers.get(id) || '';

export function insertTrigger(prompt: string, id: string) {
  const trigger = triggerFor(id);
  if (!trigger || prompt.toLowerCase().includes(trigger.toLowerCase())) return prompt;
  // Camera Motion and Live Wallpaper explicitly require a prefix.
  return id === 'anime-motion' ? [prompt.trimEnd(), trigger].filter(Boolean).join(' ')
    : trigger + ' ' + prompt.trimStart();
}

export type SelectedLora = LoraPick & { drive?: boolean };
export function restoreLoras(key: string | undefined, value: unknown): SelectedLora[] {
  const picks: SelectedLora[] = [];
  if (!supportsLoras(key) || !Array.isArray(value)) return picks;
  for (const item of value) {
    if (typeof item?.id !== 'string' || !item.id || picks.some(p => p.id === item.id)
      || !Number.isFinite(item.strength) || Math.abs(item.strength) > 3) continue;
    picks.push({ id: item.id, strength: item.strength, ...(item.drive ? { drive: true } : {}) });
    if (picks.length === 3) break;
  }
  return picks;
}

export function loraPayload(key: string, picks: SelectedLora[]) {
  const loras = restoreLoras(key, picks).map(({ id, strength }) => ({ id, strength }));
  return loras.length ? { loras } : {};
}

// Public job responses currently omit snapshot.loras. Keep a bounded history per user and project.
const historyKey = '$job-loras';
export function rememberLoras(user: string, project: string, ids: string[], picks: SelectedLora[]) {
  if (!picks.length || !ids.length) return;
  const rows = readWorkflowDraft(user, project, historyKey) || {};
  for (const id of ids) rows[id] = picks;
  writeWorkflowDraft(user, project, historyKey, Object.fromEntries(Object.entries(rows).slice(-180)));
}

export function jobLoras(user: string, job: GpuJob) {
  return restoreLoras(job.workflow_key, job.loras ?? readWorkflowDraft(user, job.project_id, historyKey)?.[job.id]);
}

export function forgetJobLoras(user: string, project: string, ids: Set<string>) {
  const rows = readWorkflowDraft(user, project, historyKey);
  if (!rows || !Object.keys(rows).some(id => ids.has(id))) return;
  for (const id of ids) delete rows[id];
  writeWorkflowDraft(user, project, historyKey, rows);
}
