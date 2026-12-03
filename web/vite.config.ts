import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The dev server proxies the API (and its WebSockets) to `pegasus dashboard`,
// so the app is always talking to the real backend, never a mock.
const backend = process.env.PEGASUS_API ?? "http://127.0.0.1:8787";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    proxy: {
      "/api": { target: backend, changeOrigin: true, ws: true },
    },
  },
  build: { outDir: "dist", emptyOutDir: true, chunkSizeWarningLimit: 900 },
});
