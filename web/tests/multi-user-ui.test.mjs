import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import test from 'node:test';

const webRoot = path.resolve(import.meta.dirname, '..');
const requireFromWeb = createRequire(path.join(webRoot, 'package.json'));
const { build } = requireFromWeb('esbuild');

async function loadSsrExports(sourceCode, entryName) {
  const result = await build({
    stdin: { contents: sourceCode, resolveDir: webRoot, sourcefile: entryName, loader: 'ts' },
    bundle: true,
    write: false,
    platform: 'node',
    format: 'cjs',
    jsx: 'automatic',
    define: { 'import.meta.env': '{}' },
    external: ['react', 'react-dom', 'react-dom/server', 'lucide-react'],
    plugins: [
      {
        name: 'css-module-stub',
        setup(b) {
          b.onLoad({ filter: /\.css$/ }, () => ({ contents: 'export default {};', loader: 'js' }));
        },
      },
    ],
    logLevel: 'silent',
  });
  const mod = { exports: {} };
  const fn = new Function('require', 'module', 'exports', result.outputFiles[0].text);
  fn(requireFromWeb, mod, mod.exports);
  return mod.exports;
}

test('App login UI requires both username and password and gpu-api exports multi-user endpoints', () => {
  const appSource = readFileSync(path.join(webRoot, 'src/App.tsx'), 'utf8');
  assert.match(appSource, /autoComplete="username"/);
  assert.match(appSource, /autoComplete="current-password"/);
  assert.match(appSource, /logoutSession/);
  assert.match(appSource, /stopOwnGpuCompute/);

  const apiSource = readFileSync(path.join(webRoot, 'src/lib/gpu-api.ts'), 'utf8');
  for (const symbol of [
    'getMe',
    'logoutSession',
    'changeOwnPassword',
    'listAdminUsers',
    'createAdminUser',
    'updateAdminUser',
    'resetAdminUserPassword',
    'deleteAdminUser',
    'getAdminComputeOverview',
    'stopOwnGpuCompute',
  ]) {
    assert.ok(apiSource.includes(`export const ${symbol}`) || apiSource.includes(`export async function ${symbol}`), `Missing gpu-api export ${symbol}`);
  }
});

