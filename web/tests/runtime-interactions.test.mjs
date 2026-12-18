import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';
import { setImmediate } from 'node:timers/promises';
import { build } from 'esbuild';

// Shallow render with persistent state and refs so real handlers can be exercised without a browser.
const require = createRequire(import.meta.url);
let state, cursor, effects;
const hooks = {
  ...require('react'),
  useState(initial) {
    const i = cursor++;
    if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial;
    const slots = state;
    return [slots[i], next => { slots[i] = typeof next === 'function' ? next(slots[i]) : next; }];
  },
  useRef(initial) { return hooks.useState(() => ({ current: initial }))[0]; },
  useSyncExternalStore: (_, __, server) => server(),
  useId: () => 'test-id',
  useMemo: fn => fn(),
  useCallback: fn => fn,
  useEffect(fn) { effects.push(fn); },
};
const { outputFiles } = await build({
  stdin: { contents: `
    export { AudioTrackCard } from './src/components/AudioTrackCard';
    export { MusicCreatePanel } from './src/components/MusicCreatePanel';
    export { CreatePanel } from './src/pages/CreatePage';
    export { GalleryPanel } from './src/pages/GalleryPage';
    export { ShareAssetDialog } from './src/components/ShareAssetDialog';
    export * from './src/lib/workflow-draft';
    export { default as App, Studio, ViewerMedia, ViewerInfo, Toast, identityLabel, studioRoute } from './src/App';
    export { JobCancelButton } from './src/components/JobCancelButton';
    export { TasksPanel, DeleteJobsDialog } from './src/pages/JobsPage';
    export { SettingsPanel } from './src/pages/SettingsPage';
    export { RetryCloudDialog } from './src/components/RetryCloudDialog';
    export { ComputeResourcesSection, ThemePicker } from './src/pages/ComputePage';
    export { WorkflowsPanel } from './src/pages/WorkflowManager';
    export { BudgetEditor } from './src/components/CuBudget';
    export { AccountDirectory } from './src/components/AccountDirectory';
    export { InstanceCenter } from './src/components/InstanceCenter';
    export { LoraPicker, LoraResources } from './src/components/VideoLoras';
    export * from './src/lib/video-loras';
    export { ComfyImportWizard } from './src/components/ComfyImportWizard';
    export { UserManagementPanel, PasswordField } from './src/components/UserManagementPanel';
    export { VisualAssetSlots } from './src/components/VisualAssetSlots';
    export { RuntimePolicyFields } from './src/components/RuntimePolicyFields';
    export { RuntimeSelection } from './src/components/RuntimeSelection';
    export { ColabRuntimeBar } from './src/components/ColabRuntimeBar';
  `, resolveDir: process.cwd() },
  bundle: true, platform: 'node', format: 'cjs', jsx: 'automatic', write: false,
  external: ['react', 'react-dom', 'lucide-react'], loader: { '.module.css': 'empty' },
  define: { 'import.meta.env.VITE_API_BASE_URL': '"https://studio.test"' },
});
const mod = { exports: {} };
new Function('require', 'module', 'exports', outputFiles[0].text)(
  id => id === 'react' ? hooks : require(id), mod, mod.exports,
);
const { Studio, CreatePanel, GalleryPanel, ViewerMedia, Toast, identityLabel, studioRoute, JobCancelButton, TasksPanel, ThemePicker, WorkflowsPanel, AccountDirectory, InstanceCenter, UserManagementPanel, VisualAssetSlots,
  RuntimePolicyFields, RuntimeSelection, ColabRuntimeBar } = mod.exports;
globalThis.window = { setTimeout, clearTimeout };
globalThis.sessionStorage = { getItem: key => key === 'colab-gpu-studio-token' ? 'test-token' : null };

function render(Component, props) {
  const slots = [];
  return predicate => {
    effects = [];
    state = slots;
    cursor = 0;
    function find(node) {
      if (Array.isArray(node)) {
        for (const child of node) {
          const match = find(child);
          if (match) return match;
        }
      } else if (node?.props) {
        if (predicate(node.props, node.type)) return node.props;
        return find(node.props.children);
      }
    }
    return find(Component(props));
  };
}
const button = text => (props, type) => type === 'button' && [props.children].flat().includes(text);
const change = (input, value) => input.onChange({ target: { value } });

function switchTab(studio, tab) {
  studio((p, type) => type === 'button' && p.children?.some?.(child => child?.props?.children === tab)).onClick();
}

function studioView(t, hash = '#create') {
  const original = window;
  globalThis.window = Object.assign(new EventTarget(), {
    location: { search: '', pathname: '/', hash }, scrollTo() {}, setTimeout, clearTimeout,
    setInterval() {}, clearInterval() {},
  });
  t.after(() => { globalThis.window = original; });
  return render(Studio, { initialUser: { id: 'member', role: 'user', username: 'member' } });
}

test('identity and hash routes keep the username and restore valid settings sections', () => {
  const admin = { id: 'owner', role: 'admin', username: 'admin' };
  assert.equal(identityLabel({ ...admin, display_name: '超级管理员' }), 'admin · 超级管理员');
  assert.equal(identityLabel({ ...admin, display_name: 'Alex' }), 'Alex · 超级管理员');
  assert.equal(identityLabel({ username: 'alice', role: 'user' }), 'alice');
  assert.deepEqual(studioRoute('#settings/resources'), { tab: '设置', section: 'resources' });
  assert.equal(studioRoute('#settings/unknown').section, undefined);
  assert.equal(studioRoute('#gallery').tab, '作品');
  assert.equal(studioRoute('#jobs').tab, '任务');
  assert.equal(studioRoute('#unknown').tab, '创作');
});

test('toasts dismiss manually, expire after four seconds except errors, and cancel stale timers', t => {
  let timer;
  t.mock.method(window, 'setTimeout', (fn, ms) => timer = { fn, ms });
  t.mock.method(window, 'clearTimeout', id => { if (id === timer) timer = undefined; });
  for (const tone of ['info', 'success', 'error']) {
    let closed = false;
    const view = render(Toast, { notice: { tone, message: '消息' }, dismiss: () => { closed = true; } });
    assert.equal(view(p => p['data-tone'] === tone).role, tone === 'error' ? 'alert' : 'status');
    const cleanup = effects[0]();
    if (tone === 'error') assert.equal(timer, undefined);
    else {
      assert.equal(timer.ms, 4000);
      timer.fn();
      assert.equal(closed, true);
      cleanup();
      assert.equal(timer, undefined);
    }
    closed = false;
    view(p => p['aria-label'] === '关闭通知').onClick();
    assert.equal(closed, true);
  }
});

test('theme picker exposes exactly three pressed-state buttons without a duplicate selector', () => {
  const view = render(ThemePicker, {});
  const group = view(p => p.role === 'group');
  assert.deepEqual(group.children.map(item => item.props['aria-pressed']), [true, false, false]);
  assert.equal(view((_, type) => type === 'select'), undefined);
  view(button('跟随系统')).onClick();
  assert.equal(view(button('跟随系统'))['aria-pressed'], true);
});

test('queued jobs cancel immediately while execution requires explicit confirmation', () => {
  for (const state of ['queued', 'waiting_for_capacity', 'running', 'loading', 'preparing', 'uploading']) {
    const cancelled = [];
    const jobs = render(TasksPanel, { jobs: [{ id: 'job', state }], onCancel: id => cancelled.push(id) });
    const view = render(JobCancelButton, jobs((_, type) => type === JobCancelButton));
    view(button('取消')).onClick();
    if (!['queued', 'waiting_for_capacity'].includes(state)) {
      view(button('暂不')).onClick();
      assert.equal(view(button('确认取消')), undefined);
      view(button('取消')).onClick();
      assert.deepEqual(cancelled, []);
      view(button('确认取消')).onClick();
    }
    assert.deepEqual(cancelled, ['job']);
  }
});

test('viewer keeps multiline preset lyrics, respects resolved overrides and skips blanks', () => {
  const job = { id: 'j', preset_id: 'p', params: { caption: 'Jazz' }, resolved_params: { lyrics: ' [Verse]\nRain\n[Chorus]\nWind ' } };
  const props = { asset: { source_job_id: 'j', mime: 'audio/wav' }, jobs: [job], workflows: [] };
  const view = render(mod.exports.ViewerInfo, props);
  const paragraph = (_, type) => type === 'p';
  assert.equal(view(paragraph).children, '[Verse]\nRain\n[Chorus]\nWind');
  job.params.lyrics = 'original';
  job.resolved_params.lyrics = '   \n ';
  assert.equal(view(paragraph), undefined);
  delete job.resolved_params.lyrics;
  assert.equal(view(paragraph).children, 'original');
  props.asset.mime = 'image/png';
  assert.equal(view(paragraph), undefined);
});

test('imported music uses its six controls and the same allowlist when saving a preset', async t => {
  const studio = studioView(t);
  const parameters = {
    caption: { type: 'string', default: 'Jazz' }, lyrics: { type: 'string', default: '' },
    duration: { type: 'number', default: 120, min: 0.08, max: 600, step: 0.04 },
    use_abc: { type: 'boolean', default: true }, loop_depth: { type: 'integer', default: 2, min: 1, max: 20, step: 1 },
    seed: { type: 'integer', default: -1, min: -1, max: 2147483647, step: 1 },
  };
  const schema = { parameters, modality: 'audio' };
  const workflow = { id: 'song', workflow_key: 'imported-t2m', model_id: 'ace', state: 'published', manifest: schema };
  const data = { projects: [{ id: 'p' }], workflows: [workflow], me: { id: 'member' }, schema };
  const requests = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const path = new URL(url).pathname;
    if (path === '/api/gpu/presets' && init.method === 'POST') {
      const preset = JSON.parse(init.body);
      requests.push(preset);
      const invalid = Object.keys(preset.overrides).some(key => !Object.hasOwn(parameters, key));
      return invalid ? Response.json({ error: '未知参数' }, { status: 400 }) : Response.json({ data: { ...preset, id: 'saved' } });
    }
    return Response.json({ data: data[path.split('/').at(-1)] ?? [] });
  });
  for (let i = 0; i < 2; i++) {
    studio(() => false);
    const cleanups = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(cleanup => cleanup?.());
  }
  const create = () => studio((_, type) => type === CreatePanel);
  const stale = { steps: 15, cfg: 1, output_format: 'wav' };
  create().setParams({ ...create().params, ...stale });
  const panel = render(CreatePanel, create());
  const music = render(mod.exports.MusicCreatePanel, panel((_, type) => type === mod.exports.MusicCreatePanel));
  assert.equal(music(p => p['aria-label'] === '输出格式'), undefined);
  assert.equal(music(p => p.name === 'steps' || p.name === 'cfg'), undefined);
  assert.equal(music(p => p.name === 'seed').max, 2147483647);
  assert.equal(music(p => p.type === 'checkbox' && !p.role).checked, true);
  const depth = music(p => p.name === 'loop_depth');
  assert.deepEqual([depth.min, depth.max, depth.step, depth.value], [1, 20, 1, '2']);
  depth.onChange({ target: { value: '20', valueAsNumber: 20 } });
  const expected = { caption: 'Jazz', lyrics: '', duration: 120, use_abc: true, loop_depth: 20, seed: -1 };
  assert.deepEqual(create().params, expected);
  // A stale draft can also reach savePreset without an editor change.
  create().setParams({ ...expected, ...stale });
  create().onSavePreset('deep');
  await setImmediate();
  assert.deepEqual(requests, [{ name: 'deep', workflow_version_id: 'song', overrides: expected }]);
  assert.equal(create().presets[0].id, 'saved');
});

