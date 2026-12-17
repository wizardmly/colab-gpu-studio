import type { GalleryAsset, GpuJob, GpuWorkflow } from './gpu-api';
import { parameterKey, parameterList } from './ui-helpers';
import { workflowCategory, workflowTitle } from './workflow-copy';
import { promptKeyOf } from './workflow-draft';

export type GallerySort = 'newest' | 'oldest' | 'largest';

export function sourceId(asset: GalleryAsset) {
  return asset.source_job_id || asset.gpu_job_id || '';
}

export function describeJob(job: GpuJob, workflows: GpuWorkflow[]) {
  const wf = workflows.find(item => item.workflow_key === job.workflow_key && String(item.workflow_version) === String(job.workflow_version));
  const params = { ...job.params, ...job.resolved_params };
  const fields = parameterList(wf?.manifest ?? null);
  const prompt = String(params[promptKeyOf(Object.keys(params)) || 'prompt'] ?? '').trim();
  function optionLabel(key: string) {
    const param = fields.find((p, i) => parameterKey(p, i) === key);
    const value = params[key] ?? param?.default;
    const option = param?.options?.find(o => typeof o === 'object' && String(o.value) === String(value));
    return typeof option === 'object' && option.label ? option.label : String(value ?? '');
  }
  const category = workflowCategory(wf ?? { workflow_key: job.workflow_key || '' });
  const summary = category === 'audio' ? [
    prompt.replace('\nArrangement: ', ' · '), String(params.lyrics ?? '').trim().slice(0, 80),
    params.duration && `${params.duration} 秒`, optionLabel('output_format').toUpperCase(),
  ].filter(Boolean).join(' · ') : prompt;
  return {
    prompt: summary, caption: category === 'audio' ? prompt : undefined, category, title: workflowTitle(wf ?? job),
    style: optionLabel('style_preset'), mode: optionLabel('mode'),
    seed: String(job.resolved_seed ?? params.seed ?? ''),
  };
}

export function searchGallery(assets: GalleryAsset[], jobs: Map<string, ReturnType<typeof describeJob>>, query: string, sort: GallerySort) {
  const needle = query.trim().toLowerCase();
  return assets.filter(asset => {
    if (!needle) return true;
    const job = jobs.get(sourceId(asset));
    return [asset.filename, asset.source_job_id, asset.gpu_job_id, job?.prompt, job?.title]
      .some(value => value?.toLowerCase().includes(needle));
  }).sort((a, b) => {
    if (sort === 'largest' && (a.size || 0) !== (b.size || 0)) return (b.size || 0) - (a.size || 0);
    const chronological = (Date.parse(a.created_at || '') || 0) - (Date.parse(b.created_at || '') || 0);
    return sort === 'oldest' ? chronological : -chronological;
  });
}
