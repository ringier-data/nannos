import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';

// Unit tests for the node-side build tooling (vite-plugins/) and for the app's pure logic
// (`src/**/*.test.ts`: no DOM, no React). Deliberately NOT derived from vite.config.ts: the
// app's React/Tailwind plugins and the SDK source aliases are irrelevant here.
export default defineConfig({
  resolve: { alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) } },
  test: {
    environment: 'node',
    include: ['vite-plugins/**/*.test.ts', 'src/**/*.test.ts'],
  },
});
