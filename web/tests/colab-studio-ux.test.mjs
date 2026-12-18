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
  alias: 'Studio-Ultra',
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
  assert.equal(ready.pillSub, 'Studio-Ultra');

  const warm = describeColabRuntime({
    runtime: 'colab',
    settings: realSettings,
    accounts: [usableAccount],
    instances: [{ id: 'vm-1', state: 'retained_idle', gpu_reported: 'NVIDIA L4', account_id: 'acct-ultra' }],
    runtimeChoice: baseChoice,
  });
  assert.equal(warm.tone, 'warm');
  assert.equal(warm.pillLabel, 'L4 热机就绪');
  assert.equal(warm.pillSub, 'Studio-Ultra');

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
  assert.equal(allocNeeded.pillLabel, '需开启分配');
  assert.equal(allocNeeded.needsAllocationAccount?.account_id, 'acct-unallocated');

  const driveNeeded = describeColabRuntime({
    runtime: 'mock',
    settings: realSettings,
    accounts: [noDriveAccount],
    instances: [],
    runtimeChoice: baseChoice,
  });
  assert.equal(driveNeeded.tone, 'attention');
  assert.equal(driveNeeded.pillLabel, '需连接云盘');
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

test('CreatePanel replaces image, music and H3 parameter DOM on each workflow switch without duplicate keys', async t => {
  const { JSDOM } = await import('jsdom');
  const { window } = new JSDOM('<div id="root"></div>');
  window.matchMedia = () => Object.assign(new window.EventTarget(), { matches: false });
  Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
  t.after(() => {
    window.close();
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  });
  const { act, createElement, useEffect, useState } = requireFromWeb('react');
  const { createRoot } = requireFromWeb('react-dom/client');
  const { CreatePanel } = await loadSsrExports("export { CreatePanel } from './src/pages/CreatePage';", 'create-panel-dom.ts');
  t.mock.method(globalThis, 'fetch', async () => Response.json({ data: { curated: [], files: [], error: null } }));
  const errors = t.mock.method(console, 'error', () => {});

  const image = { modality: 'image', parameters: [
    { key: 'style_preset', label: 'MJ 风格预设', type: 'select', options: ['default', 'custom'] },
  ] };
  const video = { modality: 'video', parameters: [
    { key: 'length', type: 'integer', min: 22, max: 362, step: 17, default: 124 },
    { key: 'mode', type: 'select', options: ['fast', 'hq'] },
    { key: 'video_vae', type: 'select', options: ['original', 'seamless'] },
  ] };
  const workflows = ['krea2-moss-dual-t2i', 'minimax-h3-i2v', 'minimax-h3-ref2v'].map((key, i) => ({
    id: 'wf-' + i, workflow_key: key, model_id: i ? 'h3' : 'image', state: 'published', manifest: i ? video : image,
  }));

  const song = { id: 'music', workflow_key: 'ace-music-v1-flash', model_id: 'music', state: 'published',
    manifest: { modality: 'audio', parameters: { caption: { type: 'string' }, lyrics: { type: 'string' } } } };
  workflows.push(song);
  // Studio changes the workflow first, then clears the old schema while fetching the new one.
  function Workspace({ enabled = true } = {}) {
    const [workflowId, setWorkflowId] = useState(workflows[0].id);
    const [manifest, setManifest] = useState(null);
    useEffect(() => {
      setManifest(null);
      Promise.resolve(workflows.find(w => w.id === workflowId).manifest).then(setManifest);
    }, [workflowId]);
    return createElement(CreatePanel, {
      projectId: 'p', workflows: enabled ? workflows : workflows.slice(0, -1), workflowId, setWorkflowId, setModelId() {}, manifest, setLoras() {},
      models: [], presets: [], gallery: [], params: {}, runtime: 'mock', runtimeChoice: { lifecycle: 'save' },
      accounts: [], instances: [], batchCount: 1,
    });
  }

  const root = createRoot(document.getElementById('root'));
  const snapshots = [];
  try {
    await act(async () => root.render(createElement(Workspace)));
    const [toImage, toVideo, toMusic] = document.querySelectorAll('nav[aria-label="创作类型"] button');
    const model = document.querySelector('select[aria-label="模型选择"]');
    const snapshot = () => {
      assert.equal(document.querySelector('[aria-label="歌曲创作"]'), null);
      const panel = document.querySelector('aside[data-panel="parameters"]');
      assert.equal(panel.querySelectorAll('.paramList').length, 1, model.value);
      assert.equal(panel.querySelectorAll('.loraOptions').length, model.value.startsWith('minimax-h3-') ? 1 : 0);
      const fields = panel.querySelectorAll('.paramLabel > :first-child');
      snapshots.push([model.value, ...Array.from(fields, field => field.textContent)]);
    };
    snapshot();
    for (const button of [toVideo, toImage, toVideo]) {
      await act(async () => toMusic.click());
      assert.equal(document.querySelectorAll('[aria-label="歌曲创作"]').length, 1);
      assert.equal(document.querySelectorAll('.paramList, .loraOptions, aside[data-panel]').length, 0);
      assert.equal(document.querySelectorAll('[aria-label="歌曲参数"] select:first-of-type')[0].options.length, 31);
      await act(async () => button.click());
      snapshot();
    }
    await act(async () => {
      model.value = workflows[2].workflow_key;
      model.dispatchEvent(new window.Event('change', { bubbles: true }));
    });
    snapshot();
    await act(async () => toImage.click());
    snapshot();
    await act(async () => root.render(createElement(Workspace, { enabled: false })));
    assert.equal(toMusic.disabled, false);
    await act(async () => toMusic.click());
    assert.match(document.body.textContent, /尚未启用音乐生成工作流.*请联系管理员/);
    assert.equal(document.querySelector('.paramList'), null);
    await act(async () => toImage.click());
    assert.ok(document.querySelector('.paramList'));
  } finally {
    await act(async () => root.unmount());
  }
  const photo = ['krea2-moss-dual-t2i', 'MJ 风格预设'];
  const i2v = ['minimax-h3-i2v', '视频时长', '生成模式', '画风解码'];
  const ref2v = ['minimax-h3-ref2v', '视频时长', '生成模式', '画风解码'];
  const warnings = errors.mock.calls.map(call => String(call.arguments[0]))
    .filter(message => message.includes('Encountered two children with the same key'));
  assert.deepEqual({ warnings, snapshots }, { warnings: [], snapshots: [photo, i2v, photo, i2v, ref2v, photo] });
});

