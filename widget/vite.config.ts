import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// T-50 W1：挂件独立工程（不与 frontend/ 混）。base:'./' 让打包后 file:// 能加载资源。
export default defineConfig({
  plugins: [react()],
  base: './',
  server: { host: '127.0.0.1', port: 5173, strictPort: true },
  build: { outDir: 'dist', emptyOutDir: true, target: 'chrome130' },
})