test('viewer probes failed media, lets users retry and directs authorization errors to settings', async () => {
  for (const [tag, mime, code, message] of [
    ['video', 'video/mp4', 'DRIVE_RATE_LIMITED', 'Google Drive 访问触发临时限流，请稍后重试'],
    ['img', 'image/png', 'DRIVE_AUTH_REQUIRED', '请重新授权 Google Drive'],
    [mod.exports.AudioTrackCard, 'audio/mpeg', 'DRIVE_ACCOUNT_DISCONNECTED', 'Google 账号已断开连接'],
    ['video', 'video/mp4', 'DRIVE_ASSET_NOT_FOUND', '该作品在 Google Drive 中已不存在'],
  ]) {
    let opened = false;
    const view = render(ViewerMedia, { viewer: { id: 'clip', mime }, isAdmin: true, onSettings() { opened = true; } });
    const retryable = code === 'DRIVE_RATE_LIMITED';
    const auth = code === 'DRIVE_AUTH_REQUIRED' || code === 'DRIVE_ACCOUNT_DISCONNECTED';
    const media = (_, type) => type === tag;
    let request;
    globalThis.fetch = async url => {
      request = url;
      return Response.json({ error: { code, message, retryable } }, { status: retryable ? 503 : auth ? 409 : 404 });
    };
    const probe = view(media).onError();
    assert.ok(view(p => p.role === 'status'));
    await probe;
    assert.equal(request, 'https://studio.test/api/assets/clip/download');
    assert.equal(view(media), undefined);
    assert.ok(view(p => p.role === 'alert'));
    assert.ok(view(p => p.children === message));
    assert.equal(Boolean(view(button('前往设置'))), auth);
    assert.equal(Boolean(view(button('重试加载'))), retryable);
    if (auth) {
      view(button('前往设置')).onClick();
      assert.equal(opened, true);
      const member = render(ViewerMedia, { viewer: { id: 'clip', mime }, isAdmin: false });
      await member(media).onError();
      assert.ok(member(p => p.children === '请联系管理员重新授权共享账号。'));
      assert.equal(member(button('前往设置')), undefined);
    }
    if (retryable) {
      view(button('重试加载')).onClick();
      assert.equal(view(media).src, '/api/assets/clip/download');
      assert.equal(view(p => p.role === 'alert'), undefined);
    }
  }
});

test('a late probe stays with its old viewer and a successful probe gives a generic preview fallback', async () => {
  const pending = Promise.withResolvers();
  globalThis.fetch = () => pending.promise;
  const old = render(ViewerMedia, { viewer: { id: 'a', mime: 'video/mp4' } });
  const probe = old(p => p.onError).onError();
  const current = render(ViewerMedia, { viewer: { id: 'b', mime: 'image/png' } });
  assert.ok(current(p => p.onError));
  pending.resolve(Response.json({ error: { code: 'DRIVE_AUTH_REQUIRED', message: '授权失效' } }, { status: 409 }));
  await probe;
  assert.equal(current(p => p.role === 'alert'), undefined);
  globalThis.fetch = async () => new Response('x', { status: 206 });
  await current(p => p.onError).onError();
  assert.ok(current(p => p.children === '无法预览此文件，请重试或下载后查看。'));
  assert.ok(current(button('重试加载')));
  assert.equal(current(button('前往设置')), undefined);
});

test('multi-reference drop skips GIF and missing MIME, uploads supported images and explains the restriction', async () => {
  const uploads = [];
  const view = render(VisualAssetSlots, {
    entries: ['ref_1', 'ref_2'].map(key => ({ key, param: { type: 'image' } })),
    assets: [], values: {}, uploadProgress: {}, onPatchParams() {},
    async onUpload(file) { uploads.push(file.name); return { id: file.name }; },
  });
  const files = [{ name: 'x.gif', type: 'image/gif' }, { name: 'x', type: '' }, { name: 'y.png', type: 'image/png' }];
  view(p => p.onDrop).onDrop({ preventDefault() {}, dataTransfer: { files } });
  await setImmediate();
  assert.deepEqual(uploads, ['y.png']);
  assert.match(view(p => p.role === 'alert').children, /PNG、JPEG 和 WebP/);
});

for (const retain of [true, false]) {
  test(`${retain ? 'retain' : 'unretain'} uses fresh rows and renews the key only after a conflict`, async () => {
    const row = version => ({ id: 'vm', state: 'retained_idle', version });
    let refreshes = 0;
    const refresh = Promise.withResolvers();
    const props = {
      instances: [row(1)],
      async onRefresh() {
        refreshes++;
        await refresh.promise;
        props.instances = [row(3)];
      },
    };
    const view = render(InstanceCenter, props);
    const requests = [];
    globalThis.fetch = async (_, init) => {
      requests.push({ key: init.headers.get('Idempotency-Key'), body: JSON.parse(init.body) });
      if (requests.length === 1) throw new Error('offline');
      if (requests.length === 2) return Response.json({ error: { code: 'INSTANCE_CONFLICT' } }, { status: 409 });
      return Response.json({ data: row(4) });
    };
    view((p, type) => p['aria-pressed'] === undefined && button(retain ? '保留' : '取消保留')(p, type)).onClick();
    props.instances = [row(2)];
    if (retain) {
      change(view(p => p.type === 'number'), '1440');
      assert.equal(view(p => p.type === 'number').value, 30);
    }
    for (const count of [0, 1, 2]) {
      view(button(retain ? '确认保留' : '确认取消保留')).onClick();
      await setImmediate();
      assert.equal(refreshes, count);
      if (count === 1) {
        assert.equal(view(button('提交中…')).disabled, true);
        refresh.resolve();
        await setImmediate();
      }
    }
    assert.deepEqual(requests.map(r => r.body.expected_version), [2, 2, 3]);
    assert.ok(requests.every(r => r.body.idle_minutes === (retain ? 30 : 0)));
    assert.ok(requests[0].key);
    assert.equal(requests[0].key, requests[1].key);
    assert.notEqual(requests[1].key, requests[2].key);
    assert.equal(view(p => p.role === 'dialog'), undefined);
  });
}

test('admin can stop a user with only an idle instance', async () => {
  const view = render(UserManagementPanel, {});
  const user = { id: 'member', username: 'member', stats: { active_jobs: 0, active_instances: 1 } };
  const writes = [];
  globalThis.fetch = async (url, init) => {
    if (init.method) writes.push([init.method, url, JSON.parse(init.body)]);
    return Response.json({ data: url.endsWith('/users') ? [user] : init.method === 'PATCH' ? user : {} });
  };
  view(() => false);
  effects.forEach(fn => fn());
  await setImmediate();
  const stop = view(button('停止其任务和实例（'));
  assert.ok(stop && !stop.disabled);
  stop.onClick();
  const refresh = async count => {
    user.stats.active_instances = count;
    view(p => p.aside?.props?.onClick).aside.props.onClick();
    await setImmediate();
  };
  await refresh(0);
  assert.equal(view(button('确认停止')), undefined);
  await refresh(1);
  assert.equal(view(button('确认停止')), undefined);
  view(button('停止其任务和实例（')).onClick();
  view(button('暂不')).onClick();
  assert.equal(view(button('确认停止')), undefined);
  view(button('停止其任务和实例（')).onClick();
  assert.deepEqual(writes, []);
  view(button('确认停止')).onClick();
  await setImmediate();
  assert.deepEqual(writes, [['POST', 'https://studio.test/api/admin/users/member/stop-jobs', {}]]);
  view((p, type) => type === 'button' && p.children?.props?.children?.includes('停用')).onClick();
  assert.equal(writes.length, 1);
  view(button('确认停用')).onClick();
  await setImmediate();
  assert.deepEqual(writes[1], ['PATCH', 'https://studio.test/api/admin/users/member', { enabled: false }]);
});

test('workflow group and version offer progress for a saved intermediate smoke', t => {
  const watch = { w: { workflowId: 'w', jobId: 'j', state: 'cleaning_up' } };
  t.mock.method(sessionStorage, 'getItem', () => JSON.stringify(watch));
  const view = render(WorkflowsPanel, { workflows: [
    { id: 'w', workflow_key: 'wf', workflow_version: '1', model_id: 'm', state: 'draft' },
  ] });
  assert.ok(view(button('查看启用进度')));
  view(p => p['aria-expanded'] === false).onClick();
  assert.equal(view(button('一键启用')), undefined);
});

test('draft preview uses the configured API base and bearer and unwraps the response', async () => {
  const view = render(WorkflowsPanel, { workflows: [
    { id: 'w', workflow_key: 'key/1', workflow_version: '1.3.0', model_id: 'm', state: 'draft' },
  ] });
  view(p => p['aria-expanded'] === false).onClick();
  view(button('离线预览')).onClick();
  globalThis.fetch = async (url, init) => {
    assert.equal(url, 'https://studio.test/api/gpu/workflows/key%2F1/preview?version=1.3.0&draft=true');
    assert.equal(init.headers.get('Authorization'), 'Bearer test-token');
    return Response.json({ data: { nodes: [] } });
  };
  assert.deepEqual(await view(p => p.loadPreview).loadPreview(), { nodes: [] });
});

for (const [status, reason] of [
  ['remote_unconfirmed', /远端 Google 授权未确认撤销/],
  ['local_only_shared_client', /共享 OAuth 客户端.*跳过远端撤销/],
  ['no_credential', /未找到本地凭据/],
]) {
  test(`account disconnect explains ${status} and manual revocation`, async () => {
    const view = render(AccountDirectory, {
      accounts: [{ account_id: 'account', alias: 'test' }],
      api: { async disconnectGpuAccount() { return { disconnected: true, remote_confirmed: false, status }; } },
    });
    view(button('解除连接')).onClick();
    view(button('确认解除连接')).onClick();
    await setImmediate();
    const message = view(p => p.role === 'status').children;
    assert.match(message, /本地已解绑.*Google 账号安全页手动撤销/);
    assert.match(message, reason);
  });
}

test('top bar and selection edit one controlled GPU and retry policy in both directions', () => {
  const common = { accounts: [], instances: [], specs: [] };
  const choice = { accountId: 'a', lifecycle: 'smart', retainIdleMinutes: 15 };
  function sync(next) { bar.runtimeChoice = form.value = next; }
  const bar = { ...common, runtime: 'colab', runtimeChoice: choice, onRuntimeChoiceChange: sync };
  const form = { ...common, provider: 'colab', value: choice, onChange: sync };
  const top = render(ColabRuntimeBar, bar);
  const full = render(RuntimeSelection, form);
  top(p => p['aria-haspopup'] === 'dialog').onClick();
  function fields(parent) {
    const props = {};
    const view = render(RuntimePolicyFields, props);
    return id => {
      Object.assign(props, parent((_, type) => type === RuntimePolicyFields));
      return view(p => p.id === props.idPrefix + '-' + id);
    };
  }
  const a = fields(top), b = fields(full);
  change(a('gpu'), 'specific');
  assert.equal(b('gpu-selection').value, 'specific');
  change(b('gpu-spec'), 'G4:SHAPE_STANDARD');
  assert.equal(a('gpu-spec').value, 'G4:SHAPE_STANDARD');
  change(a('gpu'), 'auto');
  assert.equal(form.value.requestedSpec, null);
  change(b('failure-retry-limit'), '-1');
  assert.equal(a('failure-retry-limit').value, '-1');
  change(a('failure-retry-limit'), 'custom');
  assert.equal(b('failure-retry-limit').value, '10');
  change(a('failure-retry-max'), '1024');
  assert.equal(b('failure-retry-max').value, 1000);
  change(b('failure-retry-max'), '13.7');
  assert.equal(a('failure-retry-max').value, 13);
  change(b('failure-retry-limit'), '20');
  assert.equal(a('failure-retry-limit').value, '20');
  change(a('failure-retry'), 'none');
  assert.equal(b('failure-retry-limit'), undefined);
  assert.equal(form.value.failureRetryMax, 0);
  change(b('failure-retry'), 'all');
  assert.equal(a('failure-retry-limit').value, '5');
  assert.equal(bar.runtimeChoice.accountId, 'a');
  sync({ ...form.value, instanceId: 'vm' });
  assert.equal(a('gpu'), undefined);
  assert.equal(b('gpu-selection'), undefined);
});

test('viewer steps through the filtered gallery with arrow buttons and keys, stopping at both ends', () => {
  const original = globalThis.window;
  const htmlElement = globalThis.HTMLElement;
  let keydown;
  globalThis.HTMLElement = class {};
  globalThis.window = {
    location: { search: '', pathname: '/', hash: '#gallery' },
    addEventListener(event, fn) { if (event === 'keydown') keydown = fn; },
    removeEventListener() {},
  };
  try {
    const view = render(Studio, { initialUser: { id: 'owner', username: 'owner', role: 'admin' } });
    const galleryProps = view((_, type) => type === GalleryPanel);
    const assets = ['a', 'hidden', 'b', 'c'].map(id => ({ id, mime: 'image/png', filename: id === 'hidden' ? 'hidden.jpg' : id + '.png' }));
    const gallery = render(GalleryPanel, { ...galleryProps, gallery: assets });
    change(gallery(p => p['aria-label'] === '搜索作品或素材'), '.png');
    gallery(p => p['aria-label'] === '查看 b.png').onClick();
    const current = () => view((_, type) => type === ViewerMedia).viewer.id;
    const arrow = label => view(p => p['aria-label'] === label);
    assert.equal(current(), 'b');
    arrow('上一件作品').onClick();
    assert.equal(current(), 'a');
    assert.equal(arrow('上一件作品').disabled, true);
    arrow('下一件作品').onClick();
    assert.equal(current(), 'b');
    const cleanup = effects.at(-1)();
    for (const tag of ['video', 'audio', 'input']) {
      const target = new HTMLElement();
      target.closest = selector => selector.split(/,\s*/).includes(tag) ? target : null;
      for (const key of ['ArrowLeft', 'ArrowRight']) {
        keydown({ key, target, preventDefault: () => assert.fail('native control must handle ' + key) });
        assert.equal(current(), 'b');
      }
    }
    const press = key => keydown({ key, preventDefault() {} });
    press('ArrowRight');
    press('ArrowRight');
    assert.equal(current(), 'c');
    assert.equal(arrow('下一件作品').disabled, true);
    press('ArrowLeft');
    assert.equal(current(), 'b');
    cleanup();
  } finally {
    globalThis.window = original;
    if (htmlElement) globalThis.HTMLElement = htmlElement;
    else delete globalThis.HTMLElement;
  }
});

