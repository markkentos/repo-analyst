import react from "@vitejs/plugin-react"
import { defineConfig } from "vitest/config"

const proxy = {
  "/api": {
    target: process.env.REPOMIND_PROXY || "http://127.0.0.1:8000",
    changeOrigin: false,
  },
}
export default defineConfig({
  plugins: [react()],
  build: { target: "es2022" },
  server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  preview: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  test: { include: ["src/**/*.test.ts"] },
})
