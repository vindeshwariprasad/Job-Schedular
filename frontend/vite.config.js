// import { defineConfig } from 'vite'
// import react from '@vitejs/plugin-react'

// // https://vite.dev/config/
// export default defineConfig({
//   plugins: [react()],
// })

import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

// Where the dev server forwards API traffic (npm run dev). The app calls
// same-origin paths (/api/v1, /ws, /health), exactly as it does behind
// nginx in Docker, so no CORS setup is needed in development either.
const devApiTarget = process.env.VITE_DEV_API_TARGET || 'http://localhost:8000'

export default defineConfig({
  plugins: [
    react(),
    tailwindcss(),
  ],
  server: {
    proxy: {
      '/api': { target: devApiTarget, changeOrigin: true },
      '/ws': { target: devApiTarget.replace(/^http/, 'ws'), ws: true, changeOrigin: true },
      '/health': { target: devApiTarget, changeOrigin: true },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: './src/__tests__/setup.js',
    css: false,
    testTimeout: 10000,
    hookTimeout: 10000,
  },
})
