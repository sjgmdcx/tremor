import { readFileSync } from "node:fs";
import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const FONTS = ["roboto-flex", "roboto-mono"];

/** The fonts' licence asks for its text to go with them. The list of licences covers code only. */
const fontLicences = {
  name: "font-licences",
  generateBundle(this: { emitFile: (file: object) => void }) {
    const texts = FONTS.map((font) =>
      readFileSync(`node_modules/@fontsource-variable/${font}/LICENSE`, "utf8"),
    );
    this.emitFile({
      type: "asset",
      fileName: "assets/font-licences.txt",
      source: texts.join("\n\n"),
    });
  },
};

export default defineConfig({
  // Relative, so the page works behind any path a port-forward or proxy gives it.
  base: "./",
  plugins: [react(), fontLicences],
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
