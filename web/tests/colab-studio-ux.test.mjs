import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const webRoot = fileURLToPath(new URL('..', import.meta.url));
const requireFromWeb = createRequire(new URL('../package.json', import.meta.url));

const bundled = await build({
  stdin: {
    contents: `
      export {
        colabPipelineSteps,
        describeColabRuntime,
        fillAssetSlots,
        mergeProjectReferenceAssets,
        parseOAuthReturnLocation,
        removeAndCompactAssetSlot,
        resolveDefaultMaxRuntime,
        resolveDefaultProvider,
        shortGpuName,
        videoDurationPresets,
      } from './src/lib/colab-studio.ts';
    `,
    resolveDir: webRoot,
    sourcefile: 'colab-studio-ux-entry.ts',
    loader: 'ts',
  },
  bundle: true,
  format: 'esm',
  write: false,
  platform: 'node',
  logLevel: 'silent',
});

const {
  colabPipelineSteps,
  describeColabRuntime,
  fillAssetSlots,
  mergeProjectReferenceAssets,
  parseOAuthReturnLocation,
  removeAndCompactAssetSlot,
  resolveDefaultMaxRuntime,
  resolveDefaultProvider,
  shortGpuName,
  videoDurationPresets,
} = await import('data:text/javascript;base64,' + Buffer.from(bundled.outputFiles[0].text).toString('base64'));

const realSettings = { real_enabled: true, offline_mode: false, storage: 'drive' };
const usableAccount = {
  account_id: 'acct-ultra',
  alias: 'Jake-Ultra',
  status: 'connected',
  enabled: true,
  allow_allocation: true,
  budget: { daily: 100, daily_units: 100 },
  authorization: { colab: { connected: true }, drive: { connected: true } },
};
const unallocatedAccount = {
  ...usableAccount,
  account_id: 'acct-unallocated',
  alias: '待启用号',
  allow_allocation: false,
  budget: {},
};
const noDriveAccount = {
  ...usableAccount,
  account_id: 'acct-no-drive',
  alias: '缺云盘号',
  authorization: { colab: { connected: true }, drive: { connected: false } },
};

test('resolveDefaultProvider defaults to colab when real GPU and usable account exist', () => {
  assert.equal(resolveDefaultProvider(realSettings, [usableAccount], null), 'colab');
  assert.equal(resolveDefaultProvider({ real_enabled: true, offline_mode: true }, [usableAccount], null), 'mock');
  assert.equal(resolveDefaultProvider({ real_enabled: false, offline_mode: false }, [usableAccount], null), 'mock');
  assert.equal(resolveDefaultProvider(realSettings, [unallocatedAccount], null), 'mock');
});

test('describeColabRuntime surfaces warm, busy, ready, attention, and mock states accurately', () => {
  const baseChoice = { accountId: null, instanceId: null };

  const ready = describeColabRuntime({
    runtime: 'colab',
    settings: realSettings,
    accounts: [usableAccount],
    instances: [],
    runtimeChoice: baseChoice,
  });
  assert.equal(ready.tone, 'ready');
  assert.equal(ready.pillLabel, 'Colab 就绪');
  assert.equal(ready.pillSub, 'Jake-Ultra');

  const warm = describeColabRuntime({
    runtime: 'colab',
    settings: realSettings,
    accounts: [usableAccount],
    instances: [{ id: 'vm-1', state: 'retained_idle', gpu_reported: 'NVIDIA L4', account_id: 'acct-ultra' }],
    runtimeChoice: baseChoice,
  });
  assert.equal(warm.tone, 'warm');
  assert.equal(warm.pillLabel, 'L4 热机就绪');
  assert.equal(warm.pillSub, 'Jake-Ultra');

  const busy = describeColabRuntime({
    runtime: 'colab',
    settings: realSettings,
    accounts: [usableAccount],
    instances: [{ id: 'vm-2', state: 'busy', gpu_reported: 'NVIDIA A100-SXM4-40GB', account_id: 'acct-ultra' }],
    runtimeChoice: baseChoice,
  });
  assert.equal(busy.tone, 'busy');
  assert.equal(busy.pillLabel, 'A100 运行中');

  const allocNeeded = describeColabRuntime({
    runtime: 'mock',
    settings: realSettings,
    accounts: [unallocatedAccount],
    instances: [],
    runtimeChoice: baseChoice,
  });
  assert.equal(allocNeeded.tone, 'attention');
  assert.equal(allocNeeded.needsAllocationAccount?.account_id, 'acct-unallocated');

  const driveNeeded = describeColabRuntime({
    runtime: 'mock',
    settings: realSettings,
    accounts: [noDriveAccount],
    instances: [],
    runtimeChoice: baseChoice,
  });
  assert.equal(driveNeeded.tone, 'attention');
  assert.equal(driveNeeded.needsDriveAccount?.account_id, 'acct-no-drive');

  const explicitMock = describeColabRuntime({
    runtime: 'mock',
    settings: realSettings,
    accounts: [usableAccount],
    instances: [],
    runtimeChoice: baseChoice,
  });
  assert.equal(explicitMock.tone, 'mock');
  assert.equal(explicitMock.pillLabel, '离线模拟');
  assert.equal(shortGpuName({ provider: 'colab', runtime_spec_requested: { accelerator: 'T4' } }), 'T4');
});

test('parseOAuthReturnLocation strips google=connected while preserving unrelated params', () => {
  assert.deepEqual(
    parseOAuthReturnLocation('?google=connected&foo=bar', '/studio', '#google-accounts'),
    { justConnected: true, cleanUrl: '/studio?foo=bar' },
  );
  assert.deepEqual(
    parseOAuthReturnLocation('?google=connected', '/', '#google-accounts'),
    { justConnected: true, cleanUrl: '/' },
  );
  assert.deepEqual(
    parseOAuthReturnLocation('?tab=create', '/'),
    { justConnected: false, cleanUrl: '/?tab=create' },
  );
});

