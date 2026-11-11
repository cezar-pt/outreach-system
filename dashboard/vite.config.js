import { createHash } from 'node:crypto';
import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const here = fileURLToPath(new URL('.', import.meta.url));
// Same rule as release/build_release.py: these sources decide whether dist/ is current.
const SOURCES = ['index.html', 'package.json', 'package-lock.json', 'postcss.config.cjs', 'tailwind.config.js',
  'vite.config.js', 'src'];

function files(path) {
  if (statSync(path).isDirectory()) return readdirSync(path).flatMap((name) => files(join(path, name)));
  return [path];
}

function sourceDigest() {
  const lines = SOURCES.flatMap((name) => files(join(here, name)))
    .map((path) => relative(here, path).split(sep).join('/'))
    .sort()
    .map((rel) => {
      const text = readFileSync(join(here, rel)).toString('utf8').replace(/\r\n/g, '\n');
      return `${rel}\0${createHash('sha256').update(text, 'utf8').digest('hex')}\n`;
    });
  return createHash('sha256').update(lines.join(''), 'utf8').digest('hex');
}

function buildInfo() {
  return {
    name: 'outreach-build-info',
    generateBundle() {
      this.emitFile({
        type: 'asset',
        fileName: 'build-info.json',
        source: JSON.stringify({ version: 1, source_sha256: sourceDigest() }, null, 2) + '\n',
      });
    },
  };
}

export default defineConfig({
  plugins: [react(), buildInfo()],
  // Served only by the Python dashboard (same origin, strict CSP): no dev proxy that would weaken its Origin check.
  build: { outDir: 'dist', emptyOutDir: true, sourcemap: false, assetsInlineLimit: 0 },
});
