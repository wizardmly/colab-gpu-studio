import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';
import { build } from 'esbuild';
import { JSDOM } from 'jsdom';
import { act, createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';

const dom = new JSDOM('<main></main>');
const { window } = dom;
const { document } = window;
Object.assign(globalThis, { window, document, IS_REACT_ACT_ENVIRONMENT: true });
const { createRoot } = await import('react-dom/client');
const { outputFiles } = await build({
  stdin: { contents: `
    export * from './src/lib/instance-submission';
    export { describeColabRuntime } from './src/lib/colab-studio';
    export * from './src/lib/shared-instance';
    export { InstanceCenter } from './src/components/InstanceCenter';
    export { ColabRuntimeBar } from './src/components/ColabRuntimeBar';
    export { RuntimeSelection } from './src/components/RuntimeSelection';
    export { buildInitialRetryDraft, buildRetryExecutionPolicy } from './src/components/RetryCloudDialog';
    export { CreatePanel } from './src/pages/CreatePage';
    export { TasksPanel } from './src/pages/JobsPage';
  `, resolveDir: process.cwd() },
  bundle: true, platform: 'node', format: 'cjs', jsx: 'automatic', write: false,
  external: ['react', 'react-dom', 'lucide-react'], loader: { '.module.css': 'empty' },
  define: { 'import.meta.env.VITE_API_BASE_URL': '""' },
});
const mod = { exports: {} };
new Function('require', 'module', 'exports', outputFiles[0].text)(createRequire(import.meta.url), mod, mod.exports);
const {
  instancePollInterval, canManageInstance, resolveInstanceSubmission, sharedIncompatibility,
  sharedCandidate, sharedWorkflow, buildRetryExecutionPolicy, buildInitialRetryDraft, RuntimeSelection,
  InstanceCenter, ColabRuntimeBar, CreatePanel, TasksPanel,
} = mod.exports;

const spec = (accelerator, shape = 'SHAPE_STANDARD') => ({ variant: 'VARIANT_GPU', accelerator, shape });
const manifest = {
  title: '绘图', compute_spec: { key: spec('L4') }, resource_profile: { min_vram_gb: 24 },
  parameters: [{ key: 'prompt', type: 'text' }],
};
const workflow = { id: 'wf', workflow_key: 'draw', workflow_version: '1', model_id: 'model', manifest, state: 'published', active: true };
const shared = {
  id: 'hot', state: 'ready', provider: 'colab', account_id: null, is_shared: true, can_manage: false,
  runtime_spec_reported: spec('L4'), hardware_profile: { vram_total_mb: 23034 },
  keepalive_policy: { mode: 'timed', remaining_seconds: 13200 }, warmup: { warmed_workflows: ['draw'] },
};
const managed = {
  ...shared, version: 3, can_manage: true, account_id: 'pool', sharing_scope: 'all_enabled',
  keepalive_policy: { ...shared.keepalive_policy, max_minutes: 240 },
};
const low = { ...shared, id: 'low', runtime_spec_reported: spec('T4') };
const choice = { instanceId: null, accountId: null, lifecycle: 'smart', retainIdleMinutes: 15, queueMode: 'queue' };
const noop = () => {};
const base = {
  runtime: 'colab', settings: { real_enabled: true }, runtimeChoice: choice, accounts: [], instances: [shared], specs: [],
  workflows: [workflow], onContinue: noop, onOpenWorkbench: noop, onStopInstance: noop, onRetainInstance: noop,
};
const query = (css, parent = document) => parent.querySelector(css);
const buttons = parent => [...parent.querySelectorAll('button')];
const button = text => {
  const el = buttons(document).find(node => node.textContent.trim() === text);
  assert.ok(el, text);
  return el;
};
const click = async el => act(async () => (typeof el === 'string' ? button(el) : el).click());
const change = async (el, value) => act(async () => {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set.call(el, value);
  el.dispatchEvent(new window.Event(el.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }));
});
const markup = (Component, props) => JSDOM.fragment(renderToStaticMarkup(createElement(Component, props)));
function readOnly(parent) {
  for (const el of buttons(parent)) {
    assert.doesNotMatch([el.textContent, el.title, el.getAttribute('aria-label')].join(' '),
      /申请共享|停止|急停|保留|释放|调整保活|共享范围|增量预热|调试|延长/);
  }
}
async function mount(t, Component, props) {
  const root = createRoot(query('main'));
  t.after(async () => act(async () => root.unmount()));
  await act(async () => root.render(createElement(Component, props)));
  return root;
}
async function admin(t, instance = managed) {
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    writes.push({ path, method: init.method, body: JSON.parse(init.body), key: init.headers.get('Idempotency-Key') });
    return Response.json({ data: instance }, { status: path.endsWith('/sharing') ? 200 : 202 });
  });
  await mount(t, InstanceCenter, {
    ...base, isAdmin: true, instances: [instance],
    users: [{ id: 'member', username: 'member', display_name: '成员', compute_policy: { allow_real_gpu: true } }],
  });
  return writes;
}