test('colabPipelineSteps reflects allocate, warm_reuse, restore_runtime, sampling, and upload', () => {
  assert.deepEqual(
    colabPipelineSteps({ state: 'allocating', stage: 'allocate' }).map((s) => s.status),
    ['active', 'pending', 'pending', 'pending'],
  );
  const warmSteps = colabPipelineSteps({ state: 'preparing', stage: 'warm_reuse' });
  assert.equal(warmSteps[1].label, '热机秒复用');
  assert.deepEqual(warmSteps.map((s) => s.status), ['done', 'active', 'pending', 'pending']);
  assert.deepEqual(
    colabPipelineSteps({ state: 'running', stage: 'sampling' }).map((s) => s.status),
    ['done', 'done', 'active', 'pending'],
  );
  assert.deepEqual(
    colabPipelineSteps({ state: 'uploading', stage: 'upload' }).map((s) => s.status),
    ['done', 'done', 'done', 'active'],
  );
  assert.deepEqual(
    colabPipelineSteps({ state: 'completed', stage: 'upload' }).map((s) => s.status),
    ['done', 'done', 'done', 'done'],
  );
});

test('PC workspace keeps ColabRuntimeBar, removes Colab 实时舞台, constrains ref images, and deduplicates Settings', () => {
  const app = readFileSync('src/App.tsx', 'utf8');
  const create = readFileSync('src/pages/CreatePage.tsx', 'utf8');
  const settings = readFileSync('src/pages/SettingsPage.tsx', 'utf8');
  const slots = readFileSync('src/components/VisualAssetSlots.tsx', 'utf8');

  assert.match(app, /<ColabRuntimeBar\b/);
  assert.match(app, /navLogoutBtn/);
  assert.match(app, /gallery=\{projectReferenceAssets\}/);
  assert.match(app, /getReferenceAssets\(projectId\)[\s\S]*completedOutputsSignature/);
  assert.match(app, /replaceState/);
  const submitBlockMatch = app.match(/async function submitJob\(\)[\s\S]*?\n  \}/);
  assert.ok(submitBlockMatch, 'submitJob function should exist in App.tsx');
  assert.doesNotMatch(submitBlockMatch[0], /setTab\('任务'\)/);
  assert.doesNotMatch(create, /Colab 实时舞台/);
  assert.match(slots, /assetThumbImg/);
  assert.match(slots, /assetLibraryImg/);
  assert.doesNotMatch(settings, /InstanceCenter/);
});

test('resolveDefaultMaxRuntime respects manifest recommendation within server runtimeCap', () => {
  assert.equal(resolveDefaultMaxRuntime(120, 60), 60);
  assert.equal(resolveDefaultMaxRuntime(120, 180), 120);
  assert.equal(resolveDefaultMaxRuntime(40, 60), 40);
  assert.equal(resolveDefaultMaxRuntime(null, 60), 30);
  assert.equal(resolveDefaultMaxRuntime(undefined, 20), 20);
});

test('videoDurationPresets maps 3s-15s cleanly onto discrete frame step grids', () => {
  const ref2vPresets = videoDurationPresets(22, 362, 17, 24);
  assert.deepEqual(
    ref2vPresets.map((p) => p.label),
    ['3秒', '5秒', '8秒', '10秒', '15秒'],
  );
  assert.deepEqual(
    ref2vPresets.map((p) => p.frames),
    [73, 124, 192, 243, 362],
  );

  const i2vPresets = videoDurationPresets(22, 244, 17, 24);
  assert.deepEqual(
    i2vPresets.map((p) => p.label),
    ['3秒', '5秒', '8秒', '10秒'],
  );
});

test('fillAssetSlots and removeAndCompactAssetSlot manage ref slots and frame slots accurately', () => {
  const slotKeys = ['ref_1', 'ref_2', 'ref_3'];
  const filled = fillAssetSlots(slotKeys, { ref_1: 'asset-a' }, ['asset-b', 'asset-c']);
  assert.deepEqual(filled, { ref_1: 'asset-a', ref_2: 'asset-b', ref_3: 'asset-c' });

  const replaced = fillAssetSlots(slotKeys, filled, ['asset-z'], 'ref_2');
  assert.equal(replaced.ref_2, 'asset-z');

  const compacted = removeAndCompactAssetSlot(slotKeys, replaced, 'ref_2', true);
  assert.deepEqual(compacted, { ref_1: 'asset-a', ref_2: 'asset-c', ref_3: '' });

  const frameCleared = removeAndCompactAssetSlot(['first_frame', 'last_frame'], {
    first_frame: 'f1',
    last_frame: 'f2',
  }, 'first_frame', false);
  assert.deepEqual(frameCleared, { first_frame: '', last_frame: 'f2' });
});

test('mergeProjectReferenceAssets includes new gallery works, deduplicates, sorts newest first, and filters mock/foreign assets', () => {
  const uploadedOld = { id: 'up-1', project_id: 'p1', mime: 'image/png', created_at: '2026-11-18T01:00:00Z' };
  const generatedOld = { id: 'gen-1', project_id: 'p1', mime: 'image/png', source_job_id: 'j1', created_at: '2026-11-18T02:00:00Z' };
  const generatedNew = { id: 'gen-2', project_id: 'p1', mime: 'image/png', source_job_id: 'j2', created_at: '2026-11-18T03:00:00Z' };
  const generatedVideo = { id: 'vid-1', project_id: 'p1', mime: 'video/mp4', source_job_id: 'j3', created_at: '2026-11-18T04:00:00Z' };
  const mockWork = { id: 'mock-1', project_id: 'p1', mime: 'image/png', mock: true, source_job_id: 'j4', created_at: '2026-11-18T05:00:00Z' };
  const foreignWork = { id: 'other-1', project_id: 'p2', mime: 'image/png', source_job_id: 'j5', created_at: '2026-11-18T06:00:00Z' };

  const merged = mergeProjectReferenceAssets(
    [uploadedOld, generatedOld],
    [generatedOld, generatedNew, generatedVideo, mockWork, foreignWork],
    'p1',
  );
  assert.deepEqual(
    merged.map((a) => a.id),
    ['vid-1', 'gen-2', 'gen-1', 'up-1'],
  );
});