test('missing references stay neutral until submit, clear can undo and keyboard submission uses the same guard', () => {
  const manifest = { modality: 'video', parameters: {
    prompt: { type: 'string' }, ref_1: { type: 'image', required: true }, ref_2: { type: 'image' },
  } };
  let submissions = 0;
  const props = {
    projectId: 'p', workflowId: 'w', workflows: [{ id: 'w', workflow_key: 'ref2v', state: 'published', manifest }],
    models: [], presets: [], manifest, runtime: 'mock', runtimeChoice: {}, accounts: [], instances: [], batchCount: 1,
    params: { prompt: '<Picture 1> 行走' }, setParams(next) { props.params = next(props.params); },
    onSubmit() { submissions++; },
  };
  const view = render(CreatePanel, props);
  const editor = () => view(p => p['aria-label'] === '提示词');
  const submit = key => editor().onKeyDown({ key: 'Enter', [key]: true, nativeEvent: {}, preventDefault() {} });
  const original = globalThis.requestAnimationFrame;
  globalThis.requestAnimationFrame = fn => fn();
  try {
    assert.ok(view(p => p['data-invalid'] === false));
    view(button('清空')).onClick();
    assert.equal(editor().value, '');
    view(button('撤回清空')).onClick();
    assert.equal(editor().value, '@图1 行走');
    submit('ctrlKey');
    assert.equal(submissions, 0);
    assert.ok(view(p => p['data-invalid'] === true));
    props.params.ref_1 = 'a';
    submit('metaKey');
    assert.equal(submissions, 1);
  } finally {
    if (original) globalThis.requestAnimationFrame = original;
    else delete globalThis.requestAnimationFrame;
  }
});

test('gallery deletion removes only the deleted shares without a second list request', async t => {
  const studio = studioView(t, '#gallery');
  const gallery = () => studio((_, type) => type === GalleryPanel);
  const assets = ['first', 'second', 'keep'].map(id => ({ id, mime: 'image/png' }));
  for (const asset of assets) {
    gallery().onShare(asset);
    const dialog = studio((_, type) => type === mod.exports.ShareAssetDialog);
    dialog.changed({ asset_id: asset.id, expires_at: '2031-01-01T00:00:00Z' });
    dialog.close();
  }
  assert.deepEqual([...gallery().sharedIds], ['first', 'second', 'keep']);
  t.mock.method(globalThis, 'fetch', async (_, init) => Response.json({
    data: init.method === 'DELETE' ? { deleted: true } : { deleted_ids: ['second'] },
  }));
  await gallery().onDelete(assets[0]);
  assert.deepEqual([...gallery().sharedIds], ['second', 'keep']);
  await gallery().onBatchDelete([assets[1]]);
  assert.deepEqual([...gallery().sharedIds], ['keep']);
});

test('gallery multi-select sends references in click order and keeps download available for a generated image', () => {
  let request;
  const gallery = ['a', 'b', 'c'].map(id => ({ id, filename: id, source_job_id: id, mime: 'image/png' }));
  const view = render(GalleryPanel, {
    gallery, onReuse() {}, onVideo: (assets, slot) => { request = [assets.map(a => a.id), slot]; },
  });
  view(button('批量管理')).onClick();
  view(p => p['aria-label'] === '勾选 c').onClick();
  assert.equal(view(p => p.download === 'c').href, '/api/assets/c/download');
  view(p => p['aria-label'] === '勾选 a').onClick();
  view(button('批量加入参考图生视频')).onClick();
  assert.deepEqual(request, [['c', 'a'], 'ref_1']);
});

test('frame slots accept drops and offer both aspect adaptation and swapping', async () => {
  let ratio, patch;
  const props = {
    entries: ['first_frame', 'last_frame'].map(key => ({ key, param: { type: 'image' } })),
    values: { first_frame: 'wide', last_frame: 'narrow', width: 480, height: 864 },
    assets: [{ id: 'wide', mime: 'image/png', metadata: { width: 1200, height: 600 } }], uploadProgress: {},
    onPatchParams: value => { patch = value; }, onFitFrame: value => { ratio = value; },
    onUpload: async file => ({ id: file.name }),
  };
  const view = render(VisualAssetSlots, props);
  view(button('按首帧比例适配画幅')).onClick();
  assert.equal(ratio, 2);
  view(button('⇄ 互换首尾帧')).onClick();
  assert.deepEqual(patch, { first_frame: 'narrow', last_frame: 'wide' });
  view(p => p.onDrop).onDrop({ preventDefault() {}, dataTransfer: { files: [{ name: 'fresh', type: 'image/png' }] } });
  await setImmediate();
  assert.deepEqual(patch, { first_frame: 'fresh' });
});

test('closed advanced scheduling keeps all top bar fields mounted', () => {
  const view = render(ColabRuntimeBar, {
    runtime: 'colab', accounts: [], instances: [], specs: [], maxRuntime: 45,
    runtimeChoice: { lifecycle: 'smart', retainIdleMinutes: 15, failureRetryMax: 17 },
  });
  view(p => p['aria-haspopup'] === 'dialog').onClick();
  const advanced = view((_, type) => type === 'details');
  assert.ok(advanced && !advanced.open);
  const { renderToStaticMarkup } = require('react-dom/server');
  const markup = renderToStaticMarkup(advanced.children);
  assert.match(markup, /高级调度设置（智能保留 · 限时 45m）/);
  for (const id of ['runtime-account', 'runtime-lifecycle', 'retain-minutes', 'runtime-queue-mode',
    'runtime-gpu', 'runtime-failure-retry', 'runtime-failure-retry-limit', 'runtime-failure-retry-max', 'max-runtime']) {
    assert.ok(markup.includes(`id="topbar-${id}"`), id);
  }
});

test('GPU shortcuts clear a pinned machine and submit the selected retry policy', () => {
  const decisions = [];
  const retry = render(mod.exports.RetryCloudDialog, {
    job: { id: 'j', state: 'failed', requested_instance_id: 'vm' },
    accounts: [], instances: [{ id: 'vm', state: 'ready' }], specs: [], runtimeCap: 60,
    fallbackChoice: { lifecycle: 'smart' }, onConfirm: value => decisions.push(value),
  });
  for (const label of ['L4', 'A100', '自动尝试']) {
    retry(button(label)).onClick();
    retry(button('确认重试')).onClick();
    const policy = decisions.at(-1);
    assert.equal(policy.instance_id, null);
    assert.equal(policy.gpu_selection, label === '自动尝试' ? 'auto' : 'specific');
    assert.equal(policy.requested_spec?.accelerator, label === '自动尝试' ? undefined : label);
  }
});

test('low disk warning opens the combined gallery sorted by size', () => {
  const previous = window.location;
  window.location = { search: '', pathname: '/', hash: '#settings/resources' };
  try {
    const studio = render(Studio, { initialUser: { id: 'owner', role: 'admin', username: 'admin' } });
    const settings = render(mod.exports.SettingsPanel, studio((_, type) => type === mod.exports.SettingsPanel));
    const resources = render(mod.exports.ComputeResourcesSection, {
      ...settings((_, type) => type === mod.exports.ComputeResourcesSection),
      settings: { storage_status: { disk_free_bytes: 1, disk_total_bytes: 100, disk_low_warning: true } },
    });
    resources(button('去作品库整理大文件 →')).onClick();
    const gallery = studio((_, type) => type === GalleryPanel);
    assert.equal(gallery.source, 'all');
    const sort = p => p['aria-label'] === '作品排序';
    const panel = render(GalleryPanel, gallery);
    assert.equal(panel(sort).value, 'largest');
    change(panel(sort), 'newest');
    assert.equal(studio((_, type) => type === GalleryPanel).sort, 'newest');
    switchTab(studio, '任务');
    studio(p => p.projects && p.onSelect).onSelect('another-project');
    switchTab(studio, '作品');
    assert.equal(render(GalleryPanel, studio((_, type) => type === GalleryPanel))(sort).value, 'newest');
    const standalone = render(GalleryPanel, { gallery: [], initialSort: 'largest' });
    assert.equal(standalone(sort).value, 'largest');
    change(standalone(sort), 'newest');
    assert.equal(standalone(sort).value, 'newest');
  } finally { window.location = previous; }
});

test('queue searches prompt, localized title and identifier and separates fresh seed from replay', () => {
  const item = { id: 'job-99', workflow_key: 'moss-image-sft-t2i', state: 'completed',
    resolved_params: { prompt: '月光下的山谷', seed: 123 }, output_asset_ids: ['image'] };
  const calls = [];
  const view = render(TasksPanel, {
    jobs: [item, { id: 'failed-job', state: 'failed' }],
    onOpen: asset => calls.push(asset.id), onRandom: job => calls.push(job), onRetry: id => calls.push(id),
  });
  for (const text of ['月光', '文生图', 'JOB-99', '无匹配']) {
    change(view(p => p['aria-label'] === '搜索任务'), text);
    assert.equal(!!view(button('查看作品')), text !== '无匹配');
  }
  change(view(p => p['aria-label'] === '搜索任务'), '');
  view(button('查看作品')).onClick();
  view(button('再来一次')).onClick();
  view(button('换随机种子再来一张')).onClick();
  view(button('再来一次')).onClick();
  view(button('复现同种子')).onClick();
  assert.deepEqual(calls, ['image', item, 'job-99']);
  view(button('失败 1')).onClick();
  assert.equal(view(button('查看作品')), undefined);
  assert.ok(view(button('重试')));
});

test('account pencil edits the title in place and authorization actions are visible next to disconnect', async () => {
  const account = { account_id: 'a1', alias: '主账号', colab_status: 'connected', drive_status: 'connected' };
  const pending = Promise.withResolvers();
  const calls = [];
  const view = render(AccountDirectory, {
    accounts: [account], api: { updateGpuAccount(id, patch) { calls.push([id, patch]); return pending.promise; } },
  });
  const pencil = p => p['aria-label'] === '改名';
  const input = p => p['aria-label'] === '账号别名';
  const key = key => ({ key, nativeEvent: {}, preventDefault() {}, stopPropagation() {} });
  assert.equal(view(button('改名')), undefined);
  assert.equal(view(pencil).title, '改名');
  assert.ok(view(p => p.children?.[0]?.type === 'h3' && pencil(p.children[1].props)));
  assert.equal(view(p => p.children === '授权维护'), undefined);
  const actions = view(p => p.children?.[1]?.props?.children === '解除连接');
  assert.deepEqual(actions.children.flat().map(node => node.props.children), ['重新授权 Colab', '重新授权 Drive', '解除连接']);
  view(pencil).onClick();
  assert.equal(view(input).autoFocus, true);
  let selected = false;
  view(input).onFocus({ currentTarget: { select() { selected = true; } } });
  assert.ok(selected);
  change(view(input), '不要保存');
  view(input).onKeyDown(key('Escape'));
  assert.equal(view(input), undefined);
  view(pencil).onClick();
  assert.equal(view(input).value, '主账号');
  change(view(input), '  新账号  ');
  const name = view(input);
  name.onKeyDown(key('Enter'));
  name.onKeyDown(key('Enter'));
  assert.deepEqual(calls, [['a1', { alias: '新账号' }]]);
  assert.equal(view(input).disabled, true);
  assert.equal(view(p => p['aria-label'] === '保存中…').disabled, true);
  pending.resolve({ ...account, alias: '新账号' });
  await setImmediate();
  assert.equal(view(input), undefined);
  assert.ok(view((p, type) => type === 'h3' && p.children === '新账号'));
  const fresh = render(AccountDirectory, { accounts: [{ account_id: 'new' }] });
  assert.ok(fresh(button('连接 Colab')));
  assert.ok(fresh(button('连接 Drive')));
});