test('Studio React 19 createRoot switches grouped sidebar modalities across pages with zero duplicate keys or stale DOM', async t => {
  const { JSDOM } = await import('jsdom');
  const { window } = new JSDOM('<div id="root"></div>', { url: 'http://localhost/#gallery' });
  window.matchMedia = () => Object.assign(new window.EventTarget(), { matches: false });
  window.scrollTo = () => {};
  Object.assign(globalThis, {
    window,
    document: window.document,
    localStorage: window.localStorage,
    sessionStorage: window.sessionStorage,
    HTMLElement: window.HTMLElement,
    IS_REACT_ACT_ENVIRONMENT: true,
  });
  window.sessionStorage.setItem('colab-gpu-studio-token', 'test-token');
  t.after(() => {
    window.close();
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.localStorage;
    delete globalThis.sessionStorage;
    delete globalThis.HTMLElement;
    delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  });

  const { act, createElement } = requireFromWeb('react');
  const { createRoot } = requireFromWeb('react-dom/client');
  const { Studio } = await loadSsrExports("export { Studio } from './src/App';", 'studio-sidebar-dom.ts');
  const errors = t.mock.method(console, 'error', () => {});

  const imgManifest = {
    modality: 'image',
    parameters: [
      { key: 'prompt', label: '提示词', type: 'string', default: '' },
      { key: 'style_preset', label: 'MJ 风格预设', type: 'select', options: ['default', 'custom'] },
    ],
  };
  const vidManifest = {
    modality: 'video',
    parameters: [
      { key: 'prompt', label: '提示词', type: 'string', default: '' },
      { key: 'length', type: 'integer', min: 22, max: 362, step: 17, default: 124 },
      { key: 'mode', type: 'select', options: ['fast', 'hq'] },
    ],
  };
  const musicManifest = {
    modality: 'audio',
    parameters: {
      caption: { type: 'string', default: 'Indie pop' },
      lyrics: { type: 'string', default: '' },
      duration: { type: 'number', default: 120, min: 30, max: 600, step: 1 },
      output_format: { type: 'enum', default: 'mp3', options: ['mp3', 'wav', 'flac'] },
    },
  };
  const workflows = [
    { id: 'wf-img', workflow_key: 'krea2-moss-dual-t2i', workflow_version: '1.3.0', model_id: 'img', state: 'published', active: true, manifest: imgManifest },
    { id: 'wf-vid', workflow_key: 'minimax-h3-ref2v', workflow_version: '1.4.0', model_id: 'h3', state: 'published', active: true, manifest: vidManifest },
    { id: 'wf-aud', workflow_key: 'ace-music-v1-flash', workflow_version: '1.0.0', model_id: 'ace', state: 'published', active: true, manifest: musicManifest },
  ];
  const schemas = { 'wf-img': imgManifest, 'wf-vid': vidManifest, 'wf-aud': musicManifest };

  t.mock.method(globalThis, 'fetch', async (url) => {
    const pathname = new URL(String(url), 'http://localhost').pathname;
    if (pathname === '/api/me') return Response.json({ data: { id: 'owner', username: 'admin', role: 'admin' } });
    if (pathname === '/api/gpu/projects') return Response.json({ data: [{ id: 'proj-1', title: 'Studio' }] });
    if (pathname === '/api/gpu/models') return Response.json({ data: [] });
    if (pathname === '/api/gpu/workflows') return Response.json({ data: workflows });
    if (pathname.endsWith('/schema')) {
      const id = pathname.split('/').at(-2);
      return Response.json({ data: schemas[id] });
    }
    if (pathname === '/api/gpu/settings') return Response.json({ data: { real_enabled: false, offline_mode: true } });
    if (pathname === '/api/gpu/loras') return Response.json({ data: { curated: [], files: [], error: null } });
    return Response.json({ data: [] });
  });

  const flush = async () => {
    for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); });
  };

  const root = createRoot(document.getElementById('root'));
  try {
    await act(async () => root.render(createElement(Studio, { initialUser: { id: 'owner', username: 'admin', role: 'admin' } })));
    await flush();

    const nav = () => document.querySelector('nav[aria-label="工作区导航"]');
    const groupLabels = [...nav().querySelectorAll('.navGroupLabel')].map((el) => el.textContent);
    assert.deepEqual(groupLabels, ['创作', '管理']);

    const modBtn = (mod) => nav().querySelector(`button[data-modality="${mod}"]`);
    const tabBtn = (label) => [...nav().querySelectorAll('button:not(.navMobileCreate):not(.navModalityItem):not(.navLogoutBtn)')]
      .find((btn) => btn.textContent.includes(label));
    const activeSidebarLabels = () => [...nav().querySelectorAll('button:not(.navMobileCreate)[aria-current="page"]')]
      .map((btn) => btn.textContent.trim());

    // Started on #gallery
    assert.deepEqual(activeSidebarLabels(), ['作品']);

    // Direct jump: 作品 -> 图片生成
    await act(async () => modBtn('image').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['图片生成']);
    assert.equal(document.querySelectorAll('aside[data-panel="parameters"] .paramList').length, 1);
    assert.equal(document.querySelector('[aria-label="歌曲创作"]'), null);

    // Edit prompt in image draft
    const promptInput = document.querySelector('textarea[aria-label="提示词"]');
    const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value').set;
    await act(async () => {
      setter.call(promptInput, 'sunlit Tokyo desk draft');
      promptInput.dispatchEvent(new window.Event('input', { bubbles: true }));
    });
    await flush();

    // Direct switch: 图片生成 -> 视频生成 -> 音乐生成 -> 任务 -> 图片生成
    await act(async () => modBtn('video').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['视频生成']);
    assert.equal(document.querySelectorAll('aside[data-panel="parameters"] .paramList').length, 1);
    assert.equal(document.querySelectorAll('aside[data-panel="parameters"] .loraOptions').length, 1);
    assert.equal(document.querySelector('[aria-label="歌曲创作"]'), null);

    await act(async () => modBtn('audio').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['音乐生成']);
    assert.equal(document.querySelectorAll('[aria-label="歌曲创作"]').length, 1);
    assert.equal(document.querySelectorAll('.paramList, .loraOptions, aside[data-panel]').length, 0);

    await act(async () => tabBtn('任务').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['任务']);

    await act(async () => modBtn('image').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['图片生成']);
    assert.equal(document.querySelector('[aria-label="歌曲创作"]'), null);
    assert.equal(document.querySelector('textarea[aria-label="提示词"]').value, 'sunlit Tokyo desk draft');

    // Settings -> 视频生成 one-click jump
    await act(async () => tabBtn('设置').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['设置']);

    await act(async () => modBtn('video').click());
    await flush();
    assert.deepEqual(activeSidebarLabels(), ['视频生成']);
    assert.equal(document.querySelectorAll('aside[data-panel="parameters"] .paramList').length, 1);
  } finally {
    await act(async () => root.unmount());
  }

  const reactWarnings = errors.mock.calls.map((call) => call.arguments.map(String).join(' '))
    .filter((msg) => /same key|Warning:|Each child in a list/i.test(msg));
  assert.deepEqual(reactWarnings, []);
});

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
  const { buildGpuSpecOptions, CreatePanel, RuntimePolicyFields } = await loadSsrExports(
    `export { buildGpuSpecOptions } from './src/lib/colab-check.ts';
     export { CreatePanel } from './src/pages/CreatePage.tsx';
     export { RuntimePolicyFields } from './src/components/RuntimePolicyFields.tsx';`,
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
  assert.match(barSource, /<RuntimePolicyFields compact idPrefix="topbar-runtime"/);
  assert.match(barSource, /智能：短暂空闲保留（默认）/);
  assert.match(html, /智能：短暂空闲保留（默认）/);
  const compact = renderToStaticMarkup(React.createElement(RuntimePolicyFields, {
    compact: true, idPrefix: 'topbar-runtime', specs: liveSpecs, onChange: noop,
    value: { gpuSelection: 'specific', requestedSpec: liveSpecs[1].key, failureRetryMax: 17 },
  }));
  assert.match(compact, /id="topbar-runtime-gpu-spec"/);
  assert.match(compact, /value="specific"[^>]*>指定 GPU<\/option>/);
  assert.match(compact, /id="topbar-runtime-failure-retry"/);
  assert.match(compact, /id="topbar-runtime-failure-retry-limit"/);
  assert.match(compact, /id="topbar-runtime-failure-retry-max"/);
  assert.match(compact, /无限重试（直到成功或手动取消）/);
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
  assert.match(appSource, /useEffect\(\(\)\s*=>\s*\{\s*idempotencyKey\.current\s*=\s*'';\s*\},\s*\[projectId,\s*workflowId,\s*runtime,\s*batchCount,\s*params,\s*loras,\s*runtimeChoice\]\)/);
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

test('ComputePage shows storage modes and only reports host capacity with admin metrics', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { ComputePage } = await loadSsrExports(
    "export { ComputePage } from './src/pages/ComputePage.tsx';", 'compute-storage.ts',
  );
  const render = storage_status => renderToStaticMarkup(createElement(ComputePage, {
    settings: { storage: 'drive', storage_status }, usage: null,
  }));
  assert.match(render(undefined), />Google 云盘</);
  for (const [mode, label] of [
    ['drive_hot_cache', '热缓存 + Google 云盘'], ['drive_keep_local', 'Google 云盘（本地全量）'], ['local', '本站服务器'],
  ]) {
    const html = render({ mode, eviction_enabled: mode === 'drive_hot_cache' });
    assert.ok(html.includes(label));
    assert.doesNotMatch(html, /本地热缓存|服务器磁盘|云盘归档|\d+ (GB|MB|KB|B)\b/);
  }
  const gb = 1024 ** 3;
  const admin = {
    mode: 'drive_hot_cache', eviction_enabled: true, cache_used_bytes: gb, cache_max_bytes: 4 * gb,
    cached_artifact_count: 3, evicted_artifact_count: 7,
    disk_free_bytes: gb / 2, disk_total_bytes: 20 * gb, disk_low_warning: true,
  };
  const html = render(admin);
  assert.match(html, /本地热缓存.*1\.00 GB \/ 4\.00 GB.*本地 3 项 · 云盘归档 7 项/);
  assert.match(html, /服务器磁盘剩余.*512\.0 MB \/ 20\.00 GB.*role="alert">服务器磁盘空间不足/);
  assert.doesNotMatch(render({ ...admin, disk_low_warning: false }), /磁盘空间不足/);
  assert.match(render({ ...admin, disk_free_bytes: 0 }), /0 B \/ 20\.00 GB/);
  for (const mode of ['drive_keep_local', 'local']) {
    const disabled = render({
      ...admin, mode, eviction_enabled: false, cache_used_bytes: mode === 'local' ? 0 : 10 * gb, cache_max_bytes: 0,
    });
    assert.match(disabled, /本地热缓存.*未启用自动淘汰/);
    assert.doesNotMatch(disabled, /\/ 0 B/);
    assert.match(disabled, /服务器磁盘剩余.*512\.0 MB \/ 20\.00 GB.*role="alert">服务器磁盘空间不足/);
  }
  assert.match(render({ ...admin, cache_max_bytes: undefined }), /未启用自动淘汰.*服务器磁盘剩余/);
  assert.match(render({ ...admin, eviction_enabled: false }), /未启用自动淘汰/);
  const unavailable = render({ ...admin, cache_used_bytes: 0, disk_free_bytes: null, disk_total_bytes: null, disk_low_warning: null });
  assert.match(unavailable, /0 B \/ 4\.00 GB/);
  assert.doesNotMatch(unavailable, /服务器磁盘/);
});

