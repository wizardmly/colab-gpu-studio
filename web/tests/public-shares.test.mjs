import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { test } from 'node:test';
import { build } from 'esbuild';
import { JSDOM } from 'jsdom';
import { act, createElement as h } from 'react';
import { createRoot } from 'react-dom/client';

async function bundle(contents) {
  const { outputFiles } = await build({
    stdin: { contents, resolveDir: process.cwd() },
    bundle: true, write: false, format: 'cjs', platform: 'node', jsx: 'automatic',
    external: ['react', 'react-dom/client', 'lucide-react'],
    loader: { '.css': 'empty', '.module.css': 'empty' }, define: { 'import.meta.env': '{}' },
  });
  return () => {
    const mod = { exports: {} };
    new Function('require', 'module', 'exports', outputFiles[0].text)(createRequire(import.meta.url), mod, mod.exports);
    return mod.exports;
  };
}

const main = await bundle("import './src/main'");
const { PublicSharePage, ShareAssetDialog, GalleryPanel } = (await bundle(
  "export * from './src/pages/PublicSharePage'; export * from './src/components/ShareAssetDialog'; export * from './src/pages/GalleryPage'"
))();
const media = {
  title: '夜航', media_type: 'audio', mime: 'audio/flac', sample_rate: 48000, duration_seconds: 180,
  media_url: '/api/public/shares/sample/media', credit: 'Powered by ACE Music', lyrics: '灯火阑珊',
  prompt: 'private', show_prompt: false, download_url: 'hidden', allow_download: false,
};
const click = label => act(async () => [...document.querySelectorAll('button')].find(el => el.textContent === label).click());
const ok = data => Response.json({ data, error: null });

function setup(t, handler, entry = false) {
  const { window } = new JSDOM('<div id="root"></div>', { url: 'https://example.test/s/sample/' });
  Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
  t.mock.method(globalThis, 'fetch', handler);
  const root = entry ? undefined : createRoot(document.getElementById('root'));
  t.after(async () => {
    if (root) await act(async () => root.unmount());
    window.close();
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  });
  return node => act(async () => root.render(node));
}

test('public entry skips Studio, loads only unauthenticated metadata, and renders audio controls and lyrics', async t => {
  const calls = [];
  setup(t, async (url, init) => { calls.push([url, init.credentials]); return ok(media); }, true);
  await act(async () => { main(); });
  assert.deepEqual(calls, [['/api/public/shares/sample', 'omit']]);
  assert.equal(document.querySelector('h1').textContent, media.title);
  assert.match(document.body.textContent, /48 kHz/);
  assert.match(document.body.textContent, /灯火阑珊/);
  assert.equal(document.querySelector('a').rel, 'noopener noreferrer');
  assert.doesNotMatch(document.body.textContent, /private|下载|登录/);
  const audio = document.querySelector('audio');
  assert.equal(audio.getAttribute('controlslist'), 'nodownload');
  audio.play = async () => audio.dispatchEvent(new window.Event('playing'));
  await act(async () => document.querySelector('[aria-label="播放"]').click());
  assert.ok(document.querySelector('[aria-label="暂停"]'));
  await act(async () => { audio.currentTime = 88; audio.dispatchEvent(new window.Event('timeupdate')); });
  assert.equal(document.querySelector('input').value, '88');
  assert.match(document.body.textContent, /1:28/);
});

test('audio recovers from policy denial, interrupted play and paused seeks without a network probe', async t => {
  let probes = 0;
  const render = setup(t, async (_, init) => {
    if (init.method === 'HEAD') {
      probes++;
      return new Response(null, { status: 503 });
    }
    return ok(media);
  });
  await render(h(PublicSharePage, { token: 'sample' }));
  const audio = document.querySelector('audio');
  const play = () => act(async () => document.querySelector('[aria-label="播放"]').click());
  const emit = name => act(async () => audio.dispatchEvent(new window.Event(name)));
  for (const name of ['NotAllowedError', 'AbortError']) {
    audio.play = async () => { throw new window.DOMException('', name); };
    await play();
    assert.equal(document.querySelector('audio'), audio);
    assert.doesNotMatch(document.body.textContent, /加载中/);
  }
  for (const event of ['canplay', 'seeked']) {
    await emit('waiting');
    assert.match(document.body.textContent, /加载中/);
    await emit(event);
    assert.doesNotMatch(document.body.textContent, /加载中/);
  }
  assert.equal(probes, 0);
  Object.defineProperty(audio, 'error', { value: { code: 3 } });
  await play();
  assert.equal(probes, 1);
  assert.match(document.body.textContent, /云端资源繁忙/);
});

test('public video and image respect permissions, toggle fullscreen, and display server errors', async t => {
  let status = 200;
  const render = setup(t, async url => {
    if (status !== 200) return new Response(null, { status });
    const type = url.split('/').pop();
    return ok({ ...media, mime: type + '/test', media_type: type, allow_download: true, show_prompt: true });
  });
  await render(h(PublicSharePage, { token: 'video' }));
  assert.ok(document.querySelector('video[controls][playsinline]:not([controlslist])'));
  assert.match(document.body.textContent, /private/);
  assert.doesNotMatch(document.body.textContent, /灯火阑珊/);
  assert.ok(document.querySelector('a[download]'));
  await render(h(PublicSharePage, { token: 'image' }));
  await act(async () => document.querySelector('img').click());
  assert.ok(document.querySelector('[data-full="true"]'));
  await act(async () => window.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })));
  assert.ok(document.querySelector('[data-full="false"]'));
  status = 503;
  await act(async () => document.querySelector('img').dispatchEvent(new window.Event('error')));
  assert.match(document.body.textContent, /云端资源繁忙/);
  status = 429;
  await click('重试');
  assert.match(document.body.textContent, /过于频繁/);
  status = 404;
  await click('重试');
  assert.match(document.body.textContent, /已失效/);
  assert.equal(document.querySelector('button'), null);
});