test('unchanged aliases skip PATCH and same-frame cancel actions cannot dismiss a pending rename', async () => {
  const pending = Promise.withResolvers();
  let calls = 0;
  const view = render(AccountDirectory, {
    accounts: [{ account_id: 'a', alias: '主账号' }, { account_id: 'b', alias: '副账号' }],
    api: { updateGpuAccount() { calls++; return pending.promise; } },
  });
  const pencil = p => p['aria-label'] === '改名';
  const input = p => p['aria-label'] === '账号别名';
  const save = p => p['aria-label'] === '保存名称';
  view(pencil).onClick();
  change(view(input), ' 主账号 ');
  view(save).onClick();
  assert.equal(calls, 0);
  assert.equal(view(input), undefined);
  view(pencil).onClick();
  change(view(input), '已修改');
  const staleInput = view(input);
  const cancel = view(p => p['aria-label'] === '取消改名');
  const other = view(pencil);
  view(save).onClick();
  staleInput.onKeyDown({ key: 'Escape', nativeEvent: {}, stopPropagation() {} });
  cancel.onClick();
  other.onClick();
  assert.equal(view(input).value, '已修改');
  assert.equal(view(input).disabled, true);
  assert.equal(calls, 1);
  pending.reject(new Error('保存失败'));
  await setImmediate();
  assert.equal(view(input).value, '已修改');
  assert.equal(view(input).disabled, false);
});

for (const disconnect of [false, true]) {
  test((disconnect ? 'disconnect' : 'rename') + ' preserves other accounts refreshed by polling', async () => {
    const pending = Promise.withResolvers();
    const first = { account_id: 'a', alias: '原名' };
    const second = { account_id: 'b', alias: '已刷新', active_instance_count: 2 };
    const third = { account_id: 'c', alias: '新增' };
    let written;
    const props = {
      accounts: [first, { account_id: 'b', alias: '旧名' }],
      onAccountsChange: rows => { written = rows; },
      api: { disconnectGpuAccount: () => pending.promise, updateGpuAccount: () => pending.promise },
    };
    const view = render(AccountDirectory, props);
    if (disconnect) {
      view(button('解除连接')).onClick();
      view(button('确认解除连接')).onClick();
    } else {
      view(p => p['aria-label'] === '改名').onClick();
      change(view(p => p['aria-label'] === '账号别名'), '改名后');
      view(p => p['aria-label'] === '保存名称').onClick();
    }
    props.accounts = [first, second, third];
    view(() => false);
    effects[1](); // Apply the external directory received while the write was in flight.
    const updated = { ...first, alias: '改名后' };
    pending.resolve(disconnect ? { disconnected: true } : updated);
    await setImmediate();
    assert.deepEqual(written, disconnect ? [second, third] : [updated, second, third]);
  });
}

test('budget save is explicit, preserves other limits and confirms only after the response', async () => {
  const account = { account_id: 'one', budget: { daily: 10, monthly: 120 } };
  const requests = [], saved = [];
  const view = render(AccountDirectory, {
    accounts: [account], onSaved: text => saved.push(text),
    api: { async updateGpuAccount(id, patch, key) {
      requests.push({ id, patch, key });
      return { ...account, ...patch };
    } },
  });
  const editorProps = view((p, type) => type === mod.exports.BudgetEditor);
  const editor = render(mod.exports.BudgetEditor, editorProps);
  assert.equal(editor(button('保存')), undefined);
  change(editor(p => p.type === 'number'), '17.5');
  assert.equal(requests.length, 0);
  assert.equal(editor(button('保存')).type, 'submit');
  editor((_, type) => type === 'form').onSubmit({ preventDefault() {} });
  assert.equal(saved.length, 0);
  await setImmediate();
  assert.equal(requests.length, 1);
  assert.ok(requests[0].key);
  assert.deepEqual(requests[0].patch.budget, { daily: 17.5 }); // other periods stay untouched
  assert.equal(view((p, type) => type === mod.exports.BudgetEditor).saved.daily, 17.5);
  assert.deepEqual(saved, ['账号预算已更新。']);
});

test('H3 creation stacks three picks across tabs, keeps strengths and inserts each trigger once', async () => {
  const { LoraPicker, loraPayload, insertTrigger, restoreLoras, jobLoras, rememberLoras } = mod.exports;
  const key = 'minimax-h3-i2v';
  const manifest = { modality: 'video', parameters: { prompt: { type: 'string' } } };
  const props = {
    projectId: 'project', workflowId: 'w', workflows: [{ id: 'w', workflow_key: key, state: 'published', manifest }],
    models: [], presets: [], manifest, runtime: 'colab', runtimeChoice: {}, accounts: [], instances: [], batchCount: 1,
    params: { prompt: '走路' }, setParams(next) { props.params = next(props.params); },
    loras: [], setLoras(next) { props.loras = next; },
  };
  const create = render(CreatePanel, props);
  const getPicker = () => create((_, type) => type === LoraPicker);
  const controls = { ...getPicker() };
  assert.equal(controls.isAdmin, false);
  const view = render(LoraPicker, controls);
  const curated = ['camera-motion', 'motion', 'other'].map((id, index) => ({ id, label: id, strength: 0.8 + index }));
  globalThis.fetch = async url => {
    assert.equal(url, 'https://studio.test/api/gpu/loras?workflow_key=' + key);
    return Response.json({ data: { curated, files: [{ name: 'mine.safetensors', id: 'own', size: 60 }] } });
  };
  view(() => false);
  effects.forEach(fn => fn());
  await setImmediate();
  const sync = () => Object.assign(controls, getPicker());
  const check = name => view((p, type) => type === 'label' && p.children.includes(name)).children[0].props;
  const toggle = name => { check(name).onChange(); sync(); };
  toggle('camera-motion');
  assert.equal(props.loras[0].strength, 0.8);
  view(button('一键插入触发词')).onClick();
  sync();
  assert.equal(props.params.prompt, 'camera motion, 走路');
  assert.ok(view(button('一键插入触发词')).disabled);
  assert.equal(insertTrigger('ANIME-MOTION', 'anime-motion'), 'ANIME-MOTION');
  assert.equal(insertTrigger('街头', 'anime-motion'), '街头 Anime-Motion');
  const wallpaper = insertTrigger('风吹', 'live-wallpaper-r32');
  assert.equal(insertTrigger(wallpaper, 'live-wallpaper-r64'), wallpaper);
  toggle('motion');
  view(button('我的 Drive LoRA')).onClick();
  toggle('mine.safetensors');
  view(button('内置精选')).onClick();
  assert.equal(check('other').disabled, true);
  change(view(p => p['aria-label'] === 'camera-motion 强度'), '-1.5');
  sync();
  assert.deepEqual(loraPayload(key, props.loras).loras, [
    { id: 'camera-motion', strength: -1.5 }, { id: 'motion', strength: 1.8 }, { id: 'own', strength: 0.8 },
  ]);
  assert.deepEqual(restoreLoras(key, [null, { id: 'bad', strength: 5 }, ...props.loras, ...props.loras]), props.loras);
  assert.deepEqual(loraPayload('other-video', props.loras), {});
  const job = { id: 'j', project_id: 'project', workflow_key: key };
  rememberLoras('owner', 'project', ['j', 'j2'], props.loras);
  assert.deepEqual(jobLoras('owner', job), props.loras);
  assert.deepEqual(jobLoras('member', job), []);
  assert.deepEqual(jobLoras('owner', { ...job, project_id: 'elsewhere' }), []);
  toggle('motion');
  assert.equal(check('other').disabled, false);
  props.workflows = [{ ...props.workflows[0], workflow_key: 'other-video' }];
  assert.equal(getPicker(), undefined);
});

test('workflow shortcut opens the published version for administrators and members', () => {
  const previous = window.location;
  window.location = { search: '', pathname: '/', hash: '#settings/workflows' };
  try {
    for (const role of ['admin', 'user']) {
      const studio = render(Studio, { initialUser: { id: role === 'admin' ? 'owner' : 'member', role, username: role } });
      const published = { id: 'video', model_id: 'h3', workflow_key: 'minimax-h3-ref2v', state: 'published', workflow_version: 1 };
      const settings = render(mod.exports.SettingsPanel, {
        ...studio((_, type) => type === mod.exports.SettingsPanel),
        workflows: [published, { ...published, id: 'draft', state: 'draft', workflow_version: 2 }],
      });
      const manager = render(WorkflowsPanel, settings((_, type) => type === WorkflowsPanel));
      assert.ok(manager(button('模型工作流'))['aria-pressed']);
      manager(button('LoRA 资源')).onClick();
      assert.equal(manager((_, type) => type === mod.exports.LoraResources).isAdmin, role === 'admin');
      manager(button('模型工作流')).onClick();
      manager(button('去创作 →')).onClick();
      assert.equal(studio((_, type) => type === CreatePanel).workflowId, published.id);
    }
  } finally { window.location = previous; }
});

test('ComfyUI bulk resolving skips empty and locked links and continues sequentially after an error', async () => {
  const view = render(mod.exports.ComfyImportWizard, {});
  const calls = [];
  const weights = ['one', 'two', 'three', 'empty'].map(filename => ({
    filename, target: filename, source: 'huggingface', sha256: '', repo_id: '', revision: '',
  }));
  let inFlight = 0;
  globalThis.fetch = async (url, init) => {
    if (url.endsWith('analyze-comfy')) return Response.json({ data: {
      suggested_key: 'demo', node_types: [], parameters: [], weights,
    } });
    const { url: source } = JSON.parse(init.body);
    calls.push(source);
    assert.equal(++inFlight, 1);
    await setImmediate();
    inFlight--;
    if (source === 'two') return Response.json({ message: '无效链接' }, { status: 400 });
    return Response.json({ data: { filename: source, repo_id: 'demo/model', revision: 'c'.repeat(40), sha256: 'a'.repeat(64) } });
  };
  change(view((_, type) => type === 'textarea'), '{}');
  view(button('解析 ComfyUI 工作流')).onClick();
  await setImmediate();
  for (const name of ['one', 'two', 'three']) {
    change(view(p => p.placeholder === '粘贴 ' + name + ' 的 Hugging Face 链接'), name);
  }
  view(button('自动解析')).onClick();
  await setImmediate();
  await setImmediate();
  assert.deepEqual(calls, ['one']);
  view(button('一键解析全部链接')).onClick();
  assert.ok(view(button('解析中 0 / 2')));
  for (let i = 0; i < 4; i++) await setImmediate();
  assert.deepEqual(calls, ['one', 'two', 'three']);
  assert.ok(view(p => p.children === '无效链接'));
  assert.ok(view(button('一键解析全部链接')));
});

