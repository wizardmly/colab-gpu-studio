import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { build } from 'esbuild';

// Exercise task and instance rendering as well as the shared labels, without network or GPU calls.
const { outputFiles } = await build({
  stdin: { contents: `
    import { createElement } from 'react';
    import { renderToStaticMarkup } from 'react-dom/server';
    import { AudioPlayerProvider } from './src/components/AudioPlayerProvider';
    import { AudioTrackCard } from './src/components/AudioTrackCard';
    import { MusicCreatePanel } from './src/components/MusicCreatePanel';
    import { Studio } from './src/App';
    import { CreatePanel } from './src/pages/CreatePage';
    import { TasksPanel } from './src/pages/JobsPage';
    import { JobHistoryDetails } from './src/components/JobHistoryDetails';
    import { InstanceCenter } from './src/components/InstanceCenter';
    import { taskStatusNote } from './src/lib/job-detail-copy';
    import { gpuLabel, canRetainJobInstance } from './src/lib/gpu-label';
    import { rankColabGpuSpecs } from './src/lib/colab-check';
    module.exports = { gpuLabel, canRetainJobInstance, taskStatusNote, rankColabGpuSpecs,
      renderStudio() { return renderToStaticMarkup(createElement(Studio, {
        initialUser: { id: 'owner', username: 'admin', role: 'admin' },
      })); },
      renderCreate(category, workflows) { return renderToStaticMarkup(createElement(CreatePanel, {
        projectId: 'example', category, workflows, workflowId: workflows[0]?.id || '', modelId: workflows[0]?.model_id || '',
        models: [], presets: [], settings: null, manifest: workflows[0]?.manifest || null, params: {}, setParams() {},
        gallery: [], selectedAssets: [], setSelectedAssets() {}, uploadProgress: {}, async onUpload() { return null; },
        setModelId() {}, setWorkflowId() {}, runtime: 'mock', setRuntime() {}, maxRuntime: 30, setMaxRuntime() {},
        runtimeCap: 30, runtimeError: '', timeoutRisk: '', batchCount: 1, setBatchCount() {}, batchMode: 'smart',
        setBatchMode() {}, runtimeChoice: { accountId: '', instanceId: '', lifecycle: 'smart', retainIdleMinutes: 15, queueMode: 'queue' },
        accounts: [], instances: [], onRuntimeChoiceChange() {}, loading: '', error: '', onSubmit() {}, onApplyPreset() {}, onSavePreset() {},
      })); },
      renderDetails(job) { return renderToStaticMarkup(createElement(JobHistoryDetails, { job, live: true })); },
      renderInstances(instances) { return renderToStaticMarkup(createElement(InstanceCenter, {
        instances, onContinue() {}, onOpenWorkbench() {}, onRefresh() {}
      })); },
      music() { return renderToStaticMarkup(createElement(MusicCreatePanel, {
        manifest: { parameters: { caption: { type: 'string' }, lyrics: { type: 'string' } } }, params: {}
      })); },
      track(asset) {
        return renderToStaticMarkup(createElement(AudioPlayerProvider, { projectId: 'example' },
          createElement(AudioTrackCard, { asset })));
      },
      render(job, gallery = []) {
      return renderToStaticMarkup(createElement(TasksPanel, {
        jobs: [job], gallery, error: '', refreshing: false,
         onRefresh() {}, onCancel() {}, onRetry() {}, onDetail() {}, onRetain() {},
         async onArchive() {}, async onRelease() {}
      }));
    }};
  `, resolveDir: process.cwd(), loader: 'tsx' },
  bundle: true, platform: 'node', format: 'cjs', write: false, outfile: 'gpu-check.cjs',
  external: ['react', 'react-dom/server'], loader: { '.css': 'empty' }, define: { 'import.meta.env': '{}' },
});
const module = { exports: {} };
new Function('require', 'module', 'exports', outputFiles[0].text)(createRequire(import.meta.url), module, module.exports);
const { gpuLabel, canRetainJobInstance, taskStatusNote, render, renderDetails, renderInstances } = module.exports;
const { rankColabGpuSpecs } = module.exports;
const spec = (accelerator, shape = 'SHAPE_STANDARD', eligible = true, variant = 'VARIANT_GPU') => ({
  key: { variant, accelerator, shape }, eligible,
});
const machineList = [spec('NONE', 'SHAPE_STANDARD', true, 'VARIANT_CPU'), spec('L4'),
  spec('A100', 'SHAPE_HIGHMEM'), spec('T4', 'SHAPE_HIGHMEM'), spec('L4'), spec('T4', 'SHAPE_STANDARD', false)];
assert.deepEqual(rankColabGpuSpecs(machineList), machineList.slice(1, 4));
assert.deepEqual(rankColabGpuSpecs(machineList, machineList[3].key), [machineList[3]]);
assert.deepEqual(rankColabGpuSpecs(machineList, spec('T4').key), []);
const base = { id: 'test', project_id: 'example', provider: 'colab', state: 'completed',
  instance_id: 'instance', instance_state: 'deleted', runtime_deleted: true,
  runtime_spec_requested: { accelerator: 'L4' } };
