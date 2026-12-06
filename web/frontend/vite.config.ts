import { defineConfig, version as viteVersion } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  base: '/admin/',
  plugins: [react()],
  define: { KEMO_VITE_VERSION: JSON.stringify(viteVersion) },
  build: { license: { fileName: 'assets/browser-licenses.json' } },
  server: {
    port: 5173,
    proxy: {
      '/admin/api': 'http://127.0.0.1:7531',
    },
  },
})