test('user issuance generates strong credentials, applies editable presets and maps GPU access on submit', async () => {
  const { PasswordField } = mod.exports;
  const sent = [];
  const copied = [];
  const original = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { async writeText(text) { copied.push(text); } } });
  globalThis.fetch = async (url, init) => {
    if (init.method === 'POST' || init.method === 'PATCH') {
      sent.push(JSON.parse(init.body));
      return Response.json({ data: { id: 'alice', username: 'alice', stats: {} } });
    }
    return Response.json({ data: {} });
  };
  try {
    const users = render(UserManagementPanel, {});
    users(p => p.title === '用户管理与算力资源分配').aside.props.onClick();
    change(users(p => p.id === 'new-user-username'), 'alice');
    const password = () => users((_, type) => type === PasswordField);
    const field = render(PasswordField, password());
    assert.equal(field(p => p.id === 'new-user-password').type, 'password');
    field(button('显示密码')).onClick();
    assert.equal(field(p => p.id === 'new-user-password').type, 'text');
    field(button('随机生成强密码')).onClick();
    const generated = password().value;
    assert.match(generated, /^(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])(?=.*[!@]).{20}$/);
    users(button('常规创作 50 CU/日')).onClick();
    assert.ok(users(p => p.value === '50'));
    users(button('沿用全局上限')).onClick();
    assert.equal(users(p => p.value === '50'), undefined);
    users(button('轻度体验 10 CU/日')).onClick();
    assert.ok(users(p => p.value === '10'));
    change(users(p => p.value === '10'), '12');
    assert.equal(users((p, type) => type === 'option' && p.value === 'none'), undefined);
    const toggle = () => users(p => p.type === 'checkbox');
    toggle().onChange({ target: { checked: false } });
    assert.equal(users((_, type) => type === 'select'), undefined);
    const submit = () => users((_, type) => type === 'form').onSubmit({ preventDefault() {} });
    await submit();
    assert.equal(sent[0].password, generated);
    assert.equal(sent[0].compute_policy.daily_units, 12);
    assert.equal(sent[0].compute_policy.allow_real_gpu, false);
    assert.equal(sent[0].compute_policy.account_access, 'none');
    await users(button('复制登录凭据')).onClick();
    assert.equal(users(button('复制登录凭据')), undefined);
    assert.deepEqual(copied, ['账号 alice\n密码 ' + generated]);
    users(button('重置密码')).onClick();
    password().onChange('AnotherSecret');
    submit();
    await setImmediate();
    assert.deepEqual(sent[1], { new_password: 'AnotherSecret' });
    await users(button('复制登录凭据')).onClick();
    assert.equal(copied[1], '账号 alice\n密码 AnotherSecret');
    users(button('配额与账号')).onClick();
    change(users((_, type) => type === 'select'), 'all');
    toggle().onChange({ target: { checked: false } });
    toggle().onChange({ target: { checked: true } });
    assert.equal(users((_, type) => type === 'select').value, 'all');
    submit();
    await setImmediate();
    assert.equal(sent[2].compute_policy.allow_real_gpu, true);
    assert.equal(sent[2].compute_policy.account_access, 'all');
  } finally {
    if (original) Object.defineProperty(navigator, 'clipboard', original);
    else delete navigator.clipboard;
  }
});

test('member search and running status narrow the list without bypassing deletion confirmation', async () => {
  const members = Array.from({ length: 6 }, (_, i) => ({
    id: String(i), username: 'user' + i, display_name: '成员' + i, enabled: i !== 1,
    stats: { active_instances: i === 3 ? 1 : 0, active_jobs: 0 },
  }));
  const writes = [];
  globalThis.fetch = async (url, init) => {
    if (init.method) writes.push(init.method);
    return Response.json({ data: url.endsWith('/users') ? members : {} });
  };
  const users = render(UserManagementPanel, {});
  users(() => false);
  effects.forEach(fn => fn());
  await setImmediate();
  change(users(p => p['aria-label'] === '用户状态'), '运行中');
  assert.ok(users(p => p.children === '成员3'));
  assert.equal(users(p => p.children === '成员1'), undefined);
  change(users(p => p['aria-label'] === '搜索用户'), 'USER1');
  assert.ok(users(p => p.children === '没有匹配的用户。'));
  change(users(p => p['aria-label'] === '用户状态'), '已停用');
  assert.ok(users(p => p.children === '成员1'));
  users(button('删除')).onClick();
  assert.ok(users(button('确认删除')));
  users(button('取消')).onClick();
  assert.deepEqual(writes, []);
});

test('LoRA settings merge both H3 catalogs even when Drive is unavailable', async () => {
  const keys = [];
  const view = render(mod.exports.LoraResources, {});
  globalThis.fetch = async url => {
    const key = new URL(url).searchParams.get('workflow_key');
    keys.push(key);
    const curated = ['camera-motion', key].map(id => ({ id, label: id, strength: .8, workflows: [key] }));
    return Response.json({ data: { curated, files: [], error: 'Drive 暂不可用' } });
  };
  view(() => false);
  effects.forEach(fn => fn());
  await setImmediate();
  assert.deepEqual(keys, ['minimax-h3-i2v', 'minimax-h3-ref2v']);
  assert.equal(view(p => p.type === 'file').disabled, true);
  let count = 0;
  view((_, type) => { if (type === 'article') count++; return false; });
  assert.equal(count, 3);
  assert.ok(view(button('一键复制触发词')));
});

const completedJob = {
  id: 'original', state: 'completed', project_id: 'p', model_id: 'm', workflow_key: 'image', workflow_version: 2,
  params: { prompt: 'moon' }, resolved_params: { seed: 456 }, account_id: 'scheduled', instance_id: 'allocated',
};
const connected = { account_id: 'available', status: 'connected', allow_allocation: true, colab_status: 'connected' };

for (const provider of ['mock', 'colab']) {
  test(provider + ' random repeat sends a single new job without pinning allocated or current resources', async t => {
    const studio = studioView(t, '#jobs');
    studio(p => p.projects && p.onSelect).onSelect('p');
    const bar = studio((_, type) => type === ColabRuntimeBar);
    bar.onRuntimeChoiceChange({ ...bar.runtimeChoice, accountId: 'other', instanceId: 'pinned' });
    const jobs = () => studio((_, type) => type === TasksPanel);
    const dialog = () => studio((_, type) => type === mod.exports.RetryCloudDialog);
    const pending = Promise.withResolvers();
    const sent = [];
    globalThis.fetch = async (url, init) => {
      if (init.method !== 'POST') return Response.json({ data: [] });
      sent.push({ url, body: JSON.parse(init.body) });
      return pending.promise;
    };
    const execution_policy = provider === 'mock' ? {
      account_id: 'wrong', instance_id: 'wrong', allocation: 'existing', gpu_selection: 'specific',
      requested_spec: { accelerator: 'L4' }, failure_retry: 'all', failure_retry_max: 9,
    } : { account_id: null, gpu_selection: 'auto', failure_retry: 'all', failure_retry_max: 9 };
    const job = { ...completedJob, provider, execution_policy };
    const repeat = () => jobs().onRandom(job);
    repeat();
    if (provider === 'colab') {
      assert.equal(sent.length, 0);
      const form = render(mod.exports.RetryCloudDialog, dialog());
      assert.ok(form(p => typeof p.children === 'string' && p.children.includes('真实 CU')));
      const submit = form(button('确认随机生成'));
      submit.onClick();
      submit.onClick();
      assert.equal(dialog().busy, true);
      dialog().onClose();
      assert.ok(dialog());
    } else {
      assert.equal(dialog(), undefined);
      repeat();
    }
    assert.equal(jobs().submitting, true);
    assert.equal(sent.length, 1);
    assert.equal(sent[0].url, 'https://studio.test/api/gpu/jobs');
    assert.deepEqual(sent[0].body.params, { prompt: 'moon', seed: -1 });
    const policy = sent[0].body.execution_policy;
    if (provider === 'mock') {
      assert.deepEqual(policy, { provider, account_id: null, instance_id: null, max_runtime_minutes: 30,
        allocation: 'auto', gpu_selection: 'workflow' });
    } else {
      assert.equal(policy.provider, provider);
      assert.equal(policy.account_id, null);
      assert.equal(policy.instance_id, null);
      assert.equal(policy.allocation, 'auto');
      assert.equal(policy.gpu_selection, 'auto');
      assert.equal(policy.failure_retry_max, 9);
    }
    pending.resolve(Response.json({ data: { id: 'new' } }));
    await setImmediate();
    assert.equal(jobs().submitting, false);
    assert.equal(dialog(), undefined);
    const toast = studio((_, type) => type === Toast).notice;
    assert.equal(toast.tone, 'success');
    assert.match(toast.message, provider === 'colab' ? /随机种子.*Colab/ : /随机种子.*模拟/);
  });
}

test('random Colab repeats reject stale explicit accounts and retain a random seed after reselection', async t => {
  const studio = studioView(t, '#jobs');
  studio(p => p.projects && p.onSelect).onSelect('p');
  const sends = [];
  globalThis.fetch = async (url, init) => {
    if (init.method === 'POST') sends.push(JSON.parse(init.body));
    return Response.json({ data: init.method === 'POST' ? { id: 'created' } : [] });
  };
  studio((_, type) => type === TasksPanel).onRandom({
    ...completedJob, provider: 'colab', requested_account_id: 'old', execution_policy: { account_id: null },
  });
  const dialog = () => studio((_, type) => type === mod.exports.RetryCloudDialog);
  for (const overrides of [
    null, { enabled: false }, { allow_allocation: false }, { status: 'needs_reauth' },
    { colab_status: 'disabled' }, { projects: ['other'] }, { canAssign: false },
  ]) {
    const accounts = overrides ? [{ ...connected, ...overrides, account_id: 'old' }, connected] : [connected];
    studio((_, type) => type === ColabRuntimeBar).onAccountsChange(accounts);
    const form = render(mod.exports.RetryCloudDialog, dialog());
    assert.match(form(p => p.role === 'alert').children, /账号已不可用/);
    const confirm = form(button('确认随机生成'));
    assert.equal(confirm.disabled, true);
    confirm.onClick();
    assert.equal(sends.length, 0);
  }
  const form = render(mod.exports.RetryCloudDialog, dialog());
  const controls = render(RuntimeSelection, form((_, type) => type === RuntimeSelection));
  change(controls(p => p.id === 'retry-runtime-account'), 'available');
  assert.equal(form(p => p.role === 'alert'), undefined);
  form(button('确认随机生成')).onClick();
  await setImmediate();
  assert.equal(sends.length, 1);
  assert.equal(sends[0].execution_policy.account_id, 'available');
  assert.equal(sends[0].params.seed, -1);
});

test('an explicit account wins over the historical request and is revalidated after a refresh', () => {
  const sent = [];
  const props = {
    randomSeed: true, accounts: [connected], instances: [], specs: [], runtimeCap: 30,
    fallbackChoice: { lifecycle: 'smart' }, onConfirm: policy => sent.push(policy),
    job: { ...completedJob, provider: 'colab', requested_account_id: 'older', execution_policy: { account_id: 'available' } },
  };
  const view = render(mod.exports.RetryCloudDialog, props);
  view(button('确认随机生成')).onClick();
  assert.equal(sent[0].account_id, 'available');
  props.accounts = [];
  view(button('确认随机生成')).onClick();
  assert.equal(sent.length, 1);
});

function escapeKey() {
  window.dispatchEvent(Object.assign(new Event('keydown'), { key: 'Escape' }));
}

for (const [confirm, busy] of [['确认停止', '停止中…'], ['确认释放', '释放中…']]) {
  test(confirm + ' locks both actions, backdrop and Escape until the request finishes', async t => {
    const studio = studioView(t);
    const bar = studio((_, type) => type === ColabRuntimeBar);
    const pending = Promise.withResolvers();
    let calls = 0;
    globalThis.fetch = () => { calls++; return pending.promise; };
    if (confirm === '确认停止') bar.onEmergencyStop();
    else {
      const popover = render(ColabRuntimeBar, { ...bar, runtime: 'colab', instances: [{ id: 'vm', state: 'ready' }] });
      popover(p => p['aria-haspopup'] === 'dialog').onClick();
      assert.ok(popover(button('算力用量')));
      popover(button('释放')).onClick();
      assert.equal(popover(p => p.role === 'dialog'), undefined);
    }
    const submit = studio(button(confirm));
    submit.onClick();
    submit.onClick();
    assert.equal(calls, 1);
    assert.equal(studio(button(busy)).disabled, true);
    assert.equal(studio(button('取消')).disabled, true);
    const backdrop = studio(p => p.role === 'presentation');
    const cleanup = effects.at(-1)();
    backdrop.onClick({ target: backdrop, currentTarget: backdrop });
    escapeKey();
    assert.ok(studio(button(busy)));
    cleanup();
    pending.reject(new Error('offline'));
    await setImmediate();
    assert.equal(studio(button(confirm)).disabled, false);
    const remove = effects.at(-1)();
    escapeKey();
    assert.equal(studio(button(confirm)), undefined);
    remove();
  });
}

test('project rename handles Escape before the sheet and locks the whole sheet during save', async t => {
  const studio = studioView(t);
  let Sheet;
  const props = studio((p, type) => {
    if (!p.projects || !p.onRename) return false;
    Sheet = type;
    return true;
  });
  let closed = 0;
  const view = render(Sheet, { ...props, open: true, projects: [{ id: 'p', title: 'old' }, { id: 'q', title: 'other' }],
    onClose() { closed++; } });
  view(button('重命名')).onClick();
  assert.ok(view(p => p['aria-label'] === '项目名称'));
  const remove = effects[0]();
  escapeKey();
  remove();
  assert.equal(view(p => p['aria-label'] === '项目名称'), undefined);
  assert.equal(closed, 0);
  view(button('重命名')).onClick();
  change(view(p => p['aria-label'] === '项目名称'), 'new');
  const pending = Promise.withResolvers();
  let calls = 0;
  globalThis.fetch = () => { calls++; return pending.promise; };
  const form = view(p => p.onSubmit);
  const saving = form.onSubmit({ preventDefault() {} });
  form.onSubmit({ preventDefault() {} });
  assert.equal(calls, 1);
  const backdrop = view(p => p.role === 'presentation');
  effects.forEach(effect => effect());
  escapeKey();
  backdrop.onClick({ target: backdrop, currentTarget: backdrop });
  assert.equal(closed, 0);
  for (const control of [button('保存中…'), button('取消'), button('＋ 新建项目'), p => p['aria-label'] === '关闭', p => p.className === 'projectRow']) {
    assert.equal(view(control).disabled, true);
  }
  pending.resolve(Response.json({ data: { id: 'p', title: 'new' } }));
  await saving;
  assert.equal(view(p => p['aria-label'] === '项目名称'), undefined);
  const cleanup = effects[0]();
  escapeKey();
  cleanup();
  assert.equal(closed, 1);
});

