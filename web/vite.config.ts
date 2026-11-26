import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': {
        target: process.env.VITE_API_PROXY_TARGET || 'http://127.0.0.1:8000',
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/api/, ''),
        configure: (proxy) => {
          proxy.on('proxyRes', (proxyResponse, request) => {
            const requestPath = (request.url || '').split('?')[0]
            const isBrowserSessionEndpoint =
              requestPath === '/api/auth/session' || requestPath === '/auth/session'
            if (isBrowserSessionEndpoint && proxyResponse.statusCode === 401) {
              // The React login form handles this JSON 401 itself. Forwarding
              // Basic's challenge makes Safari open a native auth dialog.
              delete proxyResponse.headers['www-authenticate']
            }
          })
        },
      },
    },
  },
})