async function loadSsrExports(contents, sourcefile) {
  const cssModuleStubPlugin = {
    name: 'css-module-stub',
    setup(buildApi) {
      buildApi.onResolve({ filter: /\.css$/ }, (args) => ({ path: args.path, namespace: 'css-stub' }));
      buildApi.onLoad({ filter: /.*/, namespace: 'css-stub' }, () => ({
        contents: 'export default new Proxy({}, { get: (_, prop) => String(prop) });',
        loader: 'js',
      }));
    },
  };

  const ssrBundle = await build({
    stdin: {
      contents,
      resolveDir: webRoot,
      sourcefile,
      loader: 'ts',
    },
    bundle: true,
    format: 'cjs',
    write: false,
    platform: 'node',
    jsx: 'automatic',
    define: { 'import.meta.env': '{}' },
    external: ['react', 'react-dom', 'react-dom/server', 'react/jsx-runtime', 'lucide-react'],
    plugins: [cssModuleStubPlugin],
    logLevel: 'silent',
  });

  const cjsMod = { exports: {} };
  const loader = new Function('exports', 'require', 'module', ssrBundle.outputFiles[0].text);
  loader(cjsMod.exports, requireFromWeb, cjsMod);
  return cjsMod.exports;
}

test('CreatePanel SSR renders visual ref slots, non-advanced video_vae chips, and duration presets without blind selects', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { CreatePanel } = await loadSsrExports(
    `export { CreatePanel } from './src/pages/CreatePage.tsx';`,
    'create-panel-ssr-entry.ts',
  );

  const refManifest = {
    model_id: 'minimax-h3',
    title: 'MiniMax H3 多参考生视频',
    max_runtime_minutes: 120,
    compute_spec: { accelerator: 'T4' },
    parameters: [
      { key: 'prompt', label: '提示词', type: 'text', default: '' },
      { key: 'ref_1', label: '参考图 1', type: 'image', slot_group: 'refs', required: true },
      { key: 'ref_2', label: '参考图 2', type: 'image', slot_group: 'refs' },
      { key: 'mode', label: '模式', type: 'select', default: 'hq', options: [
        { value: 'fast', label: '快速' },
        { value: 'hq', label: '高质量' },
      ] },
      { key: 'video_vae', label: '视频解码器', type: 'select', default: 'dully_seamless', options: [
        { value: 'dully_seamless', label: '无接缝 VAE（推荐）' },
        { value: 'original', label: '原版 VAE' },
      ] },
      { key: 'length', label: '帧数（24 帧/秒）', type: 'integer', default: 124, min: 22, max: 362, step: 17 },
      { key: 'width', label: '宽', type: 'integer', default: 960, min: 256, max: 1280, step: 16 },
      { key: 'height', label: '高', type: 'integer', default: 544, min: 256, max: 1280, step: 16 },
    ],
  };
  const refWorkflow = {
    id: 'wf-ref2v-140',
    workflow_key: 'minimax-h3-ref2v',
    workflow_version: '1.4.0',
    model_id: 'minimax-h3',
    state: 'active',
    active: true,
    title: 'MiniMax H3 多参考生视频',
    manifest: refManifest,
  };

  const noop = () => {};
  const html = renderToStaticMarkup(React.createElement(CreatePanel, {
    projectId: 'proj-1',
    models: [{ model_id: 'minimax-h3', display_name: 'MiniMax H3', enabled: true }],
    workflows: [refWorkflow],
    presets: [],
    settings: realSettings,
    manifest: refManifest,
    params: {
      prompt: 'test',
      ref_1: 'asset-ref-1',
      mode: 'hq',
      video_vae: 'dully_seamless',
      length: 124,
      width: 960,
      height: 544,
    },
    setParams: noop,
    gallery: [{ id: 'asset-ref-1', filename: 'hero.png', mime: 'image/png', url: '/assets/hero.png', created_at: '2026-11-18T00:00:00Z' }],
    outputs: [],
    jobs: [],
    highlightedJobId: null,
    selectedAssets: [],
    setSelectedAssets: noop,
    uploadProgress: {},
    onUpload: async () => null,
    modelId: 'minimax-h3',
    setModelId: noop,
    workflowId: 'wf-ref2v-140',
    setWorkflowId: noop,
    runtime: 'colab',
    setRuntime: noop,
    maxRuntime: 60,
    setMaxRuntime: noop,
    runtimeCap: 60,
    runtimeError: '',
    timeoutRisk: '',
    batchCount: 1,
    setBatchCount: noop,
    batchMode: 'smart',
    setBatchMode: noop,
    runtimeChoice: { mode: 'auto', lifecycle: 'smart', retainIdleMinutes: 15, accountId: null, instanceId: null },
    accounts: [usableAccount],
    instances: [],
    onRuntimeChoiceChange: noop,
    loading: '',
    error: '',
    onSubmit: noop,
    onApplyPreset: noop,
    onSavePreset: noop,
  }));

  assert.doesNotMatch(html, /id="gpu-ref_1"/);
  assert.doesNotMatch(html, /id="batch-mode-select"/);
  assert.doesNotMatch(html, /Colab 实时舞台/);
  assert.match(html, /aria-label="创作类型"/);
  assert.match(html, /图片生成/);
  assert.match(html, /视频生成/);
  assert.match(html, /模型选择/);
  assert.match(html, /class="assetThumbImg"/);
  assert.match(html, /MiniMax H3 多参考生视频/);
  assert.match(html, /<Picture 1>|&lt;Picture 1&gt;/);
  assert.match(html, /无接缝 VAE（推荐）/);
  assert.match(html, /3秒/);
  assert.match(html, /5秒/);
  assert.match(html, /15秒/);
  assert.match(html, /限时 60m/);
});

