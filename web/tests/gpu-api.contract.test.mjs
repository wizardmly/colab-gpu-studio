import assert from 'node:assert/strict';
import { test, beforeEach } from 'node:test';
import { readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { tmpdir } from 'node:os';
import { transform } from 'esbuild';

const sourcePath = join(process.cwd(), 'src/lib/gpu-api.ts');
let api;
let requests;

beforeEach(async () => {
  requests = [];
  globalThis.window = {
    setTimeout,
    clearTimeout,
    dispatchEvent() {},
  };
  globalThis.sessionStorage = {
    getItem() { return ''; },
    setItem() {},
    removeItem() {},
  };
  globalThis.fetch = async (url, init) => {
    requests.push({ url: String(url), init });
    return new Response(JSON.stringify({ data: { ok: true }, request_id: 'contract-1' }), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    });
  };
  const source = readFileSync(sourcePath, 'utf8');
  const compiled = await transform(source, {
    loader: 'ts',
    format: 'esm',
    target: 'es2020',
    define: { 'import.meta.env.VITE_API_BASE_URL': '""' },
    sourcemap: false,
  });
  const modulePath = join(tmpdir(), `gpu-api-contract-${Date.now()}-${Math.random()}.mjs`);
  writeFileSync(modulePath, compiled.code);
  api = await import(`${pathToFileURL(modulePath).href}?test=${Math.random()}`);
});

function lastRequest() {
  assert.equal(requests.length, 1);
  return requests[0];
}

function header(request, name) {
  return request.init.headers instanceof Headers
    ? request.init.headers.get(name)
    : request.init.headers?.[name];
}

async function jsonBody(call) {
  await call;
  const request = lastRequest();
  return { request, body: JSON.parse(request.init.body) };
}

test('permanent job deletion encodes ids and requires explicit output cleanup', async () => {
  for (const flag of [undefined, true]) {
    requests = [];
    await api.deleteGpuJob('task/1?#', flag);
    const single = lastRequest();
    assert.equal(single.init.method, 'DELETE');
    assert.equal(single.url, '/api/gpu/jobs/task%2F1%3F%23?delete_outputs=' + Boolean(flag));
    requests = [];
    const { request, body } = await jsonBody(api.batchDeleteGpuJobs(['one', 'two'], flag));
    assert.equal(request.url, '/api/gpu/jobs/batch-delete');
    assert.equal(request.init.method, 'POST');
    assert.deepEqual(body, { job_ids: ['one', 'two'], delete_outputs: Boolean(flag) });
  }
});

test('exports the v0.2 account, instance, and workbench client functions', () => {
  for (const name of [
    'getGoogleAccounts', 'createGoogleAccount', 'updateGoogleAccount',
    'disconnectGoogleAccount', 'startGoogleAccountAuth', 'getAccountRuntimes',
    'listGpuInstances', 'getGpuInstance', 'getInstanceJobs', 'getInstanceEvents',
    'setInstanceRetention', 'stopInstance', 'getWorkbench', 'workbenchAction',
  ]) assert.equal(typeof api[name], 'function', `${name} should be exported`);
});

test('account writes use the account routes and caller-supplied idempotency key', async () => {
  let result = await jsonBody(api.createGoogleAccount({ alias: 'main' }, 'acct-create-1'));
  assert.equal(result.request.url, '/api/gpu/accounts');
  assert.equal(result.request.init.method, 'POST');
  assert.equal(header(result.request, 'Idempotency-Key'), 'acct-create-1');
  assert.deepEqual(result.body, { alias: 'main' });

  requests = [];
  result = await jsonBody(api.updateGoogleAccount('account/1', { enabled: false }, 'acct-update-1'));
  assert.equal(result.request.url, '/api/gpu/accounts/account%2F1');
  assert.equal(result.request.init.method, 'PATCH');
  assert.equal(header(result.request, 'Idempotency-Key'), 'acct-update-1');
  assert.deepEqual(result.body, { enabled: false });

  requests = [];
  result = await jsonBody(api.disconnectGoogleAccount('account/1', 'acct-disconnect-1'));
  assert.equal(result.request.url, '/api/gpu/accounts/account%2F1/disconnect');
  assert.equal(result.request.init.method, 'POST');
  assert.equal(header(result.request, 'Idempotency-Key'), 'acct-disconnect-1');
});

