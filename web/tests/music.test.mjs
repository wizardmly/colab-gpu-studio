import assert from 'node:assert/strict';
import { test } from 'node:test';
import { build } from 'esbuild';
import { createRequire } from 'node:module';
import { JSDOM } from 'jsdom';
import { createElement as h, act, createRef } from 'react';
import { createRoot } from 'react-dom/client';

const { outputFiles } = await build({
  stdin: { contents: `
    export * from './src/lib/music-params';
    export * from './src/components/AudioPlayerProvider';
    export * from './src/components/AudioTrackCard';
    export * from './src/components/MiniAudioPlayer';
    export { MusicCreatePanel } from './src/components/MusicCreatePanel';
    export * from './src/pages/CreatePage';
  `, resolveDir: process.cwd() },
  bundle: true, write: false, format: 'cjs', platform: 'node', jsx: 'automatic',
  external: ['react', 'lucide-react'], loader: { '.module.css': 'empty' }, define: { 'import.meta.env': '{}' },
});
const mod = { exports: {} };
new Function('require', 'module', 'exports', outputFiles[0].text)(createRequire(import.meta.url), mod, mod.exports);
const { languages, composeMusicParams, parseMusicParams, musicBudget, sanitizeMusicReuseParams,
  AudioPlayerProvider, AudioTrackCard, MiniAudioPlayer, MusicCreatePanel, CreatePanel } = mod.exports;

const form = { styleText: 'City pop, 92 BPM, C major', lyrics: '[Verse]\n清晨', instrumental: false,
  language: 'zh', bpm: '120', keyscale: 'A minor' };

test('all 30 languages round-trip with arrangement, lyrics and generation settings', () => {
  assert.equal(new Set(languages.map(([code]) => code)).size, 30);
  const base = { duration: 60, seed: -1, steps: 8, output_format: 'mp3', cfg: 1.2, use_abc: false, loop_depth: 3 };
  for (const [language, , name] of languages) {
    const draft = { ...form, language };
    const params = composeMusicParams(draft, { ...base, ...draft, bad: true });
    assert.deepEqual(params, { ...base, caption: form.styleText + '\nArrangement: ' + name + ' vocals, 120 BPM, Key: A minor', lyrics: form.lyrics });
    assert.deepEqual(parseMusicParams(params), { ...base, caption: params.caption, ...draft });
  }
  assert.equal(parseMusicParams({ caption: form.styleText }).styleText, form.styleText);
});

test('instrumental mode preserves the vocal draft and excludes vocals from the budget', () => {
  const draft = Object.freeze({ ...form, instrumental: true });
  const params = composeMusicParams(draft);
  assert.equal(params.lyrics, '[Instrumental]');
  assert.doesNotMatch(params.caption, /vocals/);
  assert.equal(parseMusicParams(params).instrumental, true);
  assert.equal(composeMusicParams({ ...draft, instrumental: false }).lyrics, form.lyrics);
  assert.equal(musicBudget(params).length, params.caption.length + 14 + 21);
});

test('joint character limit includes the 21 characters in the upstream template', () => {
  for (const lyrics of ['', '  \n\t', undefined]) {
    const budget = musicBudget({ caption: 'a'.repeat(4070), lyrics });
    assert.equal(budget.length, 4105);
    assert.equal(budget.exceeded, true);
  }
  for (const length of [3800, 3801, 4096, 4097]) {
    assert.deepEqual(musicBudget({ caption: '国风', lyrics: 'a'.repeat(length - 23) }),
      { length, limit: 4096, warning: length > 3800, exceeded: length > 4096 });
  }
});

test('reuse intersects the manifest with the wire allowlist and resets the seed', () => {
  const manifest = { parameters: { caption: { type: 'string' }, seed: { type: 'integer', min: 0 },
    steps: { type: 'integer', min: 6 }, language: { type: 'string' } } };
  const raw = { caption: 'pop', language: 'zh', instrumental: true, seed: 22, steps: 5, cfg: 1, private: 'x' };
  assert.deepEqual(sanitizeMusicReuseParams(raw, manifest), { caption: 'pop', seed: -1 });
  assert.deepEqual(sanitizeMusicReuseParams(raw, { modality: 'audio' }), {});
  assert.deepEqual(sanitizeMusicReuseParams(raw, { parameters: [{ key: 'caption', type: 'string' }] }), { caption: 'pop' });
});

test('music studio blocks submission beyond the combined limit, including overhead', async () => {
  const { renderToStaticMarkup } = await import('react-dom/server');
  const manifest = { modality: 'audio', parameters: { caption: { type: 'string' }, lyrics: { type: 'string' } } };
  const workflow = { id: 'song', state: 'published', workflow_key: 'ace-music-v1-flash', manifest };
  for (const [n, blocked] of [[4096, false], [4097, true]]) {
    const html = renderToStaticMarkup(h(CreatePanel, {
      workflows: [workflow], workflowId: workflow.id, projectId: 'p', manifest, models: [], presets: [],
      runtime: 'mock', runtimeChoice: { lifecycle: 'save' }, accounts: [], instances: [], gallery: [],
      batchCount: 4, params: { caption: 'a', lyrics: 'b'.repeat(n - 22) },
    }));
    const dom = new JSDOM(html);
    const button = [...dom.window.document.querySelectorAll('button')].find(b => b.textContent.includes('立即生成 4 首歌曲'));
    assert.equal(button.disabled, blocked);
    assert.match(dom.window.document.body.textContent, new RegExp(n + ' / 4096'));
    dom.window.close();
  }
});

