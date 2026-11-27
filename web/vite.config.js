import { readFileSync } from 'node:fs';
import { defineConfig } from 'vite';

const proxy = {
  '/api': 'http://127.0.0.1:8000',
};

const licenses = [
  'echarts/LICENSE', 'echarts/NOTICE', 'echarts/licenses/LICENSE-d3', 'zrender/LICENSE',
  'tslib/LICENSE.txt', 'tslib/CopyrightNotice.txt',
  '@fontsource-variable/bricolage-grotesque/LICENSE', '@fontsource-variable/geist/LICENSE',
];

export default defineConfig({
  server: { proxy },
  preview: { proxy },
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: { groups: [{ name: 'chart-renderer', test: /[\\/]node_modules[\\/]zrender[\\/]/ }] },
      },
    },
  },
  plugins: [{
    name: 'bundled-dependency-licenses',
    apply: 'build',
    generateBundle() {
      const source = licenses.map((name) => `${name}\n\n${readFileSync(new URL(`./node_modules/${name}`, import.meta.url), 'utf8').trimEnd()}`).join('\n\n');
      this.emitFile({ type: 'asset', fileName: 'assets/THIRD_PARTY_NOTICES.txt', source });
    },
  }],
});
