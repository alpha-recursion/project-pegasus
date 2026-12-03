import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// `base: "./"` so the built bundle works wherever FastAPI mounts it.
// The dev server proxies /api to the backend, which keeps the frontend's own
// code free of environment switches: it always fetches a relative path.
export default defineConfig({
  plugins: [react()],
  base: "/",
  build: { outDir: "dist", emptyOutDir: true },
  server: {
    port: 5173,
    proxy: {
      "/api": { target: "http://127.0.0.1:8787", ws: true, changeOrigin: true },
    },
  },
});