test('share dialog creates and copies, saves flags, rotates and revokes', async t => {
  let share = null;
  let closed = false;
  const copied = [];
  const changes = [];
  const render = setup(t, async (url, init) => {
    assert.equal(url, '/api/assets/work/share');
    if (init.method === 'DELETE') { share = null; return ok({}); }
    if (init.method !== 'POST') return ok({ share });
    const config = JSON.parse(init.body);
    share = { ...config, asset_id: 'work', url: config.regenerate ? '/s/second' : '/s/first', expires_at: null };
    return ok(share);
  });
  Object.assign(window.HTMLDialogElement.prototype, { showModal() {}, close() {} });
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async url => copied.push(url) } });
  t.after(() => delete navigator.clipboard);
  await render(h(ShareAssetDialog, {
    asset: { id: 'work', mime: 'audio/mpeg' }, changed: next => changes.push(next), close: () => { closed = true; },
  }));
  assert.equal(document.querySelector('[aria-pressed="true"]').textContent, '7 天');
  assert.equal(document.querySelectorAll('input:checked').length, 0);
  await click('创建并复制链接');
  assert.deepEqual(copied, ['https://example.test/s/first']);
  assert.equal(share.allow_download, false);
  assert.equal(share.show_prompt, false);
  await click('永久');
  await act(async () => document.querySelectorAll('input[type=checkbox]').forEach(input => input.click()));
  await click('保存设置');
  assert.ok(share.ttl === 'never' && share.allow_download && share.show_prompt);
  assert.equal(share.url, '/s/first');
  await click('重置链接');
  await click('确认重置');
  assert.equal(copied.at(-1), 'https://example.test/s/second');
  await click('取消分享');
  await click('确认取消分享');
  assert.ok(closed && !share && changes.at(-1) === null);
});

test('owners can still revoke a link when the server encryption key has changed', async t => {
  let revoked = false;
  const render = setup(t, async (url, init) => {
    if (init.method === 'DELETE') { revoked = true; return ok({}); }
    return Response.json({ code: 'SHARE_KEY_UNAVAILABLE', message: '无法解密链接' }, { status: 503 });
  });
  Object.assign(window.HTMLDialogElement.prototype, { showModal() {}, close() {} });
  await render(h(ShareAssetDialog, {
    asset: { id: 'work', mime: 'audio/mpeg' }, changed: () => {}, close: () => {},
  }));
  assert.match(document.body.textContent, /无法解密链接/);
  assert.equal(document.querySelector('button:not([type="button"])'), null);
  await click('取消分享');
  await click('返回');
  assert.equal(revoked, false);
  await click('取消分享');
  await click('确认取消分享');
  assert.ok(revoked);
});

test('key rotation allows an explicit reset with new settings and no old token', async t => {
  const writes = [];
  const render = setup(t, async (_, init) => {
    if (init.method === 'POST') {
      writes.push(JSON.parse(init.body));
      return ok({ ...writes[0], url: '/s/replacement', asset_id: 'work' });
    }
    return Response.json({ code: 'SHARE_KEY_UNAVAILABLE', message: '无法解密链接' }, { status: 503 });
  });
  Object.assign(window.HTMLDialogElement.prototype, { showModal() {}, close() {} });
  await render(h(ShareAssetDialog, { asset: { id: 'work', mime: 'image/png' }, changed: () => {}, close: () => {} }));
  assert.equal(document.querySelector('[aria-label="分享链接"]'), null);
  await click('重置链接');
  await click('返回');
  assert.equal(writes.length, 0);
  await click('24 小时');
  await click('重置链接');
  await click('确认重置');
  assert.deepEqual(writes, [{ ttl: '24h', allow_download: false, show_prompt: false, regenerate: true }]);
  assert.equal(document.querySelector('[aria-label="分享链接"]').value, 'https://example.test/s/replacement');
  assert.doesNotMatch(document.body.textContent, /无法解密链接/);
});

test('gallery highlights shares and skips diagnostic files', async t => {
  const render = setup(t, async () => assert.fail('unexpected request'));
  let selected;
  await render(h(GalleryPanel, {
    gallery: [{ id: 'a', mime: 'image/png', filename: 'a.png', source_job_id: 'job' },
      { id: 'b', mime: 'application/json', filename: 'b.json', source_job_id: 'job' }],
    sharedIds: new Set(['a']), onShare: asset => { selected = asset.id; },
  }));
  const buttons = document.querySelectorAll('button[title*="分享"]');
  assert.equal(buttons.length, 1);
  assert.equal(buttons[0].dataset.shared, 'true');
  await act(async () => buttons[0].click());
  assert.equal(selected, 'a');
});