test('only terminal jobs offer deletion and archive clearing targets the whole archive, not the visible page', () => {
  for (const state of ['queued', 'loading', 'running', 'cleanup_pending', 'blocked', 'failed_final', 'succeeded']) {
    const view = render(TasksPanel, { jobs: [{ id: 'job', state }], onDelete() {} });
    assert.equal(view(button('删除')), undefined);
  }
  const deleted = [];
  const archived = Array.from({ length: 34 }, (_, i) => ({
    id: 'old' + i, project_id: 'p', state: 'cancelled', archived_at: 'yesterday',
  }));
  const view = render(TasksPanel, {
    jobs: [{ id: 'now', project_id: 'p', state: 'completed' }, ...archived], onDelete: value => deleted.push(value),
  });
  assert.equal(view(button('清空已归档（34）')), undefined);
  view(button('删除')).onClick();
  view(button('更多状态')).onClick();
  view((p, type) => type === 'button' && p.children?.[0]?.props?.children === '已归档 34').onClick();
  view(button('删除')).onClick();
  view(button('清空已归档（34）')).onClick();
  const base = { projectId: 'p', outputCount: 0 };
  assert.deepEqual(deleted, [
    { ...base, ids: ['now'] }, { ...base, ids: ['old0'] },
    { ...base, ids: archived.map(j => j.id), archivedCount: 34, protectedCount: 0 },
  ]);
});

test('archive clearing excludes protected jobs, explains skips and disables empty or submitting batches', () => {
  const archived = [
    { id: 'running', state: 'running' },
    { id: 'held', instance_state: 'retained_idle', instance_id: 'vm' },
    { id: 'busy', instance_state: 'busy', instance_id: 'vm2' },
    { id: 'smoke', workflow_smoke: true, smoke_accepted: true },
    { id: 'evidence' }, { id: 'orphan', deletion_blocked: true },
    { id: 'free', instance_id: 'vm3', instance_state: 'deleted', output_asset_ids: ['a'] },
  ].map(job => ({ state: 'completed', archived_at: 'today', project_id: 'p', ...job }));
  let target;
  const props = { jobs: archived, onDelete: next => { target = next; },
    workflows: [{ smoke_test_passed: true, smoke_test_kind: 'real', smoke_job_id: 'evidence' }] };
  const view = render(TasksPanel, props);
  view(button('更多状态')).onClick();
  view((p, type) => type === 'button' && p.children?.[0]?.props?.children === '已归档 7').onClick();
  const clear = button('清空已归档（7）');
  props.submitting = true;
  assert.equal(view(clear).disabled, true);
  props.submitting = false;
  view(clear).onClick();
  assert.deepEqual(target, { ids: ['free'], projectId: 'p', outputCount: 1, archivedCount: 7, protectedCount: 6 });
  const form = render(mod.exports.DeleteJobsDialog, { target, gallery: [] });
  assert.ok(form(p => typeof p.children === 'string' && /另有 6 条受保护.*仅删除 1 条/.test(p.children)));
  props.jobs = archived.slice(0, -1);
  assert.equal(view(button('清空已归档（6）')).disabled, true);
  assert.match(view(p => p.role === 'status').children, /6 条受保护/);
});

test('a new deletion target with the same fallback output count clears previous consent and errors', async t => {
  studioView(t);
  const jobs = ['one', 'two'].map(id => ({ id, state: 'completed', project_id: 'p', output_asset_ids: [id, id] }));
  const props = {
    gallery: [{ id: 'foreign', project_id: 'other', source_job_id: 'one', mime: 'image/png' }],
    onConfirm: async () => { throw new Error('旧错误'); },
  };
  const select = job => render(TasksPanel, {
    jobs: [job], gallery: props.gallery, onDelete: target => { props.target = target; },
  })(button('删除')).onClick();
  select(jobs[0]);
  assert.deepEqual(props.target, { ids: ['one'], projectId: 'p', outputCount: 1 });
  const view = render(mod.exports.DeleteJobsDialog, props);
  view(p => p.type === 'checkbox').onChange({ target: { checked: true } });
  view(button('删除任务和 1 件作品')).onClick();
  await setImmediate();
  assert.equal(view(p => p.role === 'alert').children, '旧错误');
  select(jobs[1]);
  view(() => false);
  const cleanups = effects.map(effect => effect());
  assert.equal(view(p => p.type === 'checkbox').checked, false);
  assert.equal(view(p => p.role === 'alert'), undefined);
  cleanups.forEach(cleanup => cleanup?.());
});

test('a loaded project gallery supersedes stale output IDs and invalidates prior output consent', () => {
  const job = { id: 'j', state: 'completed', project_id: 'p', output_asset_ids: ['keep', 'gone'] };
  const props = {
    gallery: [{ id: 'keep', source_job_id: 'j', project_id: 'p', mime: 'image/png' }],
    galleryProjectId: undefined,
  };
  const select = () => render(TasksPanel, {
    jobs: [job], ...props, onDelete: target => { props.target = target; },
  })(button('删除')).onClick();
  select();
  assert.equal(props.target.outputCount, 2);
  const view = render(mod.exports.DeleteJobsDialog, props);
  view(p => p.type === 'checkbox').onChange({ target: { checked: true } });
  assert.ok(view(button('删除任务和 2 件作品')));
  props.galleryProjectId = 'p';
  assert.equal(view(p => p.type === 'checkbox').checked, false);
  select();
  assert.equal(props.target.outputCount, 1);
  props.gallery = [];
  select();
  assert.equal(props.target.outputCount, 0);
  assert.equal(view(p => p.type === 'checkbox'), undefined);
});

test('job deletion protects uploads and disables repeat submissions and dismissal until failure', async t => {
  studioView(t);
  const pending = Promise.withResolvers();
  const calls = [];
  let closed = 0;
  const props = {
    target: { ids: ['j'], projectId: 'p', outputCount: 0 },
    gallery: [{ project_id: 'p', source_job_id: null, gpu_job_id: 'j' }, { project_id: 'p', source_job_id: 'other' }],
    onClose() { closed++; }, onConfirm(value) { calls.push(value); return pending.promise; },
  };
  const view = render(mod.exports.DeleteJobsDialog, props);
  assert.equal(view(p => p.type === 'checkbox'), undefined);
  props.gallery.push({ id: 'a', project_id: 'p', source_job_id: 'j' }, { id: 'b', project_id: 'p', gpu_job_id: 'j' });
  const checkbox = view(p => p.type === 'checkbox');
  assert.equal(checkbox.checked, false);
  checkbox.onChange({ target: { checked: true } });
  const submit = view(button('删除任务和 2 件作品'));
  const cleanup = effects[0]();
  submit.onClick();
  submit.onClick();
  assert.deepEqual(calls, [true]);
  assert.equal(view(button('删除中…')).disabled, true);
  assert.equal(view(button('取消')).disabled, true);
  assert.equal(view(p => p.type === 'checkbox').disabled, true);
  const backdrop = view(p => p.role === 'presentation');
  backdrop.onClick({ target: backdrop, currentTarget: backdrop });
  escapeKey();
  assert.equal(closed, 0);
  cleanup();
  pending.reject(new Error('租约尚未释放'));
  await setImmediate();
  assert.equal(view(p => p.role === 'alert').children, '租约尚未释放');
  assert.equal(view(p => p.type === 'checkbox').checked, true);
  const remove = effects[0]();
  escapeKey();
  remove();
  assert.equal(closed, 1);
});

test('a large archive confirms only the oldest 200 jobs and their own outputs', () => {
  const jobs = Array.from({ length: 201 }, (_, i) => ({ id: String(i), archived_at: 'today', state: 'completed' }));
  let target;
  const view = render(TasksPanel, { jobs, onDelete: value => { target = value; } });
  view(button('更多状态')).onClick();
  view((p, type) => type === 'button' && p.children?.[0]?.props?.children === '已归档 201').onClick();
  view(button('清空已归档（201）')).onClick();
  assert.deepEqual(target.ids, jobs.slice(1).map(job => job.id));
  const form = render(mod.exports.DeleteJobsDialog, {
    target, gallery: [{ source_job_id: '0' }, { source_job_id: '1' }],
  });
  assert.equal(form(p => p.role === 'dialog')['aria-label'], '永久删除 200 条已归档任务');
  form(p => p.type === 'checkbox').onChange({ target: { checked: true } });
  assert.ok(form(button('删除任务和 1 件作品')));
});

for (const batch of [false, true]) {
  test((batch ? 'archived batch' : 'detail') + ' deletion synchronizes history, outputs, drafts and LoRAs', async t => {
    const studio = studioView(t, '#jobs');
    const { DeleteJobsDialog, rememberLoras, writeWorkflowDraft, readWorkflowDraft } = mod.exports;
    const storage = new Map();
    testStorage(t, { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) });
    const jobs = ['a', 'b'].map(id => ({ id, state: 'failed', project_id: 'p', archived_at: batch ? 'yesterday' : null }));
    const output = { id: 'out', source_job_id: 'a', mime: 'image/png', project_id: 'p' };
    const data = { jobs, a: jobs[0], gallery: [output], me: { id: 'member' }, projects: [{ id: 'p' }],
      workflows: [{ id: 'clip', model_id: 'm' }], schema: {} };
    const calls = [];
    globalThis.fetch = async (url, init) => {
      if (init.method === 'DELETE' || init.method === 'POST') {
        calls.push({ url, body: init.body && JSON.parse(init.body) });
        return Response.json({ data: batch
          ? { deleted_ids: ['a', 'b'], deleted_count: 2, deleted_output_ids: ['out'], deleted_output_count: 1 }
          : { deleted: true, job_id: 'a', deleted_output_ids: [], deleted_output_count: 0 } });
      }
      return Response.json({ data: data[new URL(url).pathname.split('/').at(-1)] ?? [] });
    };
    for (let i = 0; i < 2; i++) {
      studio(() => false);
      const cleanups = effects.map(fn => fn());
      await setImmediate();
      cleanups.forEach(cleanup => cleanup?.());
    }
    rememberLoras('member', 'p', ['a', 'b', 'c'], [{ id: 'x', strength: 1 }]);
    writeWorkflowDraft('member', 'p', 'clip', { ref_1: 'out', ref_2: 'keep' });
    const queue = () => studio((_, type) => type === TasksPanel);
    const dialog = () => studio((_, type) => type === DeleteJobsDialog);
    const view = render(TasksPanel, queue());
    if (batch) {
      view(button('更多状态')).onClick();
      view((p, type) => type === 'button' && p.children?.[0]?.props?.children === '已归档 2').onClick();
      view(button('清空已归档（2）')).onClick();
    } else {
      view(button('详情')).onClick();
      await setImmediate();
      studio(button('删除任务')).onClick();
      dialog().onClose();
      assert.ok(studio(p => p['aria-label'] === '任务详情'));
      studio(button('删除任务')).onClick();
    }
    const form = render(DeleteJobsDialog, dialog());
    assert.equal(form(p => p.role === 'dialog')['aria-label'], batch ? '永久删除 2 条已归档任务' : '永久删除任务');
    const checkbox = form(p => p.type === 'checkbox');
    assert.equal(checkbox.checked, false);
    if (batch) checkbox.onChange({ target: { checked: true } });
    form(button(batch ? '删除任务和 1 件作品' : '删除任务')).onClick();
    await setImmediate();
    assert.deepEqual(calls, [batch
      ? { url: 'https://studio.test/api/gpu/jobs/batch-delete', body: { job_ids: ['a', 'b'], delete_outputs: true } }
      : { url: 'https://studio.test/api/gpu/jobs/a?delete_outputs=false', body: undefined }]);
    assert.equal(dialog(), undefined);
    assert.equal(studio(p => p['aria-label'] === '任务详情'), undefined);
    assert.deepEqual(queue().jobs.map(job => job.id), batch ? [] : ['b']);
    assert.deepEqual(queue().gallery, batch ? [] : [output]);
    assert.deepEqual(Object.keys(readWorkflowDraft('member', 'p', '$job-loras')), batch ? ['c'] : ['b', 'c']);
    assert.deepEqual(readWorkflowDraft('member', 'p', 'clip'), batch
      ? { ref_1: 'keep', ref_2: '' } : { ref_1: 'out', ref_2: 'keep' });
    assert.equal(studio((_, type) => type === Toast).notice.tone, 'success');
  });
}

