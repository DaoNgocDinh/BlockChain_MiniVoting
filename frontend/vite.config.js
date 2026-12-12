import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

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
        target: `http://127.0.0.1:${8000 + number}`,
        rewrite: (path) => path.replace(`/api/node${number}`, ''),
      },
    ])),
  },
})
