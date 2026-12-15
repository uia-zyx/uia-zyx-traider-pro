import { fileURLToPath, URL } from 'node:url'
import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import tailwindcss from '@tailwindcss/vite'

// VITE_API_TARGET / VITE_OUT_DIR take priority over .env files so that the
// Docker dev/release services can retarget without touching the repo.
export default defineConfig(({ mode }) => {
  const apiTarget = process.env.VITE_API_TARGET || 'http://127.0.0.1:8000'
  const outDir = process.env.VITE_OUT_DIR || 'dist'
  return {
    plugins: [vue(), tailwindcss()],
    resolve: {
      alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
    },
    build: {
      outDir,
      emptyOutDir: true,
      sourcemap: mode !== 'production',
      chunkSizeWarningLimit: 900,
      rollupOptions: {
        output: {
          manualChunks: {
            vendor: ['vue', 'vue-router', 'pinia'],
            prime: ['primevue'],
            charts: ['echarts', 'lightweight-charts'],
          },
        },
      },
    },
    server: {
      host: '127.0.0.1',
      port: 5173,
      strictPort: true,
      proxy: {
        '/api': { target: apiTarget, changeOrigin: false },
        '/health': { target: apiTarget, changeOrigin: false },
        '/ready': { target: apiTarget, changeOrigin: false },
      },
    },
    test: {
      environment: 'jsdom',
      globals: true,
      include: ['src/**/*.spec.ts'],
    },
  }
})