test('GalleryPanel skips media requests for a full page of archived videos and preserves cached previews', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { GalleryPanel } = await loadSsrExports(
    "export { GalleryPanel } from './src/pages/GalleryPage.tsx';", 'gallery-storage.ts',
  );
  const render = (storage_location, count = 1, local_cached) => renderToStaticMarkup(createElement(GalleryPanel, {
    gallery: Array.from({ length: count }, (_, i) => ({ id: 'vid-' + i, mime: 'video/mp4', size: 1048576, storage_location, local_cached })),
    onOpen() {}, onFavorite() {}, onDelete() {},
  }));
  assert.doesNotMatch(render(undefined, 24, false), /<video|<img|preload="metadata"/);
  const archived = render('drive_only', 24);
  assert.equal(archived.match(/云盘归档 · 点击播放/g)?.length, 24);
  assert.match(archived, /1\.0 MB/);
  assert.doesNotMatch(archived, /<video|<img|preload="metadata"/);
  for (const mode of ['drive_cached', 'local', undefined]) {
    assert.match(render(mode), /<video[^>]+src="\/api\/assets\/vid-0\/download"[^>]+preload="metadata"/);
  }
});

test('App scopes media state to the open asset and routes Drive authorization through settings permissions', () => {
  const app = readFileSync('src/App.tsx', 'utf8');
  assert.match(app, /viewer\.storage_location === 'drive_only'.*云盘按需回源/);
  assert.match(app, /viewer\.storage_location === 'drive_cached'.*本地热缓存 · 已备云盘/);
  assert.match(app, /<ViewerMedia key=\{viewer\.id\}.*onSettings=\{\(\) => \{\s*setViewer\(null\);\s*openSettings\('accounts'\)/);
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
  assert.match(html, /<details class="foldable"><summary>更多运行设置（默认沿用上次）<\/summary>.*id="retry-runtime-queue-mode".*id="retry-runtime-failure-retry".*id="retry-max-runtime".*<\/details>/);
  assert.match(html, /id="retry-max-runtime"/);
  assert.match(html, /确认重试/);
  assert.match(html, /回创作页改生成参数/);
});

test('2:3 is the 832 × 1248 preset and blur snapping respects the manifest grid and bounds', async () => {
  const { buildSizes, snapSide } = await loadSsrExports(
    "export { buildSizes, snapSide } from './src/pages/CreatePage';", 'size.ts',
  );
  const portrait = buildSizes(832, 1248, 16, 512, 1536).find(s => s.label === '2:3');
  assert.deepEqual([portrait.w, portrait.h], [832, 1248]);
  assert.equal(snapSide(839, 16, 512, 1536), 832);
  assert.equal(snapSide(951, 32, 256, 1088), 960);
  assert.equal(snapSide(9999, 32, 256, 1088), 1088);
  assert.equal(snapSide(0, 16, 512, 1536), 512);
});

test('style chips show estimated minutes, automatic presets lock all six LoRAs and rebalance, custom unlocks them', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { GpuParamForm } = await loadSsrExports(
    "export { GpuParamForm } from './src/components/GpuParamForm';", 'style.ts',
  );
  const manifest = { parameters: {
    style_preset: { type: 'enum', default: 'mj', typical_minutes: { mj: 6 },
      options: ['mj', 'portrait', 'film', '纯 Krea2+MOSS', 'custom'] },
    rebalance_preset: { type: 'enum', advanced: true, options: ['a', 'b'] },
    ...Object.fromEntries(['krea_a', 'krea_b', 'krea_c', 'krea_d', 'krea_e', 'moss_realism']
      .map(id => ['lora_' + id, { type: 'number', min: 0, max: 2, step: .05, default: .5, advanced: true }])),
    seed: { type: 'integer', default: -1, min: 0, max: 4294967295 },
  } };
  const render = (section, values = {}) => renderToStaticMarkup(createElement(GpuParamForm, {
    section, manifest, values, workflowKey: 'krea2-moss-dual-t2i',
  }));
  const chips = render('options');
  assert.equal(chips.match(/aria-pressed=/g).length, 5);
  assert.match(chips, /约 6 分钟/);
  const locked = render('advanced');
  assert.equal(locked.match(/<fieldset[^>]*disabled/g).length, 7);
  assert.match(locked, /切换为自定义 LoRA/);
  assert.doesNotMatch(locked, /type="number"[^>]*value="-1"/);
  const custom = render('advanced', { style_preset: 'custom', seed: 25 });
  assert.doesNotMatch(custom, /<fieldset[^>]*disabled/);
  assert.equal(custom.match(/type="range"/g).length, 6);
  assert.match(custom, /id="gpu-seed"[^>]*value="25"/);
});

test('draft persists through a fresh module, is isolated per user/project/workflow and tolerates a full quota', async () => {
  const loadDrafts = () => loadSsrExports("export * from './src/lib/workflow-draft';", 'draft.ts');
  const previous = globalThis.localStorage;
  const data = new Map();
  globalThis.localStorage = { getItem: k => data.get(k), setItem: (k, v) => data.set(k, v) };
  try {
    const keys = ['user', 'project', 'workflow'];
    const params = { prompt: '海上的星光', seed: -1 };
    assert.equal((await loadDrafts()).writeWorkflowDraft(...keys, params), true);
    const fresh = await loadDrafts();
    assert.deepEqual(fresh.readWorkflowDraft(...keys), params);
    for (const key of keys) assert.equal(fresh.readWorkflowDraft(...keys.map(k => k === key ? k + '2' : k)), null);
    assert.equal(fresh.writeWorkflowDraft(...keys, { prompt: 'x'.repeat(100000) }), false);
    localStorage.setItem = () => { throw new DOMException('full', 'QuotaExceededError'); };
    assert.equal(fresh.writeWorkflowDraft(...keys, { prompt: '新草稿' }), false);
    assert.equal(fresh.readWorkflowDraft(...keys).prompt, '新草稿');
  } finally {
    if (previous === undefined) delete globalThis.localStorage;
    else globalThis.localStorage = previous;
  }
});

test('video handoff picks a published active version, preserves draft and never overwrites a full reference set', async () => {
  const { videoTarget, prefillVideo, swapReferenceTags } = await loadSsrExports(
    "export * from './src/lib/colab-studio';", 'handoff.ts',
  );
  const frame = { state: 'published', manifest: { parameters: { first_frame: { type: 'image' } } } };
  const refs = { state: 'published', active: true, manifest: { parameters:
    Array.from({ length: 6 }, (_, i) => ({ key: 'ref_' + (i + 1), type: 'image' })) } };
  const workflows = [{ ...refs, state: 'draft' }, frame, { ...refs, active: false }, refs];
  assert.equal(videoTarget(workflows, 'first_frame'), frame);
  assert.equal(videoTarget(workflows, 'ref_1'), refs);
  assert.equal(videoTarget([workflows[0]], 'ref_1'), undefined);
  const draft = { prompt: 'old', ref_1: 'a' };
  assert.equal(prefillVideo(frame, 'first_frame', {}, ['first']).first_frame, 'first');
  assert.deepEqual(prefillVideo(refs, 'ref_1', draft, ['b', 'c']), { ...draft, ref_2: 'b', ref_3: 'c' });
  assert.equal(prefillVideo(refs, 'ref_1', draft, ['b', 'c', 'd', 'e', 'f', 'g']), null);
  assert.equal(swapReferenceTags('<Picture 1> 和 @图2、@图10', 1, 2), '<Picture 2> 和 @图1、@图10');
});

test('gallery search includes prompt, workflow title, file, job number and supports all three sort orders', async () => {
  const { describeJob, searchGallery } = await loadSsrExports("export * from './src/lib/gallery';", 'gallery.ts');
  const jobs = new Map([['job-abc', describeJob({
    workflow_key: 'moss-image-sft-t2i', params: { prompt: '暖色调 Sunset' }, resolved_params: { seed: 222 },
  }, [])]]);
  const assets = [
    { id: 'a', filename: 'dawn.png', source_job_id: 'job-abc', size: 100, created_at: '2026-02-01' },
    { id: 'b', size: 50, created_at: '2026-01-01' },
    { id: 'c', size: 75, created_at: '2026-03-01' },
  ];
  const ids = (query, sort = 'newest') => searchGallery(assets, jobs, query, sort).map(a => a.id);
  for (const query of ['暖色调', 'sunSET', 'MOSS 文生图', 'DAWN', 'JOB-ABC']) assert.deepEqual(ids(query), ['a']);
  assert.deepEqual(ids(''), ['c', 'a', 'b']);
  assert.deepEqual(ids('', 'oldest'), ['b', 'a', 'c']);
  assert.deepEqual(ids('', 'largest'), ['a', 'c', 'b']);
  assert.equal(assets[0].id, 'a');
});

test('create shows one active pipeline, scoped recent outputs and the full queued batch estimate', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { CreatePanel } = await loadSsrExports("export { CreatePanel } from './src/pages/CreatePage';", 'create-batch.ts');
  const manifest = { modality: 'video', compute_spec: { accelerator: 'L4' }, parameters: {
    mode: { type: 'enum', options: ['fast8', 'hq'], typical_minutes: { fast8: 11 }, default: 'fast8' },
  } };
  const props = {
    manifest, models: [], projectId: 'p', workflowId: 'w', params: { mode: 'fast8' }, presets: [],
    workflows: [{ id: 'w', workflow_key: 'ref2v', state: 'published', manifest }],
    jobs: [{ id: 'j1', state: 'running', created_at: new Date().toISOString() }],
    batchCount: 3, runtime: 'colab', runtimeChoice: { lifecycle: 'smart' }, settings: realSettings,
    accounts: [usableAccount], instances: [], completedIds: new Set(['j0']),
    outputs: [{ id: 'img', filename: 'my-image.png', mime: 'image/png', project_id: 'p', source_job_id: 'j0' },
      { id: 'foreign', filename: 'other.png', mime: 'image/png', project_id: 'other' }],
  };
  const render = () => renderToStaticMarkup(createElement(CreatePanel, props));
  const html = render();
  assert.match(html, /加入 L4 排队（共 3 条）/);
  assert.match(html, /预计约 33 分钟/);
  assert.match(html, /申请 GPU.*恢复模型.*采样生成.*保存作品.*已用/);
  assert.match(html, /近期作品.*my-image.png.*刚完成/);
  assert.doesNotMatch(html, /other\.png/);
  props.jobs.push({ id: 'j2', state: 'failed', updated_at: new Date().toISOString() });
  const failure = render();
  assert.match(failure, /最近任务失败/);
  assert.doesNotMatch(failure, /采样生成/);
});

