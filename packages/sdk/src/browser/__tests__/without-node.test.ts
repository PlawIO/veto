import { builtinModules } from 'node:module';
import { expect, it, vi } from 'vitest';

it('loads where there are no Node modules', async () => {
  for (const name of builtinModules) {
    vi.doMock(`node:${name}`, () => {
      throw new Error(`A browser has no node:${name}.`);
    });
  }

  await expect(import('../index.js')).resolves.toHaveProperty('Veto');
});