test('SettingsPanel SSR renders 5 secondary menu items and usage/resources panels', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { SettingsPanel } = await loadSsrExports(
    `export { SettingsPanel } from './src/pages/SettingsPage.tsx';`,
    'settings-panel-ssr-entry.ts',
  );
  const noop = () => {};

  const settingsBaseProps = {
    currentUser: { id: 'owner', username: 'admin', role: 'admin' },
    settings: realSettings,
    workflows: [],
    error: '',
    accounts: [usableAccount],
    usage: { estimated_units: 12, actual_units: 8, daily_limit: 100, active_runtimes: 0 },
    instances: [],
    onImport: noop,
    onValidate: noop,
    onPublish: noop,
    onRollback: noop,
    onLogout: noop,
    onBack: noop,
  };

  const hadWindow = Object.prototype.hasOwnProperty.call(globalThis, 'window');
  const prevWindow = globalThis.window;
  globalThis.window = { location: { origin: 'http://localhost' } };
  try {
    const accountsHtml = renderToStaticMarkup(React.createElement(SettingsPanel, {
      ...settingsBaseProps,
      initialSection: 'accounts',
    }));
    for (const label of ['Google 账号设置', '工作流 + 模型设置', '外观设置', '算力用量', '资源管理']) {
      assert.ok(accountsHtml.includes(label), `Settings menu missing ${label}`);
    }

    const usageHtml = renderToStaticMarkup(React.createElement(SettingsPanel, {
      ...settingsBaseProps,
      initialSection: 'usage',
    }));
    assert.match(usageHtml, /CU 用量/);
    assert.match(usageHtml, /扣费对账/);

    const resourcesHtml = renderToStaticMarkup(React.createElement(SettingsPanel, {
      ...settingsBaseProps,
      initialSection: 'resources',
    }));
    assert.match(resourcesHtml, /当前设备/);
    assert.match(resourcesHtml, /当前没有实例/);
  } finally {
    if (hadWindow) globalThis.window = prevWindow;
    else delete globalThis.window;
  }
});

test('resolveInstanceSubmission queues behind live busy instances and respects new_instance override', async () => {
  const { resolveInstanceSubmission } = await loadSsrExports(
    `export { resolveInstanceSubmission } from './src/lib/instance-submission.ts';`,
    'instance-submission-entry.ts',
  );
  const { jobStateLabel } = await loadSsrExports(
    `export { jobStateLabel } from './src/lib/job-stage-rows.ts';`,
    'job-stage-rows-entry.ts',
  );

  const instances = [
    { id: 'inst-busy', state: 'busy', account_id: 'acct-1', current_job_id: 'job-1', instance_label: 'L4 热机' },
    { id: 'inst-dead', state: 'released', account_id: 'acct-1', instance_label: '已释放' },
  ];

  const queueOnBusy = resolveInstanceSubmission({ accountId: 'acct-1', instanceId: 'inst-busy', queueMode: 'queue' }, instances);
  assert.equal(queueOnBusy.ok, true);
  assert.equal(queueOnBusy.allocation, 'existing');
  assert.equal(queueOnBusy.instanceId, 'inst-busy');
  assert.equal(queueOnBusy.queueMode, 'queue');

  const openNew = resolveInstanceSubmission({ accountId: 'acct-1', instanceId: 'inst-busy', queueMode: 'new_instance' }, instances);
  assert.equal(openNew.ok, true);
  assert.equal(openNew.allocation, 'auto');
  assert.equal(openNew.instanceId, null);
  assert.equal(openNew.queueMode, 'new_instance');

  const blockedDead = resolveInstanceSubmission({ accountId: 'acct-1', instanceId: 'inst-dead', queueMode: 'queue' }, instances);
  assert.equal(blockedDead.ok, false);
  assert.equal(blockedDead.instanceId, null);

  assert.equal(jobStateLabel('waiting_for_capacity', { queue_gpu: 'L4' }), '排队等 L4');
  assert.equal(jobStateLabel('waiting_for_capacity', { awaiting_prep: true, queue_gpu: 'L4' }), '准备缓存');
  assert.equal(jobStateLabel('waiting_for_capacity'), '等待算力');
});

test('CreatePanel SSR renders spec-aware queue toggle and button label when tasks are running', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { CreatePanel } = await loadSsrExports(
    `export { CreatePanel } from './src/pages/CreatePage.tsx';`,
    'create-panel-queue-ssr-entry.ts',
  );

  const l4Manifest = {
    model_id: 'minimax-h3',
    title: 'MiniMax H3',
    max_runtime_minutes: 60,
    compute_spec: { accelerator: 'L4' },
    parameters: [{ key: 'prompt', label: '提示词', type: 'text', default: '' }],
  };
  const l4Workflow = {
    id: 'wf-l4',
    workflow_key: 'minimax-h3-ref2v',
    workflow_version: '1.4.0',
    model_id: 'minimax-h3',
    state: 'active',
    active: true,
    title: 'MiniMax H3',
    manifest: l4Manifest,
  };
  const noop = () => {};
  const html = renderToStaticMarkup(React.createElement(CreatePanel, {
    projectId: 'proj-1',
    models: [{ model_id: 'minimax-h3', display_name: 'MiniMax H3', enabled: true }],
    workflows: [l4Workflow],
    presets: [],
    settings: realSettings,
    manifest: l4Manifest,
    params: { prompt: 'hello' },
    setParams: noop,
    gallery: [],
    outputs: [],
    jobs: [{ id: 'job-running', state: 'running', workflow_key: 'minimax-h3-ref2v' }],
    highlightedJobId: null,
    selectedAssets: [],
    setSelectedAssets: noop,
    uploadProgress: {},
    onUpload: async () => null,
    modelId: 'minimax-h3',
    setModelId: noop,
    workflowId: 'wf-l4',
    setWorkflowId: noop,
    runtime: 'colab',
    setRuntime: noop,
    maxRuntime: 60,
    setMaxRuntime: noop,
    runtimeCap: 60,
    runtimeError: '',
    timeoutRisk: '',
    batchCount: 1,
    setBatchCount: noop,
    batchMode: 'save',
    setBatchMode: noop,
    runtimeChoice: { lifecycle: 'save', retainIdleMinutes: 15, accountId: null, instanceId: null, queueMode: 'queue' },
    accounts: [usableAccount],
    instances: [],
    onRuntimeChoiceChange: noop,
    loading: '',
    error: '',
    onSubmit: noop,
    onApplyPreset: noop,
    onSavePreset: noop,
  }));

  assert.match(html, /按 L4 排队接力/);
  assert.match(html, /新开机器并行跑/);
  assert.match(html, /加入 L4 排队（自动接力热机）/);
});