test('job errors strip terminal codes, show the Python cause and convert both log clocks to local time', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { cleanLog, errorSummary, localLog, JobHistoryDetails, TasksPanel } = await loadSsrExports(`
    export { cleanLog, errorSummary, localLog } from './src/lib/job-detail-copy';
    export { JobHistoryDetails } from './src/components/JobHistoryDetails';
    export { TasksPanel } from './src/pages/JobsPage';
  `, 'job-history-ux.ts');
  const text = 'Traceback (most recent call last):\n  File "worker.py"\n\x1b[32mRuntimeError: 显存不足\x1b[0m\ncomfy.log';
  assert.equal(errorSummary(text), 'RuntimeError: 显存不足');
  assert.equal(cleanLog('\\u001b[32mx\\x1b[0m'), 'x');
  const iso = '2026-01-01T23:12:34Z';
  const date = new Date(iso);
  const time = date.toLocaleTimeString(undefined, { hourCycle: 'h23' });
  assert.equal(localLog('[23:12:34 UTC]', iso), `[${time}]`);
  assert.equal(localLog(iso), date.toLocaleString());
  const history = state => renderToStaticMarkup(createElement(JobHistoryDetails, { job: {
    state, stage: 'sampling', runtime_logs: { worker: '[23:12:34 UTC] OK', collected_at: date.getTime() / 1000 },
    events: [{ created_at: iso, message: '结束' }],
  }}));
  const html = history('completed');
  assert.ok(html.includes(date.toLocaleString() + ' · 结束'));
  assert.ok(html.includes(`[${time}] OK`));
  assert.doesNotMatch(html, /UTC|当前阶段|<details[^>]* open/);
  assert.match(history('failed'), /<details[^>]* open/);
  const queue = renderToStaticMarkup(createElement(TasksPanel, {
    jobs: [{ id: 'j1', state: 'failed', error_message: text }, {
      id: 'j2', state: 'completed', workflow_key: 'minimax-h3-i2v', resolved_params: { prompt: '蓝色光影' },
    }],
    gallery: [{ id: 'video', mime: 'video/mp4', source_job_id: 'j2', storage_location: 'drive_only' }],
  }));
  assert.match(queue, /失败 1.*RuntimeError: 显存不足.*点详情看完整日志/);
  assert.match(queue, /云盘归档.*图生视频（首帧）.*蓝色光影.*查看作品/);
  assert.doesNotMatch(queue, /Traceback|comfy\.log|\/video\/download/);
});

