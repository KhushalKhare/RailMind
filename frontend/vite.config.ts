/// <reference types="vitest/config" />
import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

// The API key is read on the Node side only (RAILMIND_API_KEY, never VITE_-prefixed), so it is
// never part of the browser bundle. The dev proxy adds it to every /api request.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const apiKey = process.env.RAILMIND_API_KEY ?? env.RAILMIND_API_KEY ?? "";
  const target = process.env.RAILMIND_API_TARGET ?? "http://127.0.0.1:8000";
  return {
    plugins: [react()],
    server: {
      host: "127.0.0.1",
      port: 5173,
      strictPort: true,
      proxy: {
        "/api": {
          target,
          changeOrigin: true,
          // Added server-side; overrides any X-API-Key a browser might send.
          headers: apiKey ? { "X-API-Key": apiKey } : {},
        },
      },
    },
    test: {
      environment: "jsdom",
      globals: true,
      setupFiles: ["./src/test/setup.ts"],
      css: false,
    },
  };
});
