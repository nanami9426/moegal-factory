import { fileURLToPath, URL } from "node:url"
import tailwindcss from "@tailwindcss/vite"
import react from "@vitejs/plugin-react"
import { defineConfig } from "vite"

const backend = "http://127.0.0.1:5000"
const proxy = { "/chat": backend, "/models": backend, "/sessions": backend }

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // Keep the first message on the same prebundled React instance as the composer.
  optimizeDeps: { include: ["@base-ui/react/tooltip"] },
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
