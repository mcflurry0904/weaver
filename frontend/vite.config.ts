import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8790",
        changeOrigin: false,
        timeout: 0,
        proxyTimeout: 0,
      },
      "/health": "http://127.0.0.1:8790",
    },
  },
  build: {
    outDir: "dist",
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (/node_modules\/(react|react-dom|scheduler)\//.test(id))
            return "react";
          if (
            /node_modules\/(rc-|@rc-component|@ant-design|dayjs|classnames)/.test(
              id,
            )
          )
            return "controls";
        },
      },
    },
  },
});
