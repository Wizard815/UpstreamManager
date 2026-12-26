/// <reference types="vitest/config" />
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// The built app is committed to the Python package, so neither the install nor the Docker image needs Node.
// Flask serves index.html at /inventory and sets <base> to <prefix>/static/repos-app/, so assets stay relative.
export default defineConfig({
  plugins: [react()],
  base: "./",
  build: {
    outDir: "../src/upstream_upkeep/static/repos-app",
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    // `npm run dev` against a running app (the sandbox: uv run python scripts/forge_sandbox.py serve)
    proxy: { "/api": process.env.UPSTREAM_DEV_API || "http://127.0.0.1:5077" },
  },
  test: { environment: "jsdom", globals: true },
});