const song = { ...base, workflow_key: 'ace-music-v1-flash', output_asset_ids: ['track'] };
const asset = { id: 'track', mime: 'audio/flac', project_id: base.project_id, source_job_id: base.id };
for (const gallery of [[], [asset]]) {
  const html = render(song, gallery);
  assert.match(html, /播放 track/);
  assert.doesNotMatch(html, /thumbnail/);
}
assert.match(module.exports.music(), /href="https:\/\/acemusic\.ai"/);
const track = module.exports.track(asset);
assert.match(track, /href="https:\/\/acemusic\.ai" target="_blank" rel="noopener noreferrer">Powered by ACE Music<\/a>/);
assert.match(track, /<audio preload="none"/);
assert.doesNotMatch(track, /src=|thumbnail/);
assert.match(track, /--:--/);
assert.match(track, /本地热缓存/);
const drive = module.exports.track({ ...asset, duration_seconds: 123, local_state: 'evicted' });
assert.match(drive, /Drive 流式回源/);
assert.match(drive, /02:03/);
assert.equal(gpuLabel(base), '申请 GPU：L4（未实测）');
assert.equal(gpuLabel({ ...base, gpu_reported: 'NVIDIA A100-SXM4-40GB' }), '实测 GPU：NVIDIA A100-SXM4-40GB');
assert.equal(gpuLabel({ provider: 'mock' }), '模拟 GPU');
assert.equal(gpuLabel({ prep: true }), 'CPU 预热');
assert.equal(canRetainJobInstance(base), false);
assert.equal(canRetainJobInstance({ ...base, instance_state: 'unknown', runtime_deleted: false }), false);
assert.doesNotMatch(render(base), /保留这台机器|等待分配机器|GPU 未确认/);
assert.doesNotMatch(render({ ...base, retained_until: '2099-01-01' }), /已保留|保留这台机器/);
assert.match(render({ ...base, instance_state: 'busy', runtime_deleted: false }), /保留这台机器/);
const cancelled = render({ ...base, state: 'cancelled', instance_id: null, instance_state: null });
assert.match(cancelled, /未分配机器/);
assert.doesNotMatch(cancelled, /等待分配机器|保留这台机器/);
const waitingPrep = { ...base, state: 'waiting_for_capacity', instance_id: null, instance_state: null,
  awaiting_prep: true, prep_job_id: 'cpu-prep', cache_prep: {
    id: 'cpu-prep', project_id: 'example', prep: true, state: 'running', stage: 'prep_weights',
    runtime_logs: { collected_at: 100, worker: 'model-download 50%' },
    poll_retry_count: 2, poll_last_error: 'Colab kernel inspect HTTP 403',
  } };
assert.match(render(waitingPrep), /准备缓存/);
assert.match(render(waitingPrep), /缓存完成后申请 GPU/);
assert.doesNotMatch(render(waitingPrep), /等待分配机器|排队等待中|申请 GPU：/);
assert.match(taskStatusNote(waitingPrep), /CPU.*缓存.*GPU/);
assert.match(renderDetails(waitingPrep), /CPU 缓存任务/);
assert.match(renderDetails(waitingPrep), /准备模型权重/);
assert.match(renderDetails(waitingPrep), /model-download 50%/);
assert.match(renderDetails(waitingPrep), /HTTP 403/);
assert.doesNotMatch(render({ ...waitingPrep, state: 'cancelled' }), /CPU 准备缓存|缓存完成后申请 GPU/);
const failedWithInstance = { ...base, state: 'failed', runtime_deleted: false, instance_state: 'unknown' };
assert.match(render(failedWithInstance), /归档<\/button>/);
assert.match(render(failedWithInstance), /释放关联实例<\/button>/);
assert.doesNotMatch(render({ ...failedWithInstance, instance_state: 'deleted' }), /释放关联实例<\/button>/);
assert.doesNotMatch(render({ ...failedWithInstance, instance_id: null }), /释放关联实例<\/button>/);
assert.doesNotMatch(render({ ...failedWithInstance, archived_at: '2026-11-17T20:00:00Z' }), /<article/);
assert.doesNotMatch(render({ ...failedWithInstance, state: 'running' }), /归档<\/button>/);
const released = { id: 'released', instance_label: 'released-machine', state: 'deleted', retained_until: '2099-01-01' };
const instanceRows = [released, ...['busy', 'retained_idle', 'releasing', 'unknown', 'cleanup_pending', 'quarantined'].map((state) => ({
  id: state, state, instance_label: `${state}-machine`,
}))];
const currentInstances = renderInstances(instanceRows);
assert.match(currentInstances, /aria-pressed="true">当前<\/button>/);
assert.doesNotMatch(currentInstances, /released-machine/);
for (const row of instanceRows.slice(1)) assert.ok(currentInstances.includes(row.instance_label));
for (const state of ['unknown', 'cleanup_pending', 'quarantined']) {
  const markup = renderInstances([{ id: state, state }]);
  const card = markup.slice(markup.indexOf('<article'));
  assert.doesNotMatch(card, />续用<|>停止<|>保留<\/button>/);
}
assert.match(renderInstances([released]), /当前没有实例/);
assert.match(renderInstances([released]), /查看历史实例/);
assert.doesNotMatch(renderInstances([]), /查看历史实例/);
const studioHtml = module.exports.renderStudio();
assert.match(studioHtml, /aria-label="工作区导航"/);
assert.match(studioHtml, /navGroupLabel">创作<\/div>[\s\S]*data-modality="image"[^>]*aria-current="page"[^>]*>[\s\S]*图片生成[\s\S]*data-modality="video"[^>]*>[\s\S]*视频生成[\s\S]*data-modality="audio"[^>]*>[\s\S]*音乐生成[\s\S]*navGroupLabel">管理<\/div>[\s\S]*作品[\s\S]*任务[\s\S]*打开设置[\s\S]*退出登录/);
const createAudioEmptyHtml = module.exports.renderCreate('audio', [
  { id: 'img-1', workflow_key: 'krea2-moss-dual-t2i', model_id: 'img', state: 'published', manifest: { modality: 'image', parameters: [] } },
]);
assert.match(createAudioEmptyHtml, /尚未启用音乐生成工作流/);
assert.match(createAudioEmptyHtml, /aria-label="创作类型"/);
console.log('GPU labels, task lifecycle, grouped sidebar and current-instance rendering checks passed');
