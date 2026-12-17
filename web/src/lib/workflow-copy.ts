import type { GpuWorkflow, GpuManifest } from './gpu-api';

/** Display names for stable workflow keys. Keys themselves are never renamed. */

type WorkflowLike = {
  workflow_key?: string;
  title?: string;
  description?: string;
  manifest?: { title?: string; description?: string } | null;
};

const FAMILY: Record<string, { title: string; usage: string }> = {
  'ace-music-v1-flash': {
    title: 'ACE Music V1 Flash 音乐生成',
    usage: '用风格描述和歌词生成完整歌曲，支持 30 种人声语言、纯音乐和最长 10 分钟的音频。',
  },
  'demo-mock': {
    title: '离线演示',
    usage: '不连接 Google、不扣费，只用来熟悉界面。生成的是示例图，不是真实作品。',
  },
  'krea2-moss-dual-t2i': {
    title: 'Krea-2 + MOSS 文生图',
    usage: '先用 Krea-2 快速构图，再用 MOSS 精修。适合要胶片或写实质感的图片，不用上传参考图。',
  },
  'moss-image-sft-t2i': {
    title: 'MOSS 文生图',
    usage: '只用文字生成一张图，不需要参考图。',
  },
  'minimax-h3-i2v': {
    title: '图生视频（首帧）',
    usage: '上传一张首帧图，生成带声音的短视频。尾帧可以不传。',
  },
  'minimax-h3-ref2v': {
    title: '多参考图生视频',
    usage: '上传参考图锁定人物和画风，生成带声音的短视频。至少需要第一张参考图。',
  },
};

function readable(value: unknown): string {
  const text = typeof value === 'string' ? value.trim() : '';
  if (!text || /^[a-z0-9_.-]+$/i.test(text)) return '';
  return text;
}

export function workflowTitle(workflow: WorkflowLike): string {
  return readable(workflow.manifest?.title) || readable(workflow.title) || FAMILY[workflow.workflow_key || '']?.title || workflow.workflow_key || '未命名工作流';
}

export function workflowUsage(workflow: WorkflowLike): string {
  return readable(workflow.manifest?.description) || readable(workflow.description) || FAMILY[workflow.workflow_key || '']?.usage || '';
}

export function workflowSearchText(workflow: WorkflowLike & { model_id?: string }): string {
  return [workflowTitle(workflow), workflowUsage(workflow), workflow.workflow_key, workflow.model_id].filter(Boolean).join(' ');
}

const isVideoKey = (key: string) => /i2v|video|ref2v|t2v/i.test(key);
export type CreationCategory = 'image' | 'video' | 'audio';

export const workflowCategory = (wf: Pick<GpuWorkflow, 'workflow_key' | 'modality' | 'manifest'>): CreationCategory => {
  const mod = String(wf.manifest?.modality || wf.modality || '').toLowerCase();
  if (mod === 'audio') return 'audio';
  if (mod === 'video') return 'video';
  if (mod === 'image') return 'image';
  if (/(ace-music|music|audio|song|t2m|t2a)/i.test(wf.workflow_key)) return 'audio';
  return isVideoKey(wf.workflow_key) ? 'video' : 'image';
};

export type WorkflowFamily = {
  key: string;
  modelId: string;
  items: GpuWorkflow[];
  category: CreationCategory;
};

export function groupWorkflowFamilies(workflows: GpuWorkflow[]): WorkflowFamily[] {
  const map = new Map<string, WorkflowFamily>();
  workflows.forEach((wf) => {
    if (workflowCategory(wf) === 'audio' && wf.state !== 'published') return;
    const fam = map.get(wf.workflow_key) || {
      key: wf.workflow_key,
      modelId: wf.model_id,
      items: [],
      category: workflowCategory(wf),
    };
    fam.items.push(wf);
    map.set(wf.workflow_key, fam);
  });
  map.forEach((fam) => fam.items.sort((a, b) =>
    String(b.workflow_version).localeCompare(String(a.workflow_version), undefined, { numeric: true }),
  ));
  return [...map.values()];
}

export function pickableWorkflows(fam: WorkflowFamily): GpuWorkflow[] {
  return fam.items.some((i) => i.state === 'published')
    ? fam.items.filter((i) => i.state === 'published')
    : fam.items;
}

export function pickPreferredFamily(families: WorkflowFamily[]): WorkflowFamily | undefined {
  return families.find((f) => pickableWorkflows(f).some((w) => w.active)) ?? families[0];
}

export function pickDefaultWorkflow(fam: WorkflowFamily): GpuWorkflow | undefined {
  const list = pickableWorkflows(fam);
  return list.find((i) => i.active) || list[0];
}

export function specBadgeText(manifest: GpuManifest | null | undefined): string {
  const spec = manifest?.compute_spec;
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) return '';
  const accelerator = typeof (spec as Record<string, unknown>).accelerator === 'string'
    ? String((spec as Record<string, unknown>).accelerator).toUpperCase()
    : '';
  return accelerator && accelerator !== 'NONE' ? accelerator : '';
}