test('shared admission, compatibility floors, overrides, queue eligibility and adaptive polling', () => {
  assert.equal(canManageInstance(shared, false), false);
  assert.equal(canManageInstance(managed, false), false);
  assert.equal(canManageInstance(managed, true), true);
  assert.equal(canManageInstance({ is_shared: false, can_manage: true }, false), true);
  assert.equal(canManageInstance({ can_manage: false }, false), false);
  assert.equal(sharedIncompatibility(shared, workflow), '');
  assert.match(sharedIncompatibility(low, workflow), /不足/);
  assert.match(sharedIncompatibility(shared, workflow, spec('A100')), /指定/);
  const demanding = sharedWorkflow(workflow, [{ model_id: 'model', resource_profile: { min_vram_gb: 40 } }]);
  assert.match(sharedIncompatibility(shared, demanding), /显存/);
  const hardware = { ...shared, hardware_profile: { ram_total_mb: 12000, disk_free_gb: 1 } };
  const profile = resource_profile => ({ ...workflow, manifest: { resource_profile } });
  assert.match(sharedIncompatibility(hardware, profile({ min_ram_gb: 13 })), /内存/);
  assert.match(sharedIncompatibility(hardware, profile({ min_vram_mb: 24000 })), /显存/);
  assert.equal(sharedIncompatibility(hardware, profile({ disk_gb: 50 })), '');
  assert.match(sharedIncompatibility(hardware, { ...profile({ disk_gb: 50 }), workflow_key: 'other' }), /磁盘/);
  const override = { compatible_accelerators: ['L4'], compute_spec: spec('A100') };
  assert.equal(sharedIncompatibility(shared, { manifest: override }), '');
  assert.match(sharedIncompatibility(shared, { manifest: { ...override, compute_spec: spec('A100', 'SHAPE_HIGHMEM') } }), /不足/);
  assert.equal(sharedCandidate([low, { ...shared, id: 'cold', warmup: {} }, shared], 'colab', workflow, choice), shared);
  for (const state of ['requested', 'allocating', 'warming', 'draining']) {
    assert.equal(instancePollInterval([{ ...shared, state }]), 3000);
    assert.equal(instancePollInterval([{ state }]), 5000);
  }
  assert.equal(instancePollInterval([shared]), 5000);
  for (const state of ['draining', 'requested', 'allocating', 'deleted']) {
    assert.equal(resolveInstanceSubmission({ instanceId: 'hot' }, [{ ...shared, state }]).ok, false);
  }
});