test('account auth and runtime reads preserve the typed route contract', async () => {
  await api.startGoogleAccountAuth('account/1', 'colab', 'oauth-1');
  let request = lastRequest();
  assert.equal(request.url, '/api/gpu/accounts/account%2F1/auth/colab/start');
  assert.equal(header(request, 'Idempotency-Key'), 'oauth-1');
  assert.deepEqual(JSON.parse(request.init.body), { purpose: 'colab' });

  requests = [];
  await api.getAccountRuntimes('account/1');
  request = lastRequest();
  assert.equal(request.url, '/api/gpu/accounts/account%2F1/runtimes');
  assert.equal(request.init.method, undefined);
});

test('instance reads encode ids and query state', async () => {
  await api.listGpuInstances({ state: 'retained_idle', account_id: 'acct/1' });
  let request = lastRequest();
  assert.equal(request.url, '/api/gpu/instances?state=retained_idle&account_id=acct%2F1');

  requests = [];
  await api.getGpuInstance('instance/1');
  assert.equal(lastRequest().url, '/api/gpu/instances/instance%2F1');
  requests = [];
  await api.getInstanceJobs('instance/1');
  assert.equal(lastRequest().url, '/api/gpu/instances/instance%2F1/jobs');
  requests = [];
  await api.getInstanceEvents('instance/1');
  assert.equal(lastRequest().url, '/api/gpu/instances/instance%2F1/events');
});

test('retention, stop, and workbench writes send exact safe bodies', async () => {
  let result = await jsonBody(api.setInstanceRetention('instance/1', {
    retention_mode: 'retain', idle_minutes: 15, expected_version: 7,
  }, 'retain-1'));
  assert.equal(result.request.url, '/api/gpu/instances/instance%2F1/retention');
  assert.equal(result.request.init.method, 'PATCH');
  assert.equal(header(result.request, 'Idempotency-Key'), 'retain-1');
  assert.deepEqual(result.body, { retention_mode: 'retain', idle_minutes: 15, expected_version: 7 });

  requests = [];
  result = await jsonBody(api.stopInstance('instance/1', 'stop-1'));
  assert.equal(result.request.url, '/api/gpu/instances/instance%2F1/stop');
  assert.equal(header(result.request, 'Idempotency-Key'), 'stop-1');
  assert.deepEqual(result.body, { confirmed: true });

  requests = [];
  await api.getWorkbench('instance/1');
  assert.equal(lastRequest().url, '/api/gpu/instances/instance%2F1/workbench');
  requests = [];
  result = await jsonBody(api.workbenchAction('instance/1', 'health', { verbose: true }, 'workbench-1'));
  assert.equal(result.request.url, '/api/gpu/instances/instance%2F1/workbench/actions');
  assert.equal(header(result.request, 'Idempotency-Key'), 'workbench-1');
  assert.deepEqual(result.body, { action: 'health', verbose: true });
  requests = [];
  result = await jsonBody(api.workbenchAction('instance/1', 'get_reviewed_graph', {
    workflow_key: 'demo-mock', workflow_version: 1,
  }, 'graph-1'));
  assert.deepEqual(result.body, { action: 'get_reviewed_graph', workflow_key: 'demo-mock', workflow_version: 1 });
});

test('Google OAuth config reads target the shared app or the selected account', async () => {
  await api.getGoogleClientConfig();
  let request = lastRequest();
  assert.equal(request.url, '/api/gpu/auth/google/config');
  assert.equal(request.init.method, undefined);

  requests = [];
  await api.getGoogleClientConfig('account/1');
  request = lastRequest();
  assert.equal(request.url, '/api/gpu/auth/google/config?account_id=account%2F1');
});