test('cross-project history deletion counts outputs without a gallery and cleans only the source project', async t => {
  const studio = studioView(t, '#jobs');
  const { DeleteJobsDialog, rememberLoras, writeWorkflowDraft, readWorkflowDraft } = mod.exports;
  const storage = new Map();
  testStorage(t, { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) });
  const foreign = { id: 'previous', project_id: 'q', state: 'completed', output_asset_ids: ['out'] };
  const data = { previous: foreign, me: { id: 'member' }, projects: [{ id: 'p' }, { id: 'q' }],
    workflows: [{ id: 'clip', model_id: 'm' }], schema: {} };
  globalThis.fetch = async (url, init) => {
    if (init.method === 'DELETE') {
      assert.equal(url, 'https://studio.test/api/gpu/jobs/previous?delete_outputs=true');
      return Response.json({ data: { job_id: 'previous', deleted_output_ids: ['out'], deleted_output_count: 1 } });
    }
    return Response.json({ data: data[new URL(url).pathname.split('/').at(-1)] ?? [] });
  };
  for (let i = 0; i < 2; i++) {
    studio(() => false);
    const cleanups = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(cleanup => cleanup?.());
  }
  for (const project of ['p', 'q']) {
    rememberLoras('member', project, ['previous', 'keep'], [{ id: 'x', strength: 1 }]);
    writeWorkflowDraft('member', project, 'clip', { ref_1: 'out' });
  }
  const dialog = () => studio((_, type) => type === DeleteJobsDialog);
  const open = async () => {
    studio((_, type) => type === TasksPanel).onDetail(foreign);
    await setImmediate();
    studio(button('删除任务')).onClick();
  };
  await open();
  assert.deepEqual(dialog().target, { ids: ['previous'], projectId: 'q', outputCount: 1 });
  const form = render(DeleteJobsDialog, dialog());
  form(p => p.type === 'checkbox').onChange({ target: { checked: true } });
  form(button('删除任务和 1 件作品')).onClick();
  await setImmediate();
  assert.equal(dialog(), undefined);
  assert.deepEqual(Object.keys(readWorkflowDraft('member', 'q', '$job-loras')), ['keep']);
  assert.deepEqual(Object.keys(readWorkflowDraft('member', 'p', '$job-loras')), ['previous', 'keep']);
  assert.equal(readWorkflowDraft('member', 'q', 'clip').ref_1, '');
  assert.equal(readWorkflowDraft('member', 'p', 'clip').ref_1, 'out');

  await open();
  studio(p => p.projects && p.onSelect).onSelect('q');
  assert.equal(dialog(), undefined);
  assert.equal(studio(p => p['aria-label'] === '任务详情'), undefined);
  studio((_, type) => type === TasksPanel).onDetail(foreign);
  studio(p => p.projects && p.onSelect).onSelect('p');
  await setImmediate();
  assert.equal(studio(p => p['aria-label'] === '任务详情'), undefined);
});

test('cancelling a failed release removes the queue error too', async () => {
  const jobs = render(TasksPanel, { jobs: [completedJob], onRelease: async () => { throw new Error('offline'); } });
  jobs(button('释放关联实例')).onClick();
  jobs(button('确认释放')).onClick();
  await setImmediate();
  assert.equal(jobs(p => p.role === 'alert').children, 'offline');
  jobs(button('取消')).onClick();
  assert.equal(jobs(p => p.role === 'alert'), undefined);
});

for (const action of ['info', 'reuse']) {
  test('viewer ' + action + ' treats a missing source as deleted and disables repeat generation', async t => {
    const studio = studioView(t, '#gallery');
    const asset = { id: 'a', mime: 'image/png', filename: 'saved.png', source_job_id: 'gone' };
    studio((_, type) => type === GalleryPanel).onOpen(asset, [asset]);
    const message = '来源任务记录已删除，无法读取生成参数';
    const repeat = button('用同样参数再来一次');
    const info = () => {
      let Info;
      const props = studio((p, type) => {
        if (!p.onMissing) return false;
        Info = type;
        return true;
      });
      return render(Info, props);
    };
    let requests = 0;
    globalThis.fetch = async () => {
      requests++;
      return Response.json({ message: '资源不存在或不属于当前用户' }, { status: 404 });
    };
    assert.equal(studio(repeat).disabled, false);
    if (action === 'info') {
      info()(() => false);
      effects[0]();
    } else studio(repeat).onClick();
    await setImmediate();
    assert.equal(studio(repeat).disabled, true);
    assert.equal(studio(repeat).title, message);
    assert.ok(info()(p => p.children === message));
    effects[0]();
    assert.equal(requests, 1);
    if (action === 'reuse') assert.deepEqual(studio((_, type) => type === Toast).notice, { tone: 'info', message });
    assert.ok(studio((_, type) => type === ViewerMedia));
  });
}

test('viewer actions surface failures above the still open dialog', async t => {
  const studio = studioView(t, '#gallery');
  const asset = { id: 'a', mime: 'image/png', filename: 'test.png', source_job_id: 'j' };
  studio((_, type) => type === GalleryPanel).onOpen(asset, [asset]);
  for (const name of ['收藏', '用同样参数再来一次', '重命名', '删除']) {
    globalThis.fetch = async () => { throw new Error(name + '失败'); };
    studio(button(name)).onClick();
    if (name === '重命名') {
      change(studio(p => p.value === 'test.png'), 'new.png');
      await studio(p => p.onSubmit).onSubmit({ preventDefault() {} });
    }
    if (name === '删除') studio(button('再点确认删除')).onClick();
    await setImmediate();
    const toast = studio((_, type) => type === Toast).notice;
    assert.equal(toast.tone, 'error');
    assert.ok(toast.message.endsWith(name + '失败'));
    assert.ok(studio((_, type) => type === ViewerMedia));
    assert.ok(studio(p => p['aria-label'] === '查看作品').children.some(node => node?.type === Toast));
  }
});

function testStorage(t, storage) {
  const previous = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: storage });
  t.after(() => {
    if (previous) Object.defineProperty(globalThis, 'localStorage', previous);
    else delete globalThis.localStorage;
  });
}

test('sending a gallery image to another video workflow compacts saved references before checking capacity', async t => {
  const studio = studioView(t, '#gallery');
  const { draftStorageKey, writeWorkflowDraft } = mod.exports;
  const storage = new Map();
  testStorage(t, { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) });
  const refs = Array.from({ length: 6 }, (_, i) => ({ key: 'ref_' + (i + 1), type: 'image' }));
  const workflows = [
    { id: 'photo', workflow_key: 'image', model_id: 'm', state: 'published' },
    { id: 'clip', workflow_key: 'ref2v', model_id: 'h3', state: 'published', manifest: { modality: 'video', parameters: refs } },
  ];
  const images = ['a', 'b', 'c', 'd', 'e', 'new'].map(id => ({ id, project_id: 'p', mime: 'image/png' }));
  const data = { projects: [{ id: 'p' }], workflows, gallery: images, me: { id: 'member' }, schema: {} };
  globalThis.fetch = async url => Response.json({ data: data[new URL(url).pathname.split('/').at(-1)] ?? [] });
  const draft = { prompt: 'scene', first_frame: 'deleted', last_frame: 'c',
    ref_1: 'a', ref_2: 'deleted', ref_3: 'b', ref_4: 'c', ref_5: 'd', ref_6: 'e' };
  assert.equal(writeWorkflowDraft('member', 'p', 'clip', draft), true);
  for (let i = 0; i < 2; i++) {
    studio(() => false);
    const cleanups = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(cleanup => cleanup?.());
  }
  const gallery = studio((_, type) => type === GalleryPanel);
  gallery.onVideo([images.at(-1)], 'ref_1');
  assert.equal(studio((_, type) => type === CreatePanel).workflowId, 'clip');
  assert.deepEqual(JSON.parse(storage.get(draftStorageKey('member', 'p', 'clip'))), {
    prompt: 'scene', first_frame: '', last_frame: 'c',
    ref_1: 'a', ref_2: 'b', ref_3: 'c', ref_4: 'd', ref_5: 'e', ref_6: 'new',
  });
});

test('auth expiry and explicit logout clear fallback drafts even with storage disabled', async t => {
  const studio = studioView(t, '#settings/resources');
  const { App, readWorkflowDraft, writeWorkflowDraft } = mod.exports;
  testStorage(t, { setItem() { throw new Error('quota'); } });
  const read = user => readWorkflowDraft(user, 'project', 'wf');
  const save = () => writeWorkflowDraft('member', 'project', 'wf', { prompt: 'abc' });
  const app = render(App, {});
  app(() => false);
  const cleanup = effects[0]();
  assert.equal(save(), false);
  assert.deepEqual(read('member'), { prompt: 'abc' });
  assert.equal(read('owner'), null);
  window.dispatchEvent(new Event('gpu-auth-expired'));
  assert.equal(read('member'), null);
  cleanup();
  save();
  globalThis.fetch = async () => Response.json({ data: {} });
  studio((_, type) => type === mod.exports.SettingsPanel).onLogout();
  await setImmediate();
  assert.equal(read('member'), null);
});

test('LoRA selections are only reported missing after a complete catalog and Drive hints respect permissions', async () => {
  const { renderToStaticMarkup } = require('react-dom/server');
  for (const isAdmin of [false, true]) {
    const view = render(mod.exports.LoraPicker, {
      workflowKey: 'minimax-h3-ref2v', picks: [{ id: 'saved', strength: .5 }], isAdmin,
    });
    const missing = button('移除未找到的 LoRA · ');
    globalThis.fetch = async () => Response.json({ error: { message: 'offline' } }, { status: 503 });
    assert.equal(view(missing), undefined);
    effects[0]();
    await setImmediate();
    assert.ok(view(p => p.role === 'alert'));
    assert.equal(view(missing), undefined);
    view(button('重试')).onClick();
    view(button('我的 Drive LoRA')).onClick();
    const catalog = { files: [], curated: [], error: 'Drive 未连接' };
    globalThis.fetch = async () => Response.json({ data: catalog });
    effects[0]();
    await setImmediate();
    assert.equal(view(missing), undefined);
    const markup = renderToStaticMarkup(view((_, type) => type === 'details').children);
    assert.match(markup, isAdmin ? /请在 Google 账号设置中连接 Drive/ : /请联系管理员在 Google 账号设置中连接 Drive/);
    catalog.error = null;
    view(button('重新读取 Drive')).onClick();
    effects[0]();
    await setImmediate();
    assert.ok(view(missing));
  }
});

test('LoRA upload failure is an error alert', async () => {
  const view = render(mod.exports.LoraResources, {});
  globalThis.fetch = async url => url.endsWith('/upload')
    ? Response.json({ error: { message: 'permission denied' } }, { status: 403 })
    : Response.json({ data: { files: [], curated: [], error: null } });
  view(() => false);
  effects[0]();
  await setImmediate();
  view(p => p.type === 'file').onChange({ currentTarget: { files: [{ name: 'model.safetensors', size: 10 }] } });
  await setImmediate();
  const alert = view(p => p.role === 'alert');
  assert.match(alert.className, /error/);
  assert.match(alert.children, /上传权限/);
});

test('recent videos without a local copy stay clickable without a media request', t => {
  const studio = studioView(t);
  const props = studio((_, type) => type === CreatePanel);
  const outputs = [
    { id: 'legacy', mime: 'video/mp4', local_cached: false },
    { id: 'archive', mime: 'video/mp4', storage_location: 'drive_only' },
    { id: 'cached', mime: 'video/mp4', local_cached: true },
  ];
  const view = render(CreatePanel, { ...props, projectId: 'p', outputs });
  for (const asset of outputs) assert.ok(view(p => p['aria-label'] === '查看 ' + asset.id));
  const sources = [];
  view((p, type) => { if (type === 'video') sources.push(p.src); return false; });
  assert.deepEqual(sources, ['/api/assets/cached/download']);
});

