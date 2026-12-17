import { readFileSync, existsSync } from 'node:fs';

const files = ['src/lib/gpu-api.ts', 'src/components/GpuParamForm.tsx', 'src/App.tsx', 'src/styles.css', 'src/lib/music-params.ts', 'src/components/AudioTrackCard.tsx'];
for (const file of files) if (!existsSync(file)) throw new Error(`missing standalone GPU file: ${file}`);
const api = readFileSync('src/lib/gpu-api.ts', 'utf8');
for (const symbol of ['unwrapGpuResponse', 'createGpuJob', 'getGpuWorkflowSchema', 'Idempotency-Key', 'login', 'duration_seconds', 'sample_rate', 'channels', 'attribution']) {
  if (!api.includes(symbol)) throw new Error(`missing GPU contract symbol: ${symbol}`);
}
const app = readFileSync('src/App.tsx', 'utf8');
for (const marker of ['创作', '管理', '图片生成', '视频生成', '音乐生成', '任务', '作品', '工作流', '设置', 'navGroupLabel', 'navModalityItem', 'onCategoryChange', 'role="dialog"', 'AudioPlayerProvider', 'MiniAudioPlayer', 'sanitizeMusicReuseParams']) {
  if (!app.includes(marker)) throw new Error(`missing business UI marker: ${marker}`);
}
const stylesCss = readFileSync('src/styles.css', 'utf8');
const createCss = readFileSync('src/pages/CreatePage.module.css', 'utf8');
const playerCss = readFileSync('src/components/MiniAudioPlayer.module.css', 'utf8');
if (!stylesCss.includes('@media (min-width: 1024px)') || !stylesCss.includes('.workspaceNav .navModalityItem,') || !stylesCss.includes('.workspaceNav .navMobileCreate { display: none; }') || !stylesCss.includes('.workspaceNav .navModalityItem { display: flex; }')) {
  throw new Error('missing desktop 1024px sidebar modality rules in src/styles.css');
}
if (!createCss.includes('@media (min-width: 1024px)') || !createCss.includes('.mode { display: none; }') || !createCss.includes('.directionTitle')) {
  throw new Error('missing desktop 1024px mode-hiding / directionTitle rules in src/pages/CreatePage.module.css');
}
if (!playerCss.includes('--player-h:') || playerCss.includes('margin-bottom: var(--player-h)')) {
  throw new Error('MiniAudioPlayer CSS must expose --player-h without outer margin-bottom collapse');
}
for (const cssPath of ['src/styles.css', 'src/components/MiniAudioPlayer.module.css', 'src/gpu.module.css', 'src/pages/CreatePage.module.css', 'src/components/MusicCreatePanel.module.css', 'src/components/WorkflowGraphPreview.module.css']) {
  const css = readFileSync(cssPath, 'utf8');
  if (/max-width:\s*(1023|767)px\b/.test(css)) {
    throw new Error(`integer max-width boundary (1023px/767px) causes fractional DPR dead zone in ${cssPath}; use 1023.98px/767.98px`);
  }
}
for (const name of ['MusicCreatePanel', 'MiniAudioPlayer']) {
  const source = readFileSync('src/components/' + name + '.tsx', 'utf8');
  if (!source.includes('href="https://acemusic.ai" target="_blank" rel="noopener noreferrer"')) {
    throw new Error('Missing ACE Music attribution in ' + name);
  }
}
console.log('standalone GPU contract markers present');