test('TasksPanel renders retained state as a uniform action button with cancel-retention support', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { TasksPanel } = await loadSsrExports(
    `export { TasksPanel } from './src/pages/JobsPage.tsx';`,
    'tasks-panel-retained-ssr-entry.ts',
  );
  const noop = () => {};
  const retainedJobHtml = renderToStaticMarkup(React.createElement(TasksPanel, {
    jobs: [{
      id: 'job-ret-1',
      project_id: 'proj-1',
      workflow_key: 'minimax-h3-ref2v',
      provider: 'colab',
      state: 'running',
      stage: 'sampling',
      instance_id: 'inst-1',
      instance_state: 'retained_idle',
      retention_mode: 'retain',
      retained_until: '2026-11-18T19:30:00Z',
      runtime_deleted: false,
    }],
    error: '',
    refreshing: false,
    onRefresh: noop,
    onCancel: noop,
    onRetry: noop,
    onDetail: noop,
    onRetain: noop,
    onCancelRetain: noop,
  }));

  assert.doesNotMatch(retainedJobHtml, /<span class="pill">已保留/);
  assert.match(retainedJobHtml, /<button[^>]*class="[^"]*retainedBtn[^"]*"/);
  assert.match(retainedJobHtml, /已保留 · 取消保留/);

  const unretainedJobHtml = renderToStaticMarkup(React.createElement(TasksPanel, {
    jobs: [{
      id: 'job-unret-2',
      project_id: 'proj-1',
      workflow_key: 'minimax-h3-ref2v',
      provider: 'colab',
      state: 'running',
      stage: 'sampling',
      instance_id: 'inst-2',
      instance_state: 'busy',
      retention_mode: 'save',
      runtime_deleted: false,
    }],
    error: '',
    refreshing: false,
    onRefresh: noop,
    onCancel: noop,
    onRetry: noop,
    onDetail: noop,
    onRetain: noop,
    onCancelRetain: noop,
  }));

  assert.match(unretainedJobHtml, /保留这台机器/);
  assert.doesNotMatch(unretainedJobHtml, /已保留/);
});

test('WorkflowsPanel exposes Drive 缓存 inspection button on published versions and gpu-api exports cache helpers', async () => {
  const apiSource = readFileSync('src/lib/gpu-api.ts', 'utf8');
  assert.match(apiSource, /export const getWorkflowCacheStatus\b/);
  assert.match(apiSource, /export const prepareWorkflowCache\b/);
  const wfSource = readFileSync('src/pages/WorkflowManager.tsx', 'utf8');
  assert.match(wfSource, /WorkflowCachePanel/);
  assert.match(wfSource, /Drive 缓存/);
  const appSource = readFileSync('src/App.tsx', 'utf8');
  assert.match(appSource, /if \(job\?\.prep\)[\s\S]*prepareWorkflowCache\(/);
  assert.match(appSource, /setJobError\(msg\)/);
});

test('specific GPU selection builds options from live or preset specs and renders in RuntimeSelection and CreatePanel', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { buildGpuSpecOptions, CreatePanel } = await loadSsrExports(
    `export { buildGpuSpecOptions } from './src/lib/colab-check.ts';
     export { CreatePanel } from './src/pages/CreatePage.tsx';`,
    'specific-gpu-ssr-entry.ts',
  );

  const presetOptions = buildGpuSpecOptions([]);
  assert.ok(presetOptions.some((opt) => opt.id === 'L4:SHAPE_STANDARD' && opt.source === 'preset'));
  assert.ok(presetOptions.some((opt) => opt.id === 'G4:SHAPE_STANDARD' && opt.source === 'preset'));
  assert.ok(presetOptions.some((opt) => opt.id === 'H100:SHAPE_STANDARD' && opt.source === 'preset'));

  const liveSpecs = [
    { key: { variant: 'VARIANT_GPU', accelerator: 'A100', shape: 'SHAPE_HIGHMEM' }, eligible: true },
    { key: { variant: 'VARIANT_GPU', accelerator: 'G4', shape: 'SHAPE_STANDARD' }, eligible: true },
    { key: { variant: 'VARIANT_CPU', accelerator: 'NONE', shape: 'SHAPE_STANDARD' }, eligible: true },
  ];
  const liveOptions = buildGpuSpecOptions(liveSpecs, {
    variant: 'VARIANT_GPU',
    accelerator: 'G4',
    shape: 'SHAPE_STANDARD',
  });
  assert.deepEqual(liveOptions.map((o) => o.id), ['A100:SHAPE_HIGHMEM', 'G4:SHAPE_STANDARD']);
  assert.ok(liveOptions.every((o) => o.source === 'live' && o.label.includes('有申请资格')));

  const noop = () => {};
  const manifest = {
    model_id: 'minimax-h3',
    title: 'MiniMax H3',
    max_runtime_minutes: 60,
    compute_spec: { variant: 'VARIANT_GPU', accelerator: 'L4', shape: 'SHAPE_STANDARD' },
    parameters: [{ key: 'prompt', label: '提示词', type: 'text', default: '' }],
  };
  const workflow = {
    id: 'wf-1',
    workflow_key: 'minimax-h3-ref2v',
    workflow_version: '1.0.0',
    model_id: 'minimax-h3',
    state: 'published',
    active: true,
    manifest,
  };
  const html = renderToStaticMarkup(React.createElement(CreatePanel, {
    projectId: 'proj-1',
    models: [{ model_id: 'minimax-h3', display_name: 'MiniMax H3', enabled: true }],
    workflows: [workflow],
    presets: [],
    settings: realSettings,
    manifest,
    params: { prompt: 'hello' },
    setParams: noop,
    gallery: [],
    outputs: [],
    jobs: [{
      id: 'job-running-1',
      project_id: 'proj-1',
      workflow_key: 'minimax-h3-ref2v',
      provider: 'colab',
      state: 'running',
      stage: 'sampling',
    }],
    selectedAssets: [],
    setSelectedAssets: noop,
    uploadProgress: {},
    onUpload: async () => null,
    modelId: 'minimax-h3',
    setModelId: noop,
    workflowId: 'wf-1',
    setWorkflowId: noop,
    runtime: 'colab',
    setRuntime: noop,
    maxRuntime: 60,
    setMaxRuntime: noop,
    runtimeCap: 60,
    runtimeError: '',
    timeoutRisk: '',
    batchCount: 1,
    setBatchCount: noop,
    batchMode: 'save',
    setBatchMode: noop,
    runtimeChoice: {
      accountId: null,
      instanceId: null,
      lifecycle: 'save',
      retainIdleMinutes: 15,
      gpuSelection: 'specific',
      requestedSpec: { variant: 'VARIANT_GPU', accelerator: 'G4', shape: 'SHAPE_STANDARD' },
      queueMode: 'queue',
      failureRetry: 'alloc',
      failureRetryMax: 15,
    },
    accounts: [usableAccount],
    instances: [],
    specs: liveSpecs,
    onCheckGpu: noop,
    onRuntimeChoiceChange: noop,
    loading: '',
    error: '',
    onSubmit: noop,
    onApplyPreset: noop,
    onSavePreset: noop,
  }));

  assert.match(html, /value="specific"[^>]*>指定 GPU<\/option>/);
  assert.match(html, /id="runtime-gpu-spec"/);
  assert.match(html, /id="runtime-failure-retry"/);
  assert.match(html, /id="runtime-failure-retry-limit"/);
  assert.match(html, /id="runtime-failure-retry-max"/);
  assert.match(html, /0（不自动重试）/);
  assert.match(html, /无限重试（直到成功或手动取消）/);
  assert.match(html, /仅申请失败自动重试（默认，如无空闲算力）/);
  assert.match(html, /申请或运行异常都自动重试/);
  assert.match(html, /不自动重试（失败后手动处理）/);
  assert.match(html, /G4 · 标准内存（RTX PRO 6000 · 96GB 显存） · 有申请资格/);
  assert.match(html, /指定 G4 · 标准内存/);
  assert.match(html, /按 G4 排队接力/);

  const barSource = readFileSync('src/components/ColabRuntimeBar.tsx', 'utf8');
  assert.match(barSource, /id="topbar-runtime-gpu-spec"/);
  assert.match(barSource, /value="specific">指定 GPU<\/option>/);
  assert.match(barSource, /智能：短暂空闲保留（默认）/);
  assert.match(barSource, /id="topbar-runtime-failure-retry"/);
  assert.match(barSource, /id="topbar-runtime-failure-retry-limit"/);
  assert.match(barSource, /id="topbar-runtime-failure-retry-max"/);
  assert.match(barSource, /无限重试（直到成功或手动取消）/);
  const appSource = readFileSync('src/App.tsx', 'utf8');
  assert.match(appSource, /requested_spec:\s*effectiveRequestedSpec/);
  assert.match(appSource, /failure_retry:/);
  assert.match(appSource, /failure_retry_max:/);
  assert.match(appSource, /lifecycle:\s*'smart',\s*retainIdleMinutes:\s*15/);
  assert.match(appSource, /useState<'save'\|'smart'\|'batch'\|'retain'>\('smart'\)/);
  assert.match(appSource, /if \(job\.state === 'completed'\)[\s\S]*retryGpuJob\(id, key, executionPolicy\)[\s\S]*else[\s\S]*retryGpuAttempt\(id, key, executionPolicy\)/);
  assert.match(appSource, /\[detail\?\.id,\s*detailActive,\s*loggedIn\]/);

  const { jobStateLabel, TasksPanel } = await loadSsrExports(
    `export { jobStateLabel } from './src/lib/job-stage-rows.ts';
     export { TasksPanel } from './src/pages/JobsPage.tsx';`,
    'alloc-retry-ssr-entry.ts',
  );
  assert.equal(
    jobStateLabel('waiting_for_capacity', { queue_state: 'allocation_retry', queue_gpu: 'H100' }),
    '重试申请 H100',
  );
  assert.equal(
    jobStateLabel('waiting_for_capacity', { queue_state: 'runtime_retry', queue_gpu: 'H100' }),
    '自动重试 H100',
  );
  const retryingHtml = renderToStaticMarkup(React.createElement(TasksPanel, {
    jobs: [{
      id: 'job-h100-retry',
      project_id: 'proj-1',
      workflow_key: 'minimax-h3-ref2v',
      provider: 'colab',
      state: 'waiting_for_capacity',
      queue_state: 'allocation_retry',
      queue_gpu: 'H100',
      queue_message: 'H100 暂时无空闲算力，15 秒后自动第 1/5 次重试',
    }],
    error: '',
    refreshing: false,
    onRefresh: noop,
    onCancel: noop,
    onRetry: noop,
    onDetail: noop,
  }));
  assert.match(retryingHtml, /重试申请 H100/);
  assert.match(retryingHtml, /H100 暂时无空闲算力，15 秒后自动第 1\/5 次重试/);
});