test('grouped desktop sidebar jumps from gallery/jobs/settings straight to each creation modality and preserves unpublished audio empty state', async t => {
  const studio = studioView(t, '#gallery');
  const storage = new Map();
  testStorage(t, { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) });
  const workflows = [
    { id: 'wf-img', workflow_key: 'krea2-moss-dual-t2i', model_id: 'img', state: 'published', active: true, manifest: { modality: 'image', parameters: [{ key: 'prompt', type: 'string' }] } },
    { id: 'wf-vid', workflow_key: 'minimax-h3-ref2v', model_id: 'h3', state: 'published', active: true, manifest: { modality: 'video', parameters: [{ key: 'prompt', type: 'string' }] } },
    { id: 'wf-aud', workflow_key: 'ace-music-v1-flash', model_id: 'ace', state: 'draft', active: false, manifest: { modality: 'audio', parameters: { caption: { type: 'string' }, lyrics: { type: 'string' } } } },
  ];
  const data = { projects: [{ id: 'p', title: 'P' }], workflows, me: { id: 'member' }, schema: { parameters: [] } };
  globalThis.fetch = async url => Response.json({ data: data[new URL(url).pathname.split('/').at(-1)] ?? [] });
  for (let i = 0; i < 2; i++) {
    studio(() => false);
    const cleanups = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(cleanup => cleanup?.());
  }
  const modButton = key => studio((p, type) => type === 'button' && p['data-modality'] === key);
  const manageButton = label => studio((p, type) => type === 'button' && !p['data-modality'] && p.className !== 'navMobileCreate'
    && p.children?.some?.(child => child?.props?.children === label));
  assert.ok(studio(p => p.className === 'navGroupLabel' && p.children === '创作'));
  assert.ok(studio(p => p.className === 'navGroupLabel' && p.children === '管理'));
  assert.equal(manageButton('作品')['aria-current'], 'page');
  assert.equal(modButton('image')['aria-current'], undefined);
  assert.equal(modButton('video')['aria-current'], undefined);
  assert.equal(modButton('audio').disabled, false);

  // Gallery -> 视频生成
  modButton('video').onClick();
  assert.equal(modButton('video')['aria-current'], 'page');
  assert.equal(manageButton('作品')['aria-current'], undefined);
  assert.equal(studio((_, type) => type === CreatePanel).category, 'video');
  assert.equal(studio((_, type) => type === CreatePanel).workflowId, 'wf-vid');

  // 任务 -> 音乐生成 (unpublished draft still enters audio empty state without dropping wf-vid)
  switchTab(studio, '任务');
  assert.equal(manageButton('任务')['aria-current'], 'page');
  assert.equal(modButton('video')['aria-current'], undefined);
  modButton('audio').onClick();
  assert.equal(modButton('audio')['aria-current'], 'page');
  assert.equal(studio((_, type) => type === CreatePanel).category, 'audio');
  assert.equal(studio((_, type) => type === CreatePanel).workflowId, 'wf-vid');

  // 设置 -> 图片生成
  switchTab(studio, '设置');
  assert.equal(manageButton('设置')['aria-current'], 'page');
  modButton('image').onClick();
  assert.equal(modButton('image')['aria-current'], 'page');
  assert.equal(studio((_, type) => type === CreatePanel).category, 'image');
  assert.equal(studio((_, type) => type === CreatePanel).workflowId, 'wf-img');
});

test('sendToVideo, reuseAsset (同风格再创作 / 再来一次) and onCreateWorkflow synchronize sidebar modality highlight', async t => {
  const studio = studioView(t, '#gallery');
  const storage = new Map();
  testStorage(t, { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) });
  const workflows = [
    { id: 'wf-img', workflow_key: 'krea2-moss-dual-t2i', workflow_version: '1.3.0', model_id: 'img', state: 'published', active: true, manifest: { modality: 'image', parameters: [{ key: 'prompt', type: 'string' }] } },
    { id: 'wf-vid', workflow_key: 'minimax-h3-i2v', workflow_version: '1.4.0', model_id: 'h3', state: 'published', active: true, manifest: { modality: 'video', parameters: [{ key: 'first_frame', type: 'image' }, { key: 'prompt', type: 'string' }] } },
    { id: 'wf-aud', workflow_key: 'ace-music-v1-flash', workflow_version: '1.0.0', model_id: 'ace', state: 'published', active: true, manifest: { modality: 'audio', parameters: { caption: { type: 'string' }, lyrics: { type: 'string' } } } },
  ];
  const imgAsset = { id: 'img-1', project_id: 'p', mime: 'image/png', source_job_id: 'job-img' };
  const audAsset = { id: 'aud-1', project_id: 'p', mime: 'audio/mpeg', source_job_id: 'job-aud' };
  const jobMap = {
    'job-img': { id: 'job-img', project_id: 'p', model_id: 'img', workflow_key: 'krea2-moss-dual-t2i', workflow_version: '1.3.0', params: { prompt: 'hello' } },
    'job-aud': { id: 'job-aud', project_id: 'p', model_id: 'ace', workflow_key: 'ace-music-v1-flash', workflow_version: '1.0.0', params: { caption: 'City pop', lyrics: '[Verse]\nHi', seed: 42 } },
  };
  const data = { projects: [{ id: 'p', title: 'P' }], workflows, gallery: [imgAsset, audAsset], me: { id: 'member' }, schema: { parameters: [] } };
  globalThis.fetch = async url => {
    const tail = new URL(url).pathname.split('/').at(-1);
    return Response.json({ data: jobMap[tail] ?? data[tail] ?? [] });
  };
  for (let i = 0; i < 2; i++) {
    studio(() => false);
    const cleanups = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(cleanup => cleanup?.());
  }
  const modButton = key => studio((p, type) => type === 'button' && p['data-modality'] === key);

  // 1. 图转视频 -> highlights 视频生成
  studio((_, type) => type === GalleryPanel).onVideo([imgAsset], 'first_frame');
  assert.equal(studio((_, type) => type === CreatePanel).category, 'video');
  assert.equal(modButton('video')['aria-current'], 'page');
  assert.equal(modButton('image')['aria-current'], undefined);

  // 2. 同风格再创作 (audio) -> highlights 音乐生成
  switchTab(studio, '作品');
  studio((_, type) => type === GalleryPanel).onReuse(audAsset);
  await setImmediate();
  studio(() => false);
  effects.forEach(fn => fn());
  assert.equal(studio((_, type) => type === CreatePanel).category, 'audio');
  assert.equal(modButton('audio')['aria-current'], 'page');
  assert.equal(modButton('video')['aria-current'], undefined);

  // 3. 用同样参数再来一次 (image) -> highlights 图片生成
  switchTab(studio, '作品');
  studio((_, type) => type === GalleryPanel).onReuse(imgAsset);
  await setImmediate();
  studio(() => false);
  effects.forEach(fn => fn());
  assert.equal(studio((_, type) => type === CreatePanel).category, 'image');
  assert.equal(modButton('image')['aria-current'], 'page');

  // 4. Settings -> Workflows 去创作 -> highlights target modality
  switchTab(studio, '设置');
  studio((_, type) => type === mod.exports.SettingsPanel).onCreateWorkflow(workflows[2]);
  assert.equal(studio((_, type) => type === CreatePanel).category, 'audio');
  assert.equal(modButton('audio')['aria-current'], 'page');
});

test('clicking a non-audio modality while workflows are still loading aligns workflowId or falls back when unavailable', async t => {
  for (const hasVideo of [true, false]) {
    const studio = studioView(t, '#gallery');
    window.history = { state: null, replaceState(_, __, url) { window.location.hash = url; } };
    const pendingWorkflows = Promise.withResolvers();
    const imgWf = { id: 'wf-img', workflow_key: 'krea2-moss-dual-t2i', model_id: 'img', state: 'published', active: true, manifest: { modality: 'image', parameters: [] } };
    const vidWf = { id: 'wf-vid', workflow_key: 'minimax-h3-ref2v', model_id: 'h3', state: 'published', active: true, manifest: { modality: 'video', parameters: [] } };
    const data = { projects: [{ id: 'p', title: 'P' }], me: { id: 'member' }, schema: { parameters: [] } };
    globalThis.fetch = async url => {
      const tail = new URL(url).pathname.split('/').at(-1);
      if (tail === 'workflows') return pendingWorkflows.promise;
      return Response.json({ data: data[tail] ?? [] });
    };

    // Initial render kicks off getGpuWorkflows() while workflows === []
    studio(() => false);
    const cleanups = effects.map(fn => fn());

    const modButton = key => studio((p, type) => type === 'button' && p['data-modality'] === key);
    // User clicks 视频生成 BEFORE getGpuWorkflows() resolves
    assert.equal(modButton('video').disabled, false);
    modButton('video').onClick();
    assert.equal(studio((_, type) => type === CreatePanel).category, 'video');
    assert.equal(studio((_, type) => type === CreatePanel).workflowId, '');

    // Now getGpuWorkflows() resolves
    pendingWorkflows.resolve(Response.json({ data: hasVideo ? [imgWf, vidWf] : [imgWf] }));
    await setImmediate();
    // Run reconciliation effects on updated state
    studio(() => false);
    const cleanups2 = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(c => c?.());
    cleanups2.forEach(c => c?.());

    const createProps = studio((_, type) => type === CreatePanel);
    if (hasVideo) {
      assert.equal(createProps.category, 'video');
      assert.equal(createProps.workflowId, 'wf-vid');
      assert.equal(modButton('video')['aria-current'], 'page');
      assert.equal(modButton('image')['aria-current'], undefined);
    } else {
      assert.equal(createProps.category, 'image');
      assert.equal(createProps.workflowId, 'wf-img');
      assert.equal(modButton('video').disabled, true);
      assert.equal(modButton('video')['aria-current'], undefined);
      assert.equal(modButton('image')['aria-current'], 'page');
    }
  }
});

test('first switch into a multi-family modality prefers the family containing an active workflow', async t => {
  const studio = studioView(t, '#create');
  const workflows = [
    { id: 'wf-vid-active', workflow_key: 'minimax-h3-ref2v', workflow_version: '1.4.0', model_id: 'h3', state: 'published', active: true, manifest: { modality: 'video', parameters: [] } },
    { id: 'wf-img-demo', workflow_key: 'demo-mock', workflow_version: '1.0.0', model_id: 'demo', state: 'published', active: false, manifest: { modality: 'image', parameters: [] } },
    { id: 'wf-img-active', workflow_key: 'krea2-moss-dual-t2i', workflow_version: '1.3.0', model_id: 'krea', state: 'published', active: true, manifest: { modality: 'image', parameters: [] } },
  ];
  const data = { projects: [{ id: 'p', title: 'P' }], workflows, me: { id: 'member' }, schema: { parameters: [] } };
  globalThis.fetch = async url => Response.json({ data: data[new URL(url).pathname.split('/').at(-1)] ?? [] });
  for (let i = 0; i < 2; i++) {
    studio(() => false);
    const cleanups = effects.map(fn => fn());
    await setImmediate();
    cleanups.forEach(cleanup => cleanup?.());
  }
  const modButton = key => studio((p, type) => type === 'button' && p['data-modality'] === key);
  // Starts on video because wf-vid-active is the first active published workflow
  assert.equal(studio((_, type) => type === CreatePanel).category, 'video');
  assert.equal(studio((_, type) => type === CreatePanel).workflowId, 'wf-vid-active');

  // First click into 图片生成 must pick wf-img-active (active: true), not wf-img-demo (listed first)
  modButton('image').onClick();
  assert.equal(studio((_, type) => type === CreatePanel).category, 'image');
  assert.equal(studio((_, type) => type === CreatePanel).workflowId, 'wf-img-active');
  assert.equal(modButton('image')['aria-current'], 'page');
});

test('global CU editor distinguishes zero, unlimited and environment defaults', () => {
  const changes = [];
  const view = render(mod.exports.BudgetEditor, { global: true, saved: {}, onSave: value => changes.push(value) });
  const select = label => view((p, type) => type === 'select' && p['aria-label'].startsWith(label));
  const submit = () => view((_, type) => type === 'form').onSubmit({ preventDefault() {} });
  change(select('日预算'), 'custom');
  submit();
  assert.equal(changes.length, 0);
  change(view(p => p.type === 'number'), '0');
  submit();
  change(select('月预算'), 'unlimited');
  submit();
  assert.deepEqual(changes, [{ daily: 0, monthly: null }, { daily: 0, monthly: 'unlimited' }]);
});
