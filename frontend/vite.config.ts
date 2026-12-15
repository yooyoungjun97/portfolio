import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// 프론트는 우리 백엔드만 본다 (업비트 직접 호출 금지)
export default defineConfig({
  plugins: [react()],
  server: { proxy: { '/api': 'http://127.0.0.1:8000' } },
})