test('music controls respect imported options, numeric constraints and safe workflow credits', async () => {
  const { renderToStaticMarkup } = await import('react-dom/server');
  const parameters = [
    { key: 'caption', type: 'string', default: 'Quiet piano' }, { key: 'lyrics', type: 'string' },
    { key: 'duration', type: 'number', min: 45, max: 130, step: 5, default: 90 },
    { key: 'output_format', type: 'enum', default: 'flac', options: ['wav', { value: 'flac', label: '无损' }] },
  ];
  const render = attribution => {
    const html = renderToStaticMarkup(h(MusicCreatePanel, { manifest: { parameters, attribution }, params: {} }));
    return JSDOM.fragment(html);
  };
  const panel = render({ text: 'Example Studio', url: 'https://example.com/music' });
  const credit = panel.querySelector('a');
  assert.equal(credit.textContent, 'Example Studio');
  assert.equal(credit.getAttribute('href'), 'https://example.com/music');
  assert.equal(credit.rel, 'noopener noreferrer');
  assert.equal(credit.target, '_blank');
  assert.equal(panel.querySelector('textarea').value, 'Quiet piano');
  const duration = panel.querySelector('[name=duration]');
  assert.deepEqual([duration.min, duration.max, duration.step, duration.value], ['45', '130', '5', '90']);
  assert.deepEqual([...panel.querySelectorAll('[aria-label="歌曲时长"] button')].map(b => b.textContent), ['1分', '2分']);
  assert.deepEqual([...panel.querySelectorAll('[aria-label="输出格式"] button')].map(b => [b.textContent, b.ariaPressed]),
    [['WAV', 'false'], ['无损 · 推荐', 'true']]);
  assert.doesNotMatch(panel.textContent, /采样步数|引导强度|ABC 乐谱|思考深度|随机种子/);
  for (const url of ['javascript:alert(1)', 'http://example.com', '/relative', 'https://a.b\r\nX: 1']) {
    const fallback = render({ text: 'Unsafe', url }).querySelector('a');
    assert.equal(fallback.getAttribute('href'), 'https://acemusic.ai');
    assert.equal(fallback.textContent, 'Powered by ACE Music');
  }
});

test('one lazy media element serves cards, viewer and mini player and releases each source', async t => {
  const { window } = new JSDOM('<div id="root"></div>', { url: 'http://localhost' });
  Object.assign(globalThis, { window, document: window.document, IS_REACT_ACT_ENVIRONMENT: true });
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    window.close();
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  });
  const ref = createRef();
  const render = projectId => act(async () => root.render(h(AudioPlayerProvider, { projectId, ref },
    ...['a', 'b'].map(id => h(AudioTrackCard, { asset: { id, mime: 'audio/mpeg', duration_seconds: 1.2 } })), h(MiniAudioPlayer))));
  await render('first');
  const audio = document.querySelector('audio');
  assert.equal(document.querySelectorAll('audio').length, 1);
  assert.equal(audio.preload, 'none');
  assert.equal(audio.hasAttribute('src'), false);
  const cards = [...document.querySelectorAll('section[aria-label="音频"]')];
  assert.equal(cards.length, 2);
  for (const card of cards) {
    const credit = card.querySelector('a[href="https://acemusic.ai"]');
    assert.equal(credit.textContent, 'Powered by ACE Music');
    assert.equal(credit.rel, 'noopener noreferrer');
    assert.equal(credit.target, '_blank');
    assert.equal(card.querySelector('input[type=range]').max, '1.2');
  }
  const calls = [];
  audio.play = async () => { calls.push('play'); audio.dispatchEvent(new window.Event('playing')); };
  audio.pause = () => calls.push('pause');
  audio.load = () => calls.push('release');
  const click = id => act(async () => document.querySelector('[aria-label="播放 ' + id + '"]').click());
  await click('a');
  assert.ok(document.querySelector('[aria-label="音乐播放器"] a[href="https://acemusic.ai"]'));
  await act(async () => {
    Object.defineProperty(audio, 'duration', { configurable: true, value: 5.5 });
    audio.currentTime = 3;
    audio.dispatchEvent(new window.Event('loadedmetadata'));
  });
  const bar = cards[0].querySelector('input[type=range]');
  assert.equal(bar.max, '5.5');
  assert.equal(bar.value, '3');
  assert.deepEqual([...cards[0].querySelectorAll('[data-stacked="true"] span')].map(el => el.textContent), ['00:03', '00:05']);
  assert.ok(document.querySelector('[aria-label="音乐播放器"]').textContent.includes('00:03 / 00:05'));
  assert.equal(cards[1].querySelector('input[type=range]').max, '1.2');
  await click('b');
  assert.deepEqual(calls, ['play', 'pause', 'release', 'play']);
  assert.match(audio.src, /assets\/b\/download/);
  await act(async () => ref.current.remove(new Set(['b'])));
  assert.equal(audio.hasAttribute('src'), false);
  await click('a');
  const video = { pause() { calls.push('video'); } };
  await act(async () => ref.current.viewerPlaying(video));
  assert.equal(audio.hasAttribute('src'), false);
  await click('b');
  assert.ok(calls.includes('video'));
  await render('second');
  assert.equal(audio.hasAttribute('src'), false);
  assert.equal(document.querySelector('[aria-label="音乐播放器"]'), null);
  await click('a');
  await act(async () => root.render(null));
  assert.equal(audio.hasAttribute('src'), false);
  assert.deepEqual(calls.slice(-2), ['pause', 'release']);
});
