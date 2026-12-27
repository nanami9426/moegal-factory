import { spawn } from "node:child_process"
import { once } from "node:events"
import { createInterface } from "node:readline"
import { fileURLToPath } from "node:url"
import { test as base } from "@playwright/test"
import { createServer } from "vite"
import { apiProxy } from "../proxy"

export function liveTest(backend: "streaming_backend" | "dual_backend" | "local_backend") {
  return base.extend<{ live: { ui: string; api: string } }>({
    live: async ({ page }, use) => {
      const child = spawn("uv", ["run", "--locked", "python", "-u", "-m", "frontend.tests." + backend], {
        cwd: fileURLToPath(new URL("../../", import.meta.url)), stdio: ["pipe", "pipe", "inherit"],
        env: { ...process.env, PYDANTIC_AI_NO_BANNER: "1" },
      })
      const exited = once(child, "exit")
      const lines = createInterface({ input: child.stdout })
      let uiServer: Awaited<ReturnType<typeof createServer>> | undefined
      try {
        const api = await Promise.race([
          once(lines, "line").then(([line]) => String(line)),
          exited.then(([code]) => { throw new Error("Test API exited during startup: " + code) }),
        ])
        uiServer = await createServer({
          root: fileURLToPath(new URL("../", import.meta.url)), cacheDir: "node_modules/.vite-" + backend,
          logLevel: "error", server: { port: 0, hmr: false, proxy: apiProxy(api) },
        })
        await uiServer.listen()
        const ui = new URL(uiServer.resolvedUrls!.local[0]).origin
        await use({ ui, api })
      } finally {
        await page.close()
        await uiServer?.close()
        child.stdin.end()
        await exited
        lines.close()
      }
    },
  })
}
