import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { resolve } from 'path'

export default defineConfig({
  plugins: [vue()],
  base: '/',
  build: {
    outDir: resolve(__dirname, '../kb_cli/web/static'),
    emptyOutDir: true,
    chunkSizeWarningLimit: 2500,
    rollupOptions: {
      output: {
        manualChunks: {
          'monaco-editor': ['monaco-editor'],
          'naive-ui': ['naive-ui'],
          'mermaid': ['mermaid'],
        },
      },
    },
  },
  server: {
    host: '127.0.0.1',
    headers: {
      'Cross-Origin-Opener-Policy': 'same-origin',
      'Cross-Origin-Embedder-Policy': 'credentialless',
    },
    proxy: {
      '/api': `http://127.0.0.1:${process.env.KB_CLI_WEB_PORT || '8765'}`,
    },
  },
  // The force-layout worker is constructed as a module worker.
  worker: {
    format: 'es',
  },
})
