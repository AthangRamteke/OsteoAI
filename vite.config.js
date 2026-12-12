import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  server: {
    // Listen on IPv4 loopback so both http://localhost:5173 and
    // http://127.0.0.1:5173 work in Chrome. Stays local-only (not on the LAN).
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
  },
})
