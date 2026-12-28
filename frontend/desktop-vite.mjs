// 由桌面宿主直接运行 Node，避免 npm / cmd 中间进程。只在实际监听成功后通知宿主。
import { createServer } from "vite"

const server = await createServer({
  clearScreen: false,
  logLevel: "warn",
  server: { host: "127.0.0.1", port: 5173, strictPort: true, open: false },
})
await server.listen()
process.stdout.write(JSON.stringify({ event: "ready", instance: "vite" }) + "\n")
async function stop() {
  process.stdin.removeAllListeners("end")
  process.stdin.destroy()
  await server.close()
  process.exit(0)
}
process.stdin.once("data", stop)
process.stdin.once("end", stop)
process.stdin.resume()
