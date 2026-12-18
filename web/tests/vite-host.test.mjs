import assert from 'node:assert/strict';
import { test } from 'node:test';
import { resolveConfig } from 'vite';

test('Vite defaults to loopback and respects an explicit host', async () => {
  const defaults = await resolveConfig({ envFile: false }, 'serve');
  assert.equal(defaults.server.host, '127.0.0.1');

  const explicit = await resolveConfig({ envFile: false, server: { host: '127.0.0.2' } }, 'serve');
  assert.equal(explicit.server.host, '127.0.0.2');
});