test('Google OAuth config writes include account_id only for account-specific apps', async () => {
  let result = await jsonBody(api.saveGoogleClientConfig({ client_id: 'client', client_secret: 'secret1234', confirmed: true }));
  assert.equal(result.request.url, '/api/gpu/auth/google/config');
  assert.deepEqual(result.body, { client_id: 'client', client_secret: 'secret1234', confirmed: true });

  requests = [];
  result = await jsonBody(api.saveGoogleClientConfig({ account_id: 'account/1', client_json: { web: {} }, confirmed: true }));
  assert.equal(result.request.url, '/api/gpu/auth/google/config');
  assert.deepEqual(result.body, { account_id: 'account/1', client_json: { web: {} }, confirmed: true });
});

test('createGpuBatch accepts the v0.2 retain mode and envelopes are unwrapped', async () => {
  const result = await api.createGpuBatch([], 'retain', 900, 'batch-1');
  assert.deepEqual(result, { ok: true });
  const request = lastRequest();
  assert.equal(header(request, 'Idempotency-Key'), 'batch-1');
  assert.deepEqual(JSON.parse(request.init.body), { jobs: [], mode: 'retain', idle_seconds: 900 });

  requests.length = 0;
  await api.createGpuBatch([], 'retain', 2400, 'batch-2');
  assert.deepEqual(JSON.parse(lastRequest().init.body), { jobs: [], mode: 'retain', idle_seconds: 1800 });
});

for (const failure of ['network', '500']) {
  test(`logout on ${failure} clears only the original local session`, async () => {
    let token;
    let expired = 0;
    window.dispatchEvent = () => { expired += 1; };
    sessionStorage.getItem = () => token;
    sessionStorage.removeItem = () => { token = ''; };
    globalThis.fetch = async () => {
      if (failure === 'network') throw new Error('offline');
      return new Response('{}', { status: 500 });
    };
    token = 'original';
    await assert.rejects(api.logoutSession(), failure === 'network' ? /offline/ : /500/);
    assert.equal(token, '');
    assert.equal(expired, 1);

    token = 'original';
    const pending = api.logoutSession();
    token = 'new';
    await assert.rejects(pending);
    assert.equal(token, 'new');
    assert.equal(expired, 1);
  });
}

test('media probe sends a one-byte authenticated GET and preserves Drive errors', async () => {
  sessionStorage.getItem = () => 'probe-token';
  for (const [code, status, retryable] of [
    ['DRIVE_AUTH_REQUIRED', 409, false], ['DRIVE_RATE_LIMITED', 503, true], ['DRIVE_ASSET_NOT_FOUND', 404, false],
  ]) {
    const error = { code, message: '云盘错误 ' + code, retryable };
    globalThis.fetch = async (url, init) => {
      requests.push({ url, init });
      return Response.json({ data: null, error, request_id: 'req' }, { status });
    };
    assert.deepEqual(await api.probeAssetMediaError('a/b', 'preview'), error);
    const request = requests.pop();
    assert.equal(request.url, '/api/assets/a%2Fb/preview');
    assert.equal(request.init.method ?? 'GET', 'GET');
    assert.equal(request.init.credentials, 'include');
    assert.equal(header(request, 'Range'), 'bytes=0-0');
    assert.equal(header(request, 'Authorization'), 'Bearer probe-token');
  }
});

test('media probe handles network failure, non-JSON proxies and successful media without a token', async () => {
  globalThis.fetch = async () => { throw new Error('offline'); };
  assert.deepEqual(await api.probeAssetMediaError('clip'), {
    code: 'NETWORK_ERROR', message: '网络连接异常，请稍后重试', retryable: true,
  });
  globalThis.fetch = async () => new Response('<html>bad gateway</html>', { status: 502 });
  assert.deepEqual(await api.probeAssetMediaError('clip'), {
    code: 'HTTP_ERROR', message: '媒体加载失败（502）', retryable: true,
  });
  for (const status of [200, 206]) {
    globalThis.fetch = async (url, init) => {
      requests.push({ url, init });
      return new Response('x', { status });
    };
    assert.equal(await api.probeAssetMediaError('clip'), null);
    const request = requests.pop();
    assert.equal(request.url, '/api/assets/clip/download');
    assert.equal(header(request, 'Authorization'), null);
  }
});

