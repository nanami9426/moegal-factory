import { Link } from "react-router"

export function NotFound({ message = "找不到这个页面", correctPath }: { message?: string; correctPath?: string }) {
  return <main className="route-not-found">
    <section>
      <p>404</p>
      <h1>{message}</h1>
      {correctPath && <p>点击正确的地址打开聊天：<Link to={correctPath}>{correctPath}</Link></p>}
      <Link to="/">返回首页</Link>
    </section>
  </main>
}
