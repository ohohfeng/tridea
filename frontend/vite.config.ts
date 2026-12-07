import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    // Windows 默认绑 [::1]（IPv6 回环），127.0.0.1 直连会 ECONNREFUSED——显式钉 IPv4
    host: '127.0.0.1',
    port: 3001,
    strictPort: true,
    proxy: {
      '/api': {
        // T-49b：默认仍是 dev 后端 8010（行为不变）；验收时可用 VITE_API_TARGET
        // 指向**隔离实例**（独立端口 + TRIDEA_DB_PATH 临时库），免得 UI 验收写真库。
        // 用法：VITE_API_TARGET=http://127.0.0.1:8024 npm run dev
        target: process.env.VITE_API_TARGET || 'http://localhost:8010',
        changeOrigin: true,
      },
    },
  },
  build: {
    outDir: 'dist',
  },
  clearScreen: false,
})