test('redacted pins clear stale account on create and retry, including waiting and random reruns', () => {
  const expected = { allocation: 'reuse_instance', instance_id: 'hot', account_id: null };
  for (const state of ['ready', 'busy', 'warming']) {
    const instances = [{ ...shared, state }];
    const pinned = { ...choice, accountId: 'old', instanceId: 'hot' };
    const decision = resolveInstanceSubmission(pinned, instances);
    assert.ok(decision.ok);
    assert.deepEqual({ allocation: decision.allocation, instance_id: decision.instanceId, account_id: decision.accountId }, expected);
    const draft = buildInitialRetryDraft({ execution_policy: { instance_id: 'hot' }, shared_instance: true }, pinned, instances, 60, true);
    assert.equal(draft.choice.accountId, null);
    const { allocation, instance_id, account_id } = buildRetryExecutionPolicy(draft.choice, 60, instances, [], workflow).policy;
    assert.deepEqual({ allocation, instance_id, account_id }, expected);
  }
  const autoRetry = buildInitialRetryDraft({ shared_instance: true }, { ...choice, accountId: 'old' }, [shared], 60);
  assert.equal(autoRetry.choice.accountId, null);
  const mock = { ...managed, provider: 'mock', account_id: 'mock-pool' };
  assert.equal(resolveInstanceSubmission({ instanceId: mock.id, accountId: mock.account_id }, [mock]).accountId, null);
  assert.equal(buildRetryExecutionPolicy({ ...choice, instanceId: low.id }, 60, [low], [], workflow).ok, false);
});

test('member runtime popover and instance center only offer a shared pin, even with privileged callbacks', async t => {
  const row = { ...managed, current_job_id: 'private-job', busy: true, state: 'busy', queue_depth: 1 };
  const props = { ...base, instances: [row], isAdmin: false, activeJobsCount: 1 };
  const center = markup(InstanceCenter, props);
  readOnly(center);
  assert.match(center.textContent, /团队共享保活热机（只读）/);
  assert.doesNotMatch(center.textContent, /private-job|pool/);
  assert.deepEqual(buttons(query('article', center)).map(el => el.textContent), ['去创作并锁定此机']);
  await mount(t, ColabRuntimeBar, props);
  await click(query('[aria-haspopup="dialog"]'));
  readOnly(document);
  assert.match(document.body.textContent, /在创作页锁定此热机/);
  assert.doesNotMatch(document.body.textContent, /private-job|pool/);
});

test('mock shared runtime hides emergency stop for members but keeps it for admins', async t => {
  const row = { ...shared, provider: 'mock', state: 'busy', busy: true };
  const props = { ...base, runtime: 'mock', instances: [row], activeJobsCount: 1, isAdmin: false };
  const root = await mount(t, ColabRuntimeBar, props);
  await click(query('[aria-haspopup="dialog"]'));
  const dialog = query('[role="dialog"]');
  assert.match(dialog.textContent, /1 个进行中/);
  assert.ok(!buttons(dialog).some(el => el.textContent.includes('急停任务')));
  await act(async () => root.render(createElement(ColabRuntimeBar, { ...props, isAdmin: true })));
  assert.equal(button('急停任务 (1)').disabled, false);
});

test('selection, creation and job rows are read-only for members and show eligibility and handoff', async t => {
  let changed;
  await mount(t, RuntimeSelection, { ...base, provider: 'colab', workflow, instances: [low, shared],
    value: { ...choice, accountId: 'old' }, onChange: next => { changed = next; } });
  const group = query('optgroup[label="团队共享保活热机"]');
  assert.equal(query('[value="low"]', group).disabled, true);
  assert.match(group.textContent, /显存或内存不足/);
  assert.match(group.textContent, /已预热 · 兼容/);
  await change(query('#runtime-instance'), 'hot');
  assert.equal(changed.accountId, null);
  assert.equal(changed.instanceId, 'hot');
  readOnly(document);
  for (const busy of [false, true]) {
    const page = markup(CreatePanel, {
      ...base, projectId: 'p', models: [], modelId: 'model', workflowId: 'wf', manifest, params: { prompt: '图' },
      instances: [{ ...shared, state: busy ? 'busy' : 'ready', busy, queue_depth: 1 }],
      presets: [], gallery: [], outputs: [], selectedAssets: [], jobs: [], uploadProgress: {}, batchCount: 1, maxRuntime: 60,
    });
    readOnly(page);
    assert.match(page.textContent, busy ? /前方排队 1 个任务.*自动排队接力/ : /自动秒复用/);
    assert.equal(buttons(page).find(b => b.textContent.includes('立即生成')).disabled, false);
  }
  const job = { project_id: 'p', shared_instance: true, instance_id: 'hot', instance_state: 'ready', state: 'completed' };
  const tasks = markup(TasksPanel, {
    jobs: [{ ...job, id: 'done' }, { ...job, id: 'retained', retention_mode: 'retain' },
      { ...job, id: 'waiting', state: 'waiting_for_capacity', queue_state: 'waiting_shared_instance' }],
    onRetain: noop, onCancelRetain: noop, onRelease: noop,
  });
  readOnly(tasks);
  assert.match(tasks.textContent, /运行于共享热机/);
  assert.match(tasks.textContent, /等待共享热机接力/);
});

