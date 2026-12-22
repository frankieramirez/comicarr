import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import { lingui } from '@lingui/vite-plugin'
import { rm } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const apiProxyTarget = process.env.VITE_API_PROXY_TARGET || 'http://localhost:8090'

// public/ is copied as is, so the mock cover worker has to be taken back out.
const dropMockWorker: Plugin = {
  name: 'comicarr-drop-mock-worker',
  apply: 'build',
  closeBundle: () => rm(path.join(__dirname, 'dist/mock-sw.js'), { force: true }),
}

// https://vite.dev/config/
export default defineConfig({
  // Lingui compiles .po catalogs on import and expands its macros natively,
  // so no Babel pass is added to the build.
  plugins: [react(), lingui({ macroTransform: true }), dropMockWorker],
  resolve: {
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
  server: {
    proxy: {
      '/api': {
        target: apiProxyTarget,
        changeOrigin: true,
      },
      '/auth': {
        target: apiProxyTarget,
        changeOrigin: true,
      },
    },
  },
})
