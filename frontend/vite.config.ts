import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig({
  plugins: [vue()],
  optimizeDeps: {
    // Dependencies imported by DICOM workers are missed by Vite's initial scan.
    include: [
      'dicom-parser',
      'pako',
      '@cornerstonejs/codec-libjpeg-turbo-8bit/decodewasmjs',
      '@cornerstonejs/codec-charls/decodewasmjs',
      '@cornerstonejs/codec-openjpeg/decodewasmjs',
      '@cornerstonejs/codec-openjph/wasmjs',
      '@cornerstonejs/codec-libjxl/decodewasmjs',
      '@cornerstonejs/jpeg-lossless-decoder-js',
    ],
  },
  worker: { format: 'es' },
  server: {
    host: '0.0.0.0',
    port: 5180,
    strictPort: true,
    proxy: { '/api': { target: 'http://127.0.0.1:8200', changeOrigin: false } },
  },
  build: {
    rollupOptions: {
      output: { manualChunks: { 'element-plus': ['element-plus'], vue: ['vue', 'vue-router', 'pinia'] } },
    },
  },
})
