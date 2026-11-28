import { defineConfig } from 'vite'
import preact from '@preact/preset-vite'

const backend = process.env.SONNENWERK_BACKEND || 'http://localhost:8080'

export default defineConfig({
  plugins: [preact()],
  build: { outDir: '../sonnenwerk/static', emptyOutDir: true, chunkSizeWarningLimit: 1500 },
  server: { proxy: { '/api': backend, '/health': backend, '/auth': backend } },
})
