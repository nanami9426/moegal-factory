import { fileURLToPath, URL } from "node:url"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { defineConfig } from "vite"

import { apiProxy } from "./proxy.ts"

const proxy = apiProxy("http://127.0.0.1:5000")

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // Keep the first message on the same prebundled React instance as the composer.
  optimizeDeps: {
    include: ["@base-ui/react/tooltip", "@base-ui/react/popover"],
    // 解析库已是独立浏览器包，首次打开文档时无需重新预构建并刷新聊天页面。
    exclude: ["officeparser/slim"],
  },
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [{ name: "html-parser", test: /node_modules[\\/](?:parse5|entities)[\\/]/ }],
        },
      },
    },
  },
  server: { host: "127.0.0.1", port: 5173, strictPort: true, proxy },
  preview: { host: "127.0.0.1", proxy },
})
