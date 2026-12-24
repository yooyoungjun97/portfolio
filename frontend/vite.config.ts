import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

// 프론트는 우리 백엔드만 본다 (업비트 직접 호출 금지)
export default defineConfig(({ mode }) => ({
  plugins: [react()],
  server: {
    // 이 컴퓨터의 이름은 저장소에 올리지 않고 .env.local의 ALLOWED_HOSTS에 둔다
    allowedHosts: loadEnv(mode, import.meta.dirname, 'ALLOWED_HOSTS').ALLOWED_HOSTS?.split(','),
    proxy: { '/api': 'http://127.0.0.1:8000' },
  },
}))