test('admin create validates bounds, selected workflows and members, and supports unlimited', async t => {
  const writes = await admin(t);
  await click('申请共享保活机器');
  const minutes = query('input[type=number]');
  for (const n of [29, 30, 720, 721, 30.5]) {
    await change(minutes, String(n));
    assert.equal(button('确认申请').disabled, n !== 30 && n !== 720);
  }
  await click(query('form input[type=checkbox]'));
  await change(query('option[value="selected"]').parentElement, 'selected');
  assert.ok(button('确认申请').disabled);
  await click(query('form [role=group] input'));
  await change(query('option[value="selected_users"]').parentElement, 'selected_users');
  assert.ok(button('确认申请').disabled);
  await change(query('input[type=search]'), 'member');
  await click([...document.querySelectorAll('label')].find(el => el.textContent.includes('允许真实 GPU')).querySelector('input'));
  await change(query('option[value="L4:SHAPE_STANDARD"]').parentElement, 'L4:SHAPE_STANDARD');
  await click('确认申请');
  assert.equal(writes.length, 1);
  assert.equal(writes[0].path, '/api/gpu/instances/shared');
  assert.equal(writes[0].method, 'POST');
  assert.ok(writes[0].key);
  assert.deepEqual(writes[0].body, {
    provider: 'colab', account_id: null, gpu_selection: 'specific', requested_spec: spec('L4'),
    warmup_mode: 'selected', warmup_workflows: ['draw'], sharing_scope: 'selected_users',
    shared_user_ids: ['member'], keepalive_mode: 'unlimited', boot_retries: -1,
  });
});

test('custom boot retries validate before submission and allow explicit zero', async t => {
  const writes = await admin(t);
  for (const count of [37, 0]) {
    await click('申请共享保活机器');
    const select = query('option[value="custom"]').parentElement;
    assert.equal(select.value, '-1');
    await change(select, 'custom');
    const input = query('input[name=boot_retries]');
    for (const value of ['', '-1', '1.5', '1001', '1000', String(count)]) {
      await change(input, value);
      assert.equal(button('确认申请').disabled, !['1000', String(count)].includes(value));
    }
    await click('确认申请');
    assert.equal(writes.at(-1).body.boot_retries, count);
  }
});

