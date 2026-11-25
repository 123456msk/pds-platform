import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import Components from 'unplugin-vue-components/vite'
import { ElementPlusResolver } from 'unplugin-vue-components/resolvers'
import ElementPlus from 'unplugin-element-plus/vite'
import { existsSync, readdirSync } from 'node:fs'
import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'

// Resolver-injected styles are absent from Vite's initial source scan.
const require = createRequire(import.meta.url)
const componentRoot = join(dirname(require.resolve('element-plus/package.json')), 'es/components')
const componentStyles = readdirSync(componentRoot).filter(name =>
  existsSync(join(componentRoot, name, 'style/css.mjs')),
).map(name => `element-plus/es/components/${name}/style/css`)

export default defineConfig({
  plugins: [
    vue(),
    Components({ resolvers: [ElementPlusResolver({ directives: true })], dts: false }),
    ElementPlus({}),
  ],
  optimizeDeps: {
    // Dependencies imported by DICOM workers are missed by Vite's initial scan.
    include: [
      'element-plus/es',
      ...componentStyles,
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
      output: { manualChunks: { vue: ['vue', 'vue-router', 'pinia'] } },
    },
  },
})