test('WorkflowsPanel renders guided ComfyUI importer wizard and CreatePanel honors manifest.modality', async () => {
  const apiSource = readFileSync('src/lib/gpu-api.ts', 'utf8');
  assert.match(apiSource, /export const analyzeComfyWorkflow\b/);
  assert.match(apiSource, /export const resolveHfWeight\b/);
  assert.match(apiSource, /export const importComfyWorkflow\b/);

  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { WorkflowsPanel, CreatePanel } = await loadSsrExports(
    `export { WorkflowsPanel } from './src/pages/WorkflowManager.tsx';
     export { CreatePanel } from './src/pages/CreatePage.tsx';`,
    'comfy-importer-ssr-entry.ts',
  );

  const noop = () => {};
  const wfHtml = renderToStaticMarkup(React.createElement(WorkflowsPanel, {
    workflows: [],
    onImport: noop,
    onValidate: noop,
    onPublish: noop,
    onRollback: noop,
    onActivated: noop,
  }));
  assert.match(wfHtml, /导入新工作流（ComfyUI 一键导入 \/ 高级 JSON）/);
  assert.match(wfHtml, /ComfyUI API JSON 一键导入（推荐）/);
  assert.match(wfHtml, /高级 Studio Bundle JSON/);
  assert.match(wfHtml, /解析 ComfyUI 工作流/);

  // A custom video workflow whose workflow_key does NOT match /i2v|video|ref2v|t2v/ must still categorize under 视频生成 via manifest.modality.
  const customVideoManifest = {
    model_id: 'wan21-custom',
    title: 'Wan 2.1 自定义工作流',
    modality: 'video',
    compute_spec: { variant: 'VARIANT_GPU', accelerator: 'L4', shape: 'SHAPE_STANDARD' },
    parameters: [{ key: 'prompt', label: '提示词', type: 'string', default: '' }],
  };
  const customVideoWf = {
    id: 'wf-custom-vid',
    workflow_key: 'wan21-my-clips',
    workflow_version: '1.0.0',
    model_id: 'wan21-custom',
    state: 'published',
    active: true,
    manifest: customVideoManifest,
  };
  const createHtml = renderToStaticMarkup(React.createElement(CreatePanel, {
    projectId: 'proj-1',
    models: [{ model_id: 'wan21-custom', display_name: 'Wan 2.1 自定义工作流', enabled: true }],
    workflows: [customVideoWf],
    presets: [],
    settings: realSettings,
    manifest: customVideoManifest,
    params: { prompt: 'ocean waves' },
    setParams: noop,
    gallery: [],
    outputs: [],
    jobs: [],
    selectedAssets: [],
    setSelectedAssets: noop,
    uploadProgress: {},
    onUpload: async () => null,
    modelId: 'wan21-custom',
    setModelId: noop,
    workflowId: 'wf-custom-vid',
    setWorkflowId: noop,
    runtime: 'colab',
    setRuntime: noop,
    maxRuntime: 60,
    setMaxRuntime: noop,
    runtimeCap: 60,
    runtimeError: '',
    timeoutRisk: '',
    batchCount: 1,
    setBatchCount: noop,
    batchMode: 'smart',
    setBatchMode: noop,
    runtimeChoice: {
      accountId: null,
      instanceId: null,
      lifecycle: 'smart',
      retainIdleMinutes: 15,
      gpuSelection: 'workflow',
      requestedSpec: null,
      queueMode: 'queue',
      failureRetry: 'alloc',
      failureRetryMax: 15,
    },
    accounts: [usableAccount],
    instances: [],
    specs: [],
    onCheckGpu: noop,
    onRuntimeChoiceChange: noop,
    loading: '',
    error: '',
    onSubmit: noop,
    onApplyPreset: noop,
    onSavePreset: noop,
  }));
  assert.match(createHtml, /Wan 2\.1 自定义工作流/);
  assert.match(createHtml, /aria-current="page"[^>]*>[\s\S]*视频生成[\s\S]*1 个可用模型/);
});

