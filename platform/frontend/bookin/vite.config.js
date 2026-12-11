import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const BACKEND_URL = process.env.VITE_BACKEND_URL || 'http://127.0.0.1:10000'
const WS_BACKEND_URL = BACKEND_URL.replace(/^http/, 'ws')

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules')) {
            if (id.includes('react') || id.includes('scheduler')) {
              return 'react-vendor';
            }
            if (
              id.includes('katex') ||
              id.includes('remark') ||
              id.includes('rehype') ||
              id.includes('markdown') ||
              id.includes('unist') ||
              id.includes('hast') ||
              id.includes('micromark')
            ) {
              return 'markdown-vendor';
            }
            if (id.includes('framer-motion') || id.includes('lucide-react')) {
              return 'ui-vendor';
            }
            return 'vendor';
          }
        }
      }
    }
  },
  server: {
    proxy: {
      '/login': BACKEND_URL,
      '/register': BACKEND_URL,
      '/sessions': BACKEND_URL,
      '/delete_session': BACKEND_URL,
      '/reset_session': BACKEND_URL,
      '/ws': {
        target: WS_BACKEND_URL,
        ws: true
      },
      '/chat': BACKEND_URL,
      '/history': BACKEND_URL,
      '/models': BACKEND_URL,
      '/init-session': BACKEND_URL,
      '/available-models': BACKEND_URL,
      '/set-model': BACKEND_URL,
      '/set-thinking-level': BACKEND_URL,
      '/search': BACKEND_URL,
      '/plugins': BACKEND_URL,
      '/logs': BACKEND_URL,
      '/log-message': BACKEND_URL,
      '/update-file': BACKEND_URL,
      '/file': BACKEND_URL,
      '/files': BACKEND_URL,
      '/delete-item': BACKEND_URL,
      '/rename-item': BACKEND_URL,
      '/config-parameters': BACKEND_URL,
      '/run-simulation': BACKEND_URL,
      '/run-stats': BACKEND_URL,
      '/health': BACKEND_URL,
      '/api': BACKEND_URL,
    }
  }
})

