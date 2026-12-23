import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

export default defineConfig({
  // Relative, so the page works behind any path a port-forward or proxy gives it.
  base: "./",
  plugins: [react()],
  build: {
    // The Python server serves this folder and nothing else. It is built, not committed.
    outDir: "../../src/tremor/console/static",
    emptyOutDir: true,
    // The policy the server sends has no data: sources.
    assetsInlineLimit: 0,
    chunkSizeWarningLimit: 700,
    license: { fileName: "assets/licenses.md" },
  },
  server: { proxy: { "/api": "http://localhost:8765" } },
  test: { environment: "jsdom", environmentOptions: { jsdom: { url: "http://localhost/" } } },
});