test('SettingsPanel enforces super-admin vs regular-user role menus and read-only shared workflows', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { SettingsPanel, AccountSecurityPanel } = await loadSsrExports(
    `export { SettingsPanel } from './src/pages/SettingsPage.tsx';
     export { AccountSecurityPanel } from './src/components/AccountSecurityPanel.tsx';`,
    'multiuser-settings-ssr.ts',
  );
  const noop = () => {};
  const sharedWorkflow = {
    id: 'wf-1',
    workflow_key: 'shared-flux-t2i',
    workflow_version: '1.0.0',
    model_id: 'shared-flux',
    state: 'published',
    active: true,
  };
  const sharedAccount = {
    account_id: 'acct-1',
    alias: '共享算力账号 A',
    status: 'connected',
    enabled: true,
    allow_allocation: true,
    authorization: { colab: { connected: true }, drive: { connected: true } },
  };
  const baseProps = {
    settings: { real_enabled: true, offline_mode: false },
    workflows: [sharedWorkflow],
    error: '',
    accounts: [sharedAccount],
    usage: { estimated_units: 2.5, daily_limit: 10, active_runtimes: 0 },
    instances: [],
    onImport: noop,
    onValidate: noop,
    onPublish: noop,
    onRollback: noop,
    onLogout: noop,
  };

  // Super admin sees Google account management AND user management panel menu.
  const adminHtml = renderToStaticMarkup(React.createElement(SettingsPanel, {
    ...baseProps,
    currentUser: { id: 'owner', username: 'admin', display_name: '超级管理员', role: 'admin', is_super_admin: true },
    initialSection: 'users',
  }));
  assert.ok(adminHtml.includes('Google 账号设置'));
  assert.ok(adminHtml.includes('用户与算力分配'));
  assert.ok(adminHtml.includes('多用户算力池总览'));
  assert.ok(adminHtml.includes('新建用户'));

  // Regular user does NOT see Google account setup or user management, sees assigned accounts + security.
  const memberResourcesHtml = renderToStaticMarkup(React.createElement(SettingsPanel, {
    ...baseProps,
    currentUser: {
      id: 'user-alice',
      username: 'alice',
      display_name: 'Alice',
      role: 'user',
      is_super_admin: false,
      effective_limits: { allow_real_gpu: true, daily_units: 10, monthly_units: 100, max_job_units: 5, max_runtime_minutes: 15, max_concurrent_instances: 1 },
    },
    initialSection: 'accounts',
  }));
  assert.ok(!memberResourcesHtml.includes('Google 账号设置'));
  assert.ok(!memberResourcesHtml.includes('用户与算力分配'));
  assert.ok(memberResourcesHtml.includes('已分配的算力账号'));
  assert.ok(memberResourcesHtml.includes('共享算力账号 A'));
  assert.ok(memberResourcesHtml.includes('账户安全'));

  // Regular user workflows view is strictly read-only (no import wizard).
  const memberWfHtml = renderToStaticMarkup(React.createElement(SettingsPanel, {
    ...baseProps,
    currentUser: { id: 'user-alice', username: 'alice', display_name: 'Alice', role: 'user', is_super_admin: false },
    initialSection: 'workflows',
  }));
  assert.ok(memberWfHtml.includes('共享模型与工作流'));
  assert.ok(!memberWfHtml.includes('导入新工作流'));

  // Security panel renders profile, quotas, and password change form.
  const securityHtml = renderToStaticMarkup(React.createElement(AccountSecurityPanel, {
    currentUser: {
      id: 'user-alice',
      username: 'alice',
      display_name: 'Alice',
      role: 'user',
      is_super_admin: false,
      effective_limits: { allow_real_gpu: true, daily_units: 10, monthly_units: 100, max_job_units: 5, max_runtime_minutes: 15, max_concurrent_instances: 1 },
    },
  }));
  assert.ok(securityHtml.includes('alice'));
  assert.ok(securityHtml.includes('修改登录密码'));
  assert.ok(securityHtml.includes('1 台'));
});

test('ColabRuntimeBar hides admin-only OAuth controls for regular users', async () => {
  const React = requireFromWeb('react');
  const { renderToStaticMarkup } = requireFromWeb('react-dom/server');
  const { ColabRuntimeBar } = await loadSsrExports(
    `export { ColabRuntimeBar } from './src/components/ColabRuntimeBar.tsx';`,
    'multiuser-runtimebar-ssr.ts',
  );
  const noop = () => {};
  const html = renderToStaticMarkup(React.createElement(ColabRuntimeBar, {
    runtime: 'colab',
    onRuntimeChange: noop,
    settings: { real_enabled: true, offline_mode: false },
    usage: { daily_limit: 10 },
    accounts: [],
    onAccountsChange: noop,
    instances: [],
    runtimeChoice: { accountId: '', instanceId: '', lifecycle: 'smart', retainIdleMinutes: 15, queueMode: 'queue' },
    onRuntimeChoiceChange: noop,
    maxRuntime: 10,
    onMaxRuntimeChange: noop,
    runtimeCap: 30,
    runtimeError: '',
    activeJobsCount: 0,
    specs: [],
    specsNote: '',
    loadingCheck: false,
    onCheckGpu: noop,
    onRetainInstance: noop,
    onStopInstance: noop,
    onEmergencyStop: noop,
    onOpenCompute: noop,
    onOpenSettings: noop,
    isAdmin: false,
  }));
  assert.ok(html.includes('Colab 运行时状态'));
  assert.ok(!html.includes('连接 Google 账号'));
});
