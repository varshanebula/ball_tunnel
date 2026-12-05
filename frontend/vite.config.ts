import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// Production: `npm run build`, then the backend serves dist/ on port 7000.
// Development: `npm run dev` on port 7001 proxies /api and /ws to the backend on 7000.
export default defineConfig({
  plugins: [react()],
  server: {
    host: true,
    port: 7001,
    strictPort: true,
    proxy: {
      "/api": "http://127.0.0.1:7000",
      "/ws": { target: "ws://127.0.0.1:7000", ws: true },
    },
  },
  build: { outDir: "dist", emptyOutDir: true, chunkSizeWarningLimit: 1000 },
  test: { environment: "node" },
});
