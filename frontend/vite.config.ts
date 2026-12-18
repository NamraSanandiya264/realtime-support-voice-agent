import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    port: 5173,
    proxy: {
      "/start": {
        target: "http://localhost:7860",
        changeOrigin: true,
      },
      "/sessions": {
        target: "http://localhost:7860",
        changeOrigin: true,
      },
      "/api": {
        target: "http://localhost:7860",
        changeOrigin: true,
      },
      "/prebuilt": {
        target: "http://localhost:7860",
        changeOrigin: true,
      },
      "/ws": {
        target: "ws://localhost:7860",
        ws: true,
        changeOrigin: true,
      },
    },
  },
});