test('App resets idempotencyKey safely, CreatePanel uses functional params updater, and GalleryPanel lazy-loads videos', async () => {
  const appSource = readFileSync('src/App.tsx', 'utf8');
  assert.match(appSource, /useEffect\(\(\)\s*=>\s*\{\s*idempotencyKey\.current\s*=\s*'';\s*\},\s*\[projectId,\s*workflowId,\s*runtime,\s*batchCount,\s*params,\s*runtimeChoice\]\)/);
  assert.match(appSource, /if\s*\(code\s*!==\s*'NETWORK_TIMEOUT'\)\s*idempotencyKey\.current\s*=\s*''/);
  assert.match(appSource, /document\.hidden/);
  assert.match(appSource, /loading === 'schema'/);
  assert.match(appSource, /setViewer\(null\);\s*setAgainJob\(job\)/);

  const createSource = readFileSync('src/pages/CreatePage.tsx', 'utf8');
  assert.match(createSource, /const patch = \(next: Record<string, unknown>\) => setParams\(\(curr\) => \(\{ \.\.\.curr, \.\.\.next \}\)\)/);
  assert.match(createSource, /workflowIdRef\.current !== originWorkflowId/);

  const gallerySource = readFileSync('src/pages/GalleryPage.tsx', 'utf8');
  assert.match(gallerySource, /function LazyVideoTile/);
  assert.match(gallerySource, /IntersectionObserver/);
  assert.match(gallerySource, /setFilter\(value\);\s*setLimit\(24\)/);

  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { GalleryPanel } = await loadSsrExports(
    `export { GalleryPanel } from './src/pages/GalleryPage.tsx';`,
    'gallery-lazy-video-ssr-entry.ts',
  );
  const noop = () => {};
  const html = renderToStaticMarkup(React.createElement(GalleryPanel, {
    gallery: [{ id: 'vid-1', project_id: 'proj-1', mime: 'video/mp4', filename: 'clip.mp4', source_job_id: 'job-1' }],
    onFavorite: noop,
    onDelete: noop,
    onOpen: noop,
  }));
  assert.match(html, /<video[^>]+src="\/api\/assets\/vid-1\/download"[^>]+preload="metadata"/);
});

test('WorkflowGraphPreview follows theme variables and avoids hardcoded dark colors', () => {
  const css = readFileSync('src/components/WorkflowGraphPreview.module.css', 'utf8');
  assert.match(css, /background:\s*var\(--card\)/);
  assert.match(css, /background:\s*var\(--bg\)/);
  assert.match(css, /background:\s*var\(--overlay\)/);
  assert.match(css, /color:\s*var\(--text\)/);
  assert.doesNotMatch(css, /#101722|#0a101a|#eef3fb|#9eacc0/i);

  const previewSrc = readFileSync('src/components/WorkflowGraphPreview.tsx', 'utf8');
  assert.match(previewSrc, /event\.key === 'Escape'/);
});

test('CreatePanel disables submit and shows required image notice when required ref_1 is empty', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { CreatePanel } = await loadSsrExports(
    `export { CreatePanel } from './src/pages/CreatePage.tsx';`,
    'create-panel-required-image-ssr-entry.ts',
  );

  const refManifest = {
    model_id: 'minimax-h3',
    title: 'MiniMax H3 多参考图生视频（带声音）',
    max_runtime_minutes: 120,
    compute_spec: { accelerator: 'L4' },
    parameters: [
      { key: 'prompt', label: '提示词', type: 'text', default: 'Animate' },
      { key: 'ref_1', label: '参考图 1', type: 'image', slot_group: 'refs', required: true },
      { key: 'ref_2', label: '参考图 2', type: 'image', slot_group: 'refs', required: false },
    ],
  };
  const refWorkflow = {
    id: 'wf-ref2v-140',
    workflow_key: 'minimax-h3-ref2v',
    workflow_version: '1.4.0',
    model_id: 'minimax-h3',
    state: 'published',
    active: true,
    title: 'MiniMax H3 多参考图生视频（带声音）',
    manifest: refManifest,
  };
  const noop = () => {};
  const html = renderToStaticMarkup(React.createElement(CreatePanel, {
    projectId: 'proj-1',
    models: [{ model_id: 'minimax-h3', display_name: 'MiniMax H3', enabled: true }],
    workflows: [refWorkflow],
    presets: [],
    settings: realSettings,
    manifest: refManifest,
    params: { prompt: 'Animate', ref_1: '', ref_2: '' },
    setParams: noop,
    gallery: [],
    outputs: [],
    jobs: [],
    highlightedJobId: null,
    selectedAssets: [],
    setSelectedAssets: noop,
    uploadProgress: {},
    onUpload: async () => null,
    modelId: 'minimax-h3',
    setModelId: noop,
    workflowId: 'wf-ref2v-140',
    setWorkflowId: noop,
    runtime: 'colab',
    setRuntime: noop,
    maxRuntime: 60,
    setMaxRuntime: noop,
    runtimeCap: 60,
    runtimeError: '',
    timeoutRisk: '',
    batchCount: 1,
    setBatchCount: noop,
    batchMode: 'save',
    setBatchMode: noop,
    runtimeChoice: { mode: 'auto', lifecycle: 'save', retainIdleMinutes: 15, accountId: null, instanceId: null },
    accounts: [usableAccount],
    instances: [],
    onRuntimeChoiceChange: noop,
    loading: '',
    error: '',
    onSubmit: noop,
    onApplyPreset: noop,
    onSavePreset: noop,
  }));

  assert.match(html, /请先选择或上传必填参考图：参考图 1/);
  assert.match(html, /<button[^>]*disabled=""[^>]*>[\s\S]*立即生成/);

  const appSource = readFileSync('src/App.tsx', 'utf8');
  assert.match(appSource, /请先选择或上传必填参考图/);
});