test('admin polling preserves failed boot, separates history and confirms a prefilled manual retry', async t => {
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    writes.push({ path, body: JSON.parse(init.body), key: init.headers.get('Idempotency-Key') });
    return Response.json({ data: { ...managed, id: 'boot-' + writes.length } }, { status: 202 });
  });
  const props = { ...base, instances: [], isAdmin: true, provider: 'colab',
    accounts: [{ account_id: 'pool', alias: '主账号', colab_status: 'connected', allow_allocation: true }] };
  const root = await mount(t, InstanceCenter, props);
  await click('申请共享保活机器');
  const retries = () => [...document.querySelectorAll('label')].find(l => l.textContent.includes('额外重试次数')).querySelector('select');
  assert.equal(retries().value, '-1');
  await change(retries(), '2');
  await change(query('option[value=pool]').parentElement, 'pool');
  await change(query('option[value="G4:SHAPE_STANDARD"]').parentElement, 'G4:SHAPE_STANDARD');
  await click(query('form input[type=checkbox]'));
  await click('确认申请');
  assert.equal(writes[0].body.boot_retries, 2);
  const waiting = { ...managed, id: 'boot-1', state: 'requested', runtime_spec_reported: undefined,
    runtime_spec_requested: spec('G4'), provision_spec: { requested_account_id: 'pool', requested_spec: spec('G4') },
    keepalive_policy: { mode: 'unlimited' }, warmup: { mode: 'all_published' },
    boot: { attempts: 1, max_retries: 2, retries_used: 0, last_error: 'NO_RUNTIMES', next_retry_at: 1000 } };
  const poll = row => act(async () => root.render(createElement(InstanceCenter, { ...props, instances: [row] })));
  await poll(waiting);
  assert.match(query('article').textContent, /等待重试.*额外重试 0\/2.*第 1 次重试/);
  const unlimited = { ...waiting, boot: { ...waiting.boot, max_retries: -1, attempts: 8, retries_used: 7 } };
  await poll(unlimited);
  assert.match(query('article').textContent, /额外重试 7\/无限.*第 8 次重试/);
  assert.match(markup(ColabRuntimeBar, { ...props, instances: [unlimited] }).textContent, /额外重试 7\/无限/);
  await poll({ ...waiting, state: 'releasing', error_code: 'allocation_unknown' });
  assert.match(query('article').textContent, /待确认释放.*禁止自动重试/);
  assert.doesNotMatch(document.body.textContent, /重新申请/);
  const failed = { ...waiting, state: 'deleted', runtime_deleted: true, can_retry: true, release_reason: 'NO_RUNTIMES',
    boot: { attempts: 3, max_retries: 2, retries_used: 2 } };
  for (const can_retry of [undefined, false]) {
    await poll({ ...failed, can_retry });
    if (can_retry === undefined) await click('共享机器历史（1）');
    assert.ok(!buttons(document).some(b => b.textContent === '重新申请'));
    assert.match(document.body.textContent, /缺少释放确认/);
    assert.doesNotMatch(query('article').textContent, /已释放/);
  }
  await poll({ ...failed, can_retry: false, release_confirmed: true });
  assert.match(query('article').textContent, /开机失败 · 已释放/);
  assert.doesNotMatch(document.body.textContent, /缺少释放确认/);
  assert.ok(!buttons(document).some(b => b.textContent === '重新申请'));
  await poll({ ...failed, release_confirmed: false });
  assert.match(query('article').textContent, /释放未确认/);
  assert.ok(!buttons(document).some(b => b.textContent === '重新申请'));
  await poll(failed);
  assert.match(query('[role=status]').textContent, /开机失败.*已释放/);
  assert.match(query('[aria-label="共享机器历史"]').textContent, /暂无可分配.*已尝试 3 次.*2\/2/);
  assert.ok(query('[aria-label="历史 0"]'));
  const bar = markup(ColabRuntimeBar, { ...props, instances: [failed] });
  assert.match(bar.textContent, /上次共享 G4.*开机失败/);
  for (const component of [ColabRuntimeBar, InstanceCenter]) {
    assert.doesNotMatch(markup(component, { ...props, instances: [failed], isAdmin: false }).textContent,
      /开机失败|暂无可分配|重新申请|共享机器历史/);
  }
  await click('重新申请');
  assert.equal(writes.length, 1);
  assert.equal(retries().value, '2');
  await click('确认申请');
  assert.deepEqual(writes[1].body, { ...writes[0].body, retry_of: 'boot-1' });
  assert.notEqual(writes[0].key, writes[1].key);
  await poll({ ...failed, boot: { retried_by: 'boot-2' } });
  assert.ok(!buttons(document).some(b => b.textContent === '重新申请'));
});