test('preserves backend OAuth, rate and input failures for the UI', async () => {
  for (const [code, status] of [['OAUTH_BUSY', 503], ['RATE_UNKNOWN', 503], ['INPUT_ASSET_MISSING', 404]]) {
    globalThis.fetch = async () => Response.json({ error: { code, message: '服务端提示' } }, { status });
    await assert.rejects(api.apiFetch('/api/gpu/test'), { name: 'ApiError', status, code, message: '服务端提示' });
  }
});

test('renameProject PATCH encodes the id, sends a trimmed title and preserves backend validation errors', async () => {
  const { request, body } = await jsonBody(api.renameProject('project/id', '  新项目  '));
  assert.equal(request.init.method, 'PATCH');
  assert.equal(request.url, '/api/gpu/projects/project%2Fid');
  assert.deepEqual(body, { title: '新项目' });
  globalThis.fetch = async () => Response.json({ error: { code: 'PROJECT_INVALID', message: '项目名不能为空' } }, { status: 400 });
  await assert.rejects(api.renameProject('p', ''), { code: 'PROJECT_INVALID', message: '项目名不能为空' });
});

test('LoRA listing scopes the catalog and jobs send picks outside graph params', async () => {
  await api.getGpuLoras('h3/i2v');
  assert.equal(lastRequest().url, '/api/gpu/loras?workflow_key=h3%2Fi2v');
  requests = [];
  const loras = [{ id: 'camera-motion', strength: 0.8 }, { id: 'drive-id', strength: -0.5 }];
  const { body } = await jsonBody(api.createGpuJob({ params: { prompt: 'camera motion,' }, loras }, 'wave4'));
  assert.deepEqual(body, { params: { prompt: 'camera motion,' }, loras });
  requests = [];
  const batch = await jsonBody(api.createGpuBatch([{ loras }], 'smart', 60, 'wave4'));
  assert.deepEqual(batch.body.jobs[0], { loras });
});

test('Drive LoRA upload validates decimal size, initializes a session and sends only bytes to Drive', async () => {
  for (const [name, size] of [['bad.ckpt', 2], ['a/b.safetensors', 1], ['a.safetensors', 0], ['a.safetensors', 1500000001]]) {
    await assert.rejects(api.uploadDriveLora({ name, size }), /1.5 GB/);
  }
  assert.equal(requests.length, 0);
  const file = { name: 'a.SAFETENSORS', size: 1500000000 };
  const progress = [];
  let status = 200;
  globalThis.fetch = async (url, init) => {
    assert.equal(url, '/api/gpu/loras/upload');
    assert.equal(init.method, 'POST');
    assert.deepEqual(JSON.parse(init.body), file);
    return Response.json({ data: { upload_url: 'https://drive.test/session' } });
  };
  const original = globalThis.XMLHttpRequest;
  globalThis.XMLHttpRequest = class {
    upload = {};
    open(method, url) { assert.deepEqual([method, url], ['PUT', 'https://drive.test/session']); }
    setRequestHeader(name, value) { assert.deepEqual([name, value], ['Content-Type', 'application/octet-stream']); }
    send(body) {
      assert.equal(body, file);
      this.upload.onprogress({ loaded: file.size / 2 });
      this.status = status;
      this.onload();
    }
  };
  try {
    await api.uploadDriveLora(file, p => progress.push(p));
    assert.deepEqual(progress, [50, 100]);
    status = 403;
    await assert.rejects(api.uploadDriveLora(file), /权限/);
  } finally { globalThis.XMLHttpRequest = original; }
});
