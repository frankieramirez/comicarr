import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import { lingui } from '@lingui/vite-plugin'
import { readdir, readFile, rm, writeFile } from 'node:fs/promises'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { brotliCompress, gzip } from 'node:zlib'

const __dirname = path.dirname(fileURLToPath(import.meta.url))
const apiProxyTarget = process.env.VITE_API_PROXY_TARGET || 'http://localhost:8090'

// public/ is copied as is, so the mock cover worker has to be taken back out.
// The server then picks a .br or .gz copy by Accept-Encoding (comicarr/app/main.py).
const finishDist: Plugin = {
  name: 'comicarr-finish-dist',
  apply: 'build',
  writeBundle: async ({ dir }) => {
    await rm(path.join(dir!, 'mock-sw.js'), { force: true })
    // Only assets/, where a changed file gets a new name: a leftover copy from
    // an older build can never belong to a newer index.html.
    const assets = path.join(dir!, 'assets')
    const files = await readdir(assets)
    await Promise.all(
      files
        .filter((file) => /\.(js|css)$/.test(file))
        .map(async (file) => {
          const target = path.join(assets, file)
          const source = await readFile(target)
          if (source.length < 1000) return
          await writeFile(`${target}.br`, await promisify(brotliCompress)(source))
          await writeFile(`${target}.gz`, await promisify(gzip)(source, { level: 9 }))
        }),
    )
  },
}

// https://vite.dev/config/
export default defineConfig({
  // Lingui compiles .po catalogs on import and expands its macros natively,
  // so no Babel pass is added to the build.
  plugins: [react(), lingui({ macroTransform: true }), finishDist],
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