test('shared history is compact, paged, admin-only and keeps dismissed releases available for review', async t => {
  const records = Array.from({ length: 8 }, (_, n) => ({
    ...managed, id: 'past-' + n, state: 'deleted', release_reason: 'NO_RUNTIMES',
    instance_label: '历史机器' + n, release_confirmed: n >= 2, can_retry: n >= 2,
    boot: { max_retries: 37, attempts: 38, retries_used: 37 },
  }));
  const waiting = { ...managed, id: 'waiting', state: 'requested', boot: { next_retry_at: 1000 } };
  const personal = { id: 'personal', state: 'deleted' };
  const props = { ...base, isAdmin: true, instances: [...records, waiting, personal] };
  const writes = [];
  t.mock.method(globalThis, 'fetch', async (path, init) => {
    assert.equal(path, '/api/gpu/instances/shared/history/hide');
    const body = JSON.parse(init.body);
    writes.push(body);
    return Response.json({ data: { count: body.instance_ids.length } });
  });
  const root = await mount(t, InstanceCenter, props);
  const history = () => query('[aria-label="共享机器历史"]');
  const cards = () => history().querySelectorAll('article');
  assert.equal(cards().length, 0);
  assert.ok(button('待核查（2）'));
  await click('共享机器历史（8）');
  assert.equal(cards().length, 5);
  await click('查看更多（剩余 3 条）');
  assert.equal(cards().length, 8);
  assert.match(cards()[0].textContent, /暂无可分配.*缺少释放确认/);
  await click(buttons(cards()[0]).find(b => b.textContent === '从历史移除'));
  assert.equal(writes.length, 0);
  await click('确认移除');
  assert.deepEqual(writes[0], { instance_ids: ['past-0'], confirmed: true });
  assert.equal(cards().length, 7);
  await click('待核查（2）');
  assert.equal(cards().length, 2);
  assert.doesNotMatch(history().textContent, /历史机器2/);
  assert.ok(!buttons(history()).some(b => b.textContent === '重新申请'));
  await click('清理历史（7）');
  assert.match(history().textContent, /确认从历史移除 7 条记录/);
  await click('取消清理');
  assert.equal(writes.length, 1);
  await click('清理历史（7）');
  await click('确认移除');
  assert.deepEqual(writes[1], { instance_ids: records.slice(1).map(r => r.id), confirmed: true });
  assert.equal(cards().length, 2);
  assert.ok(query('[aria-label="历史 1"]'));
  assert.match(query('[aria-label="共享实例"]').textContent, /等待重试/);
  const refreshed = { ...props, instances: records.map(r => ({ ...r, shared_history_hidden: true })) };
  await act(async () => root.render(createElement(InstanceCenter, { ...refreshed, key: 'reload' })));
  assert.equal(cards().length, 0);
  await click('待核查（2）');
  assert.equal(cards().length, 2);
  assert.doesNotMatch(history().textContent, /从历史移除|清理历史/);
  assert.doesNotMatch(markup(ColabRuntimeBar, refreshed).textContent, /上次共享/);
  assert.doesNotMatch(markup(InstanceCenter, { ...refreshed, isAdmin: false }).textContent, /待核查|共享机器历史/);
});

test('admin edits carry versions and unique keys, idle stop does not consent to interruption', async t => {
  const writes = await admin(t);
  await click('调整保活');
  await click('+120m');
  await click('保存修改');
  await click('共享范围');
  await change(query('option[value=account_assigned]').parentElement, 'account_assigned');
  await click('保存修改');
  await click('增量预热');
  await click(query('form [role=group] input'));
  await click('开始预热');
  await click('停止释放');
  await click('确认停止释放');
  assert.deepEqual(writes.map(w => [w.method, w.path, w.body]), [
    ['PATCH', '/api/gpu/instances/hot/keepalive', { expected_version: 3, keepalive_mode: 'timed', extend_minutes: 120 }],
    ['PATCH', '/api/gpu/instances/hot/sharing', { expected_version: 3, sharing_scope: 'account_assigned', shared_user_ids: [] }],
    ['POST', '/api/gpu/instances/hot/warmup', { expected_version: 3, warmup_mode: 'selected', warmup_workflows: ['draw'] }],
    ['POST', '/api/gpu/instances/hot/stop', { confirmed: true, stop_mode: 'force' }],
  ]);
  assert.equal(new Set(writes.map(w => w.key).filter(Boolean)).size, 4);
});