test('RetryCloudDialog drafts initial policy, builds updated execution_policy, and renders cloud controls in SSR', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const {
    RetryCloudDialog,
    buildInitialRetryDraft,
    buildRetryExecutionPolicy,
  } = await loadSsrExports(
    `export {
       RetryCloudDialog,
       buildInitialRetryDraft,
       buildRetryExecutionPolicy,
     } from './src/components/RetryCloudDialog.tsx';`,
    'retry-cloud-dialog-ssr-entry.ts',
  );

  const releasedInstance = {
    instance_id: 'inst-dead',
    account_id: usableAccount.account_id,
    state: 'deleted',
    runtime_deleted: true,
  };
  const liveSpecL4 = { variant: 'VARIANT_GPU', accelerator: 'L4', shape: 'SHAPE_STANDARD' };
  const liveSpecs = [
    { key: liveSpecL4, label: 'L4 · 标准内存', available: true },
    { key: { variant: 'VARIANT_GPU', accelerator: 'G4', shape: 'SHAPE_STANDARD' }, label: 'G4 · 标准内存', available: true },
  ];
  const failedJob = {
    id: 'job-fail-1234',
    project_id: 'proj-1',
    workflow_key: 'krea2-moss-dual-t2i',
    workflow_version: '1.3.0',
    state: 'failed',
    provider: 'colab',
    error_code: 'gpu_no_runtimes',
    error_message: 'Colab 暂时无法分配运行时（NO_RUNTIMES）；请稍后重试',
    max_runtime_minutes: 40,
    params: { prompt: 'hello' },
    requested_account_id: usableAccount.account_id,
    execution_policy: {
      provider: 'colab',
      max_runtime_minutes: 40,
      allocation: 'existing',
      account_id: usableAccount.account_id,
      instance_id: 'inst-dead',
      gpu_selection: 'workflow',
      queue_mode: 'queue',
      lifecycle: 'smart',
      retain_idle_minutes: 15,
      failure_retry: 'alloc',
      failure_retry_max: 5,
    },
  };

  const fallbackChoice = {
    accountId: usableAccount.account_id,
    instanceId: null,
    lifecycle: 'save',
    retainIdleMinutes: 10,
    gpuSelection: 'workflow',
    requestedSpec: null,
    queueMode: 'queue',
    failureRetry: 'alloc',
    failureRetryMax: 5,
  };

  const draft = buildInitialRetryDraft(failedJob, fallbackChoice, [releasedInstance], 120);
  assert.equal(draft.choice.instanceId, null);
  assert.equal(draft.choice.accountId, usableAccount.account_id);
  assert.equal(draft.choice.gpuSelection, 'workflow');
  assert.equal(draft.maxRuntime, 40);

  const builtSpecific = buildRetryExecutionPolicy(
    { ...draft.choice, gpuSelection: 'specific', requestedSpec: liveSpecL4, queueMode: 'new_instance', failureRetryMax: 10 },
    35,
    [releasedInstance],
    liveSpecs,
  );
  assert.equal(builtSpecific.ok, true);
  assert.deepEqual(builtSpecific.policy.requested_spec, liveSpecL4);
  assert.equal(builtSpecific.policy.gpu_selection, 'specific');
  assert.equal(builtSpecific.policy.queue_mode, 'new_instance');
  assert.equal(builtSpecific.policy.max_runtime_minutes, 35);
  assert.equal(builtSpecific.policy.failure_retry_max, 10);

  const builtAuto = buildRetryExecutionPolicy(
    { ...draft.choice, gpuSelection: 'auto', requestedSpec: liveSpecL4 },
    30,
    [releasedInstance],
    liveSpecs,
  );
  assert.equal(builtAuto.ok, true);
  assert.equal(builtAuto.policy.gpu_selection, 'auto');
  assert.equal('requested_spec' in builtAuto.policy, false);

  const html = renderToStaticMarkup(React.createElement(RetryCloudDialog, {
    job: failedJob,
    fallbackChoice,
    accounts: [usableAccount],
    instances: [releasedInstance],
    specs: liveSpecs,
    runtimeCap: 120,
    onClose: () => {},
    onEditInCreate: () => {},
    onConfirm: () => {},
  }));

  assert.match(html, /修改重试云参数/);
  assert.match(html, /NO_RUNTIMES/);
  assert.match(html, /id="retry-runtime-account"/);
  assert.match(html, /id="retry-runtime-gpu-selection"/);
  assert.match(html, /id="retry-max-runtime"/);
  assert.match(html, /确认重试/);
  assert.match(html, /回创作页改生成参数/);
});