test('usage respects roles and metering thresholds for quota, disk and hot cache', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { ComputePage } = await loadSsrExports("export { ComputePage } from './src/pages/ComputePage';", 'meters.ts');
  const usage = {
    daily_estimated_units: 5.8, daily_limit: 100, monthly_estimated_units: 80, monthly_limit: 100,
    reconciliation: { measured_jobs: 0, recent: ['completed', 'failed', 'running'].map(state => ({ job_id: state.slice(0, 2), state })) },
  };
  const render = (isAdmin, low, used = 90) => renderToStaticMarkup(createElement(ComputePage, {
    usage, isAdmin, onManageFiles() {}, settings: { storage_status: {
      mode: 'drive_hot_cache', eviction_enabled: true, cache_used_bytes: used, cache_max_bytes: 100,
      disk_total_bytes: 100, disk_free_bytes: 40, disk_low_warning: low,
    } },
  }));
  assert.match(render(false), /我的日\/月配额.*5.80 \/ 100 CU · 5.8%.*个人近 31 天预估.*80.00 \/ 100 CU/);
  assert.doesNotMatch(render(false), /我的任务对账|独占实测/);
  assert.match(render(true, true), /本地热缓存占用" data-tone="warn".*服务器磁盘占用" data-tone="danger".*去作品库整理大文件/);
  for (const [used, tone] of [[74, 'good'], [75, 'warn'], [90, 'warn'], [91, 'danger']]) {
    assert.ok(render(true, false, used).includes(`本地热缓存占用" data-tone="${tone}"`));
  }
  assert.match(render(true), /暂无可对账任务.*已完成.*失败.*运行中/);
  assert.doesNotMatch(render(true), /独占实测<\/small>/);
  usage.reconciliation.measured_jobs = 2;
  assert.match(render(true), /按费率估算/);
});