test('busy shared stop defaults to graceful and requires separate consent for force', async t => {
  const writes = await admin(t, { ...managed, busy: true, state: 'busy' });
  await click('停止释放');
  await click('确认排空');
  await click('停止释放');
  await click(query('input[type=radio]:not(:checked)'));
  assert.ok(button('确认停止释放').disabled);
  await click(query('form input[type=checkbox]'));
  await click('确认停止释放');
  assert.deepEqual(writes.map(w => w.body), [
    { confirmed: true, stop_mode: 'graceful' },
    { confirmed: true, stop_mode: 'force', force_interrupt_active_job: true },
  ]);
});

test('runtime pill distinguishes mock VMs and explicit offline mode from online shared Colab', () => {
  const offline = { ...shared, id: 'offline', provider: 'mock' };
  const describe = mod.exports.describeColabRuntime;
  const online = describe({ ...base, instances: [offline, shared] });
  assert.deepEqual(online.liveInstances, [shared]);
  assert.match(online.pillLabel, /共享热机/);
  assert.equal(describe({ ...base, instances: [offline] }).primaryInstance, null);
  const explicit = describe({ ...base, runtime: 'mock', instances: [shared] });
  assert.equal(explicit.tone, 'mock');
  assert.equal(explicit.pillLabel, '离线模拟');
});

test('mock startup without a usable Colab route keeps setup guidance visible', () => {
  for (const instances of [[], [{ ...shared, provider: 'mock' }]]) {
    const status = mod.exports.describeColabRuntime({ ...base, runtime: 'mock', instances });
    assert.equal(status.tone, 'attention');
    assert.equal(status.pillLabel, '连接 Colab');
    assert.equal(status.pillSub, '当前为模拟');
    const real = mod.exports.describeColabRuntime({ ...base, runtime: 'colab', instances });
    assert.equal(real.pillSub, '未授权账号');
    const offline = mod.exports.describeColabRuntime({ ...base, runtime: 'mock', instances, settings: { offline_mode: true } });
    assert.equal(offline.tone, 'mock');
  }
});

test('admin can warm all published workflows without selecting individual entries', async t => {
  const writes = await admin(t);
  await click('增量预热');
  assert.equal(query('form option[value=none]'), null);
  await change(query('form select'), 'all_published');
  await click('开始预热');
  assert.deepEqual(writes[0].body, { expected_version: 3, warmup_mode: 'all_published', warmup_workflows: [] });
});

for (const [label, save] of [['调整保活', '保存修改'], ['共享范围', '保存修改'], ['增量预热', '开始预热']]) {
  test(label + ' uses the refreshed version after conflict without closing the form', async t => {
    const versions = [];
    t.mock.method(globalThis, 'fetch', async (_, init) => {
      versions.push(JSON.parse(init.body).expected_version);
      return versions.length === 1
        ? Response.json({ error: { code: 'INSTANCE_CONFLICT', message: 'conflict' } }, { status: 409 })
        : Response.json({ data: managed });
    });
    let refreshed = false;
    const props = { ...base, isAdmin: true, instances: [managed], onRefresh: () => { refreshed = true; } };
    const root = await mount(t, InstanceCenter, props);
    await click(label);
    if (label === '调整保活') await click('+120m');
    if (label === '增量预热') await change(query('form select'), 'all_published');
    await click(save);
    assert.ok(refreshed);
    await act(async () => root.render(createElement(InstanceCenter, { ...props, instances: [{ ...managed, version: 4 }] })));
    await click(save);
    assert.deepEqual(versions, [3, 4]);
  });
}
