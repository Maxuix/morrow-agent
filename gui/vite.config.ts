/// <reference types="vitest/config" />
import { fileURLToPath } from 'node:url'
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'
import { chunkStringDedupePlugin } from './src/chunkStringDedupe'
import { cssTokenShortenPlugin } from './src/cssTokenShorten'
import { vendorChunk } from './src/vendorChunk'

const apiProxyTarget = process.env.MORROW_API_PROXY ?? 'http://127.0.0.1:8787'
const boundJsxRuntimePath = fileURLToPath(new URL('./src/boundJsxRuntime.js', import.meta.url))

// Keep defineConfig so Vite (including proxy.test.ts) and Vitest evaluate command/mode normally.
export default defineConfig(({ command }) => {
  const isBuild = command === 'build'

  return {
    base: './',
    plugins: [
      react(),
      tailwindcss(),
      ...(isBuild ? [chunkStringDedupePlugin(), cssTokenShortenPlugin()] : []),
    ],
    // Only redirect JSX in production builds: react/jsx-runtime is CommonJS, so routing
    // automatic JSX through a local ESM facade lets Rollup/Terser mangle jsx/jsxs/Fragment
    // bindings to save bundle size, while dev and vitest keep React's official JSX runtime.
    ...(isBuild
      ? {
          resolve: {
            alias: {
              'bound-runtime/jsx-runtime': boundJsxRuntimePath,
            },
          },
        }
      : {}),
    esbuild: {
      charset: 'utf8',
      ...(isBuild ? { jsxImportSource: 'bound-runtime' } : {}),
    },
    build: {
      outDir: '../src/morrow/gui_static',
      emptyOutDir: true,
      sourcemap: false,
      minify: 'terser',
      terserOptions: {
        ecma: 2020,
        compress: {
          passes: 3,
        },
        maxWorkers: 3,
      },
      cssMinify: 'lightningcss',
      // Let the browser fetch each font's Unicode subset on demand.
      assetsInlineLimit: path => path.endsWith('.woff2') ? false : undefined,
      chunkSizeWarningLimit: 500,
      rollupOptions: {
        output: {
          manualChunks(id) {
            return vendorChunk(id)
          },
        },
      },
    },
    server: {
      host: '127.0.0.1',
      port: 5173,
      proxy: {
        '/v1': {
          target: apiProxyTarget,
          ws: true,
          // Core 校验 Host 端口必须等于监听端口；不改写 Host 会被 403 拒绝。
          changeOrigin: true,
          // GUI 模式的 Core 还要求 Origin/Referer 与 Host 同源；把两者一并改写
          // 成目标地址，浏览器侧仍保持 5173 同源，服务端同源检查不受影响。
          configure: (proxy) => {
            const rewrite = (proxyReq: { setHeader: (name: string, value: string) => void }) => {
              const target = new URL(apiProxyTarget)
              proxyReq.setHeader('origin', target.origin)
              proxyReq.setHeader('referer', `${target.origin}/`)
            }
            proxy.on('proxyReq', rewrite)
            proxy.on('proxyReqWs', rewrite)
          },
        },
      },
    },
    test: {
      environment: 'node',
      include: ['src/**/*.test.{ts,tsx}'],
      setupFiles: ['./vitest.setup.ts'],
    },
  }
})