test('GalleryPanel renders a unified download link on every card and hides duplicate AudioTrackCard download', async () => {
  const { createElement } = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { GalleryPanel, AudioTrackCard, AudioPlayerProvider } = await loadSsrExports(
    `export { GalleryPanel } from './src/pages/GalleryPage.tsx';
     export { AudioTrackCard } from './src/components/AudioTrackCard.tsx';
     export { AudioPlayerProvider } from './src/components/AudioPlayerProvider.tsx';`,
    'gallery-unified-download-ssr.ts',
  );
  const gallery = [
    { id: 'img-1', mime: 'image/png', filename: 'pic.png', source_job_id: 'j1' },
    { id: 'vid-1', mime: 'video/mp4', filename: 'clip.mp4', source_job_id: 'j2', storage_location: 'drive_only' },
    { id: 'aud-1', mime: 'audio/flac', filename: 'song.flac', source_job_id: 'j3' },
    { id: 'diag-1', mime: 'application/json', filename: 'trace.json', source_job_id: 'j4' },
  ];
  const html = renderToStaticMarkup(createElement(
    AudioPlayerProvider,
    { projectId: 'proj-1' },
    createElement(GalleryPanel, {
      gallery,
      onOpen() {},
      onFavorite() {},
      onRename: async () => true,
      onDelete() {},
      onReuse() {},
    }),
  ));
  for (const item of gallery) {
    const matches = html.match(new RegExp(`href="/api/assets/${item.id}/download"`, 'g')) ?? [];
    assert.equal(matches.length, 1);
    assert.match(html, new RegExp(`class="tileMetaActions"><a class="starBtn" href="/api/assets/${item.id}/download" download="${item.filename}" aria-label="下载 ${item.filename}" title="下载">`));
  }
  assert.doesNotMatch(html, /aria-label="下载 FLAC"/);

  const standalone = renderToStaticMarkup(createElement(
    AudioPlayerProvider,
    { projectId: 'proj-1' },
    createElement(AudioTrackCard, { asset: gallery[2] }),
  ));
  assert.match(standalone, /class="tools">.*aria-label="下载 FLAC"/);

  const viewerAudio = renderToStaticMarkup(createElement(
    AudioPlayerProvider,
    { projectId: 'proj-1' },
    createElement(AudioTrackCard, { asset: gallery[2], showDownload: false }),
  ));
  assert.doesNotMatch(viewerAudio, /class="tools"/);
  assert.doesNotMatch(viewerAudio, /download="/);

  const gpuCss = readFileSync('src/gpu.module.css', 'utf8');
  assert.match(gpuCss, /\.starBtn\s*\{[^}]*text-decoration:\s*none;/);
});

test('Gallery audio cards stay single-column with stacked progress and viewer stage anchors fullscreen/solo controls', async t => {
  const gpuCss = readFileSync('src/gpu.module.css', 'utf8');
  assert.doesNotMatch(gpuCss, /\.tile:has\(\.audioMedia\)\s*\{\s*grid-column:\s*span 2/);
  assert.doesNotMatch(gpuCss, /\.galleryGrid\[data-tracks=true\]\s*\.tile\s*\{\s*grid-column:\s*1 \/ -1/);
  assert.doesNotMatch(gpuCss, /@media\s*\(max-width:\s*640px\)\s*\{\s*\.tile:has\(\.audioMedia\)/);
  assert.match(gpuCss, /\.tile\s+\.audioMedia\s*\{\s*aspect-ratio:\s*1\s*\/\s*1/);
  assert.match(gpuCss, /\.viewerStageTools\s*\{[^}]*position:\s*absolute;\s*top:\s*10px;\s*right:\s*10px;\s*z-index:\s*4/);
  assert.match(gpuCss, /\.dialog\.viewerDialog\[data-solo="true"\]/);

  const trackCss = readFileSync('src/components/AudioTrackCard.module.css', 'utf8');
  assert.match(trackCss, /\.progress\[data-stacked="true"\]\s+input\s*\{[^}]*width:\s*100%/);
  assert.match(trackCss, /\.times\s*\{[^}]*justify-content:\s*space-between/);

  const { JSDOM } = await import('jsdom');
  const { window } = new JSDOM('<div id="root"></div>', { url: 'http://localhost/#gallery' });
  window.matchMedia = () => Object.assign(new window.EventTarget(), { matches: false });
  window.scrollTo = () => {};
  Object.assign(globalThis, {
    window,
    document: window.document,
    localStorage: window.localStorage,
    sessionStorage: window.sessionStorage,
    HTMLElement: window.HTMLElement,
    IS_REACT_ACT_ENVIRONMENT: true,
  });
  window.sessionStorage.setItem('colab-gpu-studio-token', 'test-token');
  t.after(() => {
    window.close();
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.localStorage;
    delete globalThis.sessionStorage;
    delete globalThis.HTMLElement;
    delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  });

  const { act, createElement } = requireFromWeb('react');
  const { createRoot } = requireFromWeb('react-dom/client');
  const { Studio } = await loadSsrExports("export { Studio } from './src/App';", 'studio-viewer-solo-dom.ts');
  const gallery = [
    { id: 'img-1', project_id: 'proj-1', mime: 'image/png', filename: 'pic.png', source_job_id: 'j1' },
    { id: 'vid-1', project_id: 'proj-1', mime: 'video/mp4', filename: 'clip.mp4', source_job_id: 'j2', local_cached: true },
    { id: 'aud-1', project_id: 'proj-1', mime: 'audio/mpeg', filename: 'song.mp3', source_job_id: 'j3', duration_seconds: 119 },
  ];
  t.mock.method(globalThis, 'fetch', async (url) => {
    const pathname = new URL(String(url), 'http://localhost').pathname;
    if (pathname === '/api/me') return Response.json({ data: { id: 'owner', username: 'admin', role: 'admin' } });
    if (pathname === '/api/gpu/projects') return Response.json({ data: [{ id: 'proj-1', title: 'Studio' }] });
    if (pathname === '/api/gpu/gallery') return Response.json({ data: gallery });
    if (pathname === '/api/gpu/settings') return Response.json({ data: { real_enabled: false, offline_mode: true } });
    return Response.json({ data: [] });
  });

  const flush = async () => {
    for (let i = 0; i < 4; i++) await act(async () => { await Promise.resolve(); });
  };
  const root = createRoot(document.getElementById('root'));
  try {
    await act(async () => root.render(createElement(Studio, { initialUser: { id: 'owner', username: 'admin', role: 'admin' } })));
    await flush();

    // Gallery card retains Powered by ACE Music attribution
    const cardCredit = document.querySelector('.audioMedia a[href="https://acemusic.ai"]');
    assert.equal(cardCredit?.textContent, 'Powered by ACE Music');

    // Open image viewer
    await act(async () => {
      document.querySelector('button[aria-label="查看 pic.png"]').click();
    });
    const dialog = () => document.querySelector('[role="dialog"][aria-label="查看作品"]');
    const headActions = dialog().querySelector('.viewerHeadActions');
    assert.doesNotMatch(headActions.textContent, /全屏查看/);
    assert.match(headActions.textContent, /1 \/ 3/);

    const stage = dialog().querySelector('.viewerStage');
    const stageTools = () => stage.querySelector('.viewerStageTools');
    assert.ok(stageTools(), 'fullscreen controls should be inside .viewerStage');
    assert.deepEqual(
      [...stageTools().querySelectorAll('button')].map((b) => b.textContent.trim()),
      ['纯图全屏', '全屏'],
    );

    // Click image to enter solo mode
    const img = () => stage.querySelector('img.viewerImage');
    assert.equal(img().getAttribute('title'), '点击单独全屏查看');
    await act(async () => { img().click(); });
    assert.equal(dialog().getAttribute('data-solo'), 'true');
    assert.equal(img().getAttribute('title'), '点击退出纯屏');
    assert.deepEqual(
      [...stageTools().querySelectorAll('button')].map((b) => b.textContent.trim()),
      ['退出纯屏', '全屏'],
    );

    // Pressing Escape exits solo mode first without closing viewer dialog
    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' }));
    });
    assert.ok(dialog(), 'viewer dialog must stay open after Escape exits solo mode');
    assert.equal(dialog().hasAttribute('data-solo'), false);

    // Fullscreenchange updates the stage fullscreen button dynamically
    let fsEl = dialog();
    Object.defineProperty(document, 'fullscreenElement', { configurable: true, get: () => fsEl });
    await act(async () => { document.dispatchEvent(new window.Event('fullscreenchange')); });
    assert.deepEqual(
      [...stageTools().querySelectorAll('button')].map((b) => b.textContent.trim()),
      ['纯图全屏', '退出全屏'],
    );
    fsEl = null;
    await act(async () => { document.dispatchEvent(new window.Event('fullscreenchange')); });
    assert.deepEqual(
      [...stageTools().querySelectorAll('button')].map((b) => b.textContent.trim()),
      ['纯图全屏', '全屏'],
    );

    // Switch to video: single click does not toggle solo, double click toggles solo
    await act(async () => { stage.querySelector('button[aria-label="下一件作品"]').click(); });
    const video = () => stage.querySelector('video.viewerVideo');
    assert.ok(video());
    assert.deepEqual(
      [...stageTools().querySelectorAll('button')].map((b) => b.textContent.trim()),
      ['纯视频全屏', '全屏'],
    );
    await act(async () => { video().click(); });
    assert.equal(dialog().hasAttribute('data-solo'), false);
    await act(async () => { video().dispatchEvent(new window.MouseEvent('dblclick', { bubbles: true })); });
    assert.equal(dialog().getAttribute('data-solo'), 'true');
    assert.equal(stageTools().querySelector('button').textContent.trim(), '退出纯屏');

    // Switch to audio: automatically resets soloMedia and hides visual overlay
    await act(async () => { stage.querySelector('button[aria-label="下一件作品"]').click(); });
    assert.equal(dialog().hasAttribute('data-solo'), false);
    assert.equal(stageTools(), null);
    assert.equal(stage.querySelector('a[href="https://acemusic.ai"]')?.textContent, 'Powered by ACE Music');

    // Escape closes viewer when not in solo mode
    await act(async () => {
      window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' }));
    });
    assert.equal(dialog(), null);
  } finally {
    await act(async () => root.unmount());
  }
});
