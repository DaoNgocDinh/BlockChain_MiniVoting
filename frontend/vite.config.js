import { fileURLToPath } from 'node:url'
import { env } from 'node:process'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Regression clusters bind ephemeral loopback ports. Never proxy an arbitrary URL.
const ports = (env.MINIVOTING_W4_PORTS ?? '8001,8002,8003,8004').split(',').map(Number)
if (ports.length !== 4 || new Set(ports).size !== 4 ||
    ports.some(port => !Number.isInteger(port) || port < 1 || port > 65535)) {
  throw new Error('Expected four distinct validator ports')
}

export default defineConfig({
  plugins: [react()],
  server: {
    strictPort: true,
    fs: {
      allow: [
        fileURLToPath(new URL('.', import.meta.url)),
        fileURLToPath(new URL('../docs/fixtures/wire-v1.json', import.meta.url)),
      ],
    },
    proxy: Object.fromEntries([1, 2, 3, 4].map((number) => [
      `/api/node${number}`,
      {
        target: `http://127.0.0.1:${ports[number - 1]}`,
        configure(proxy) {
          proxy.on('error', (_error, _request, response) => {
            if (response?.writeHead && !response.headersSent && !response.writableEnded) {
              response.writeHead(502, { 'Content-Type': 'application/json' })
              response.end(JSON.stringify({ detail: { code: 'OFFLINE' } }))
            }
          })
        },
        rewrite: (path) => path.replace(`/api/node${number}`, ''),
      },
    ])),
  },
})
