import { Link, useLocation } from "react-router"

export function NotFound({ message = "找不到这个页面", correctPath }: { message?: string; correctPath?: string }) {
  const { state } = useLocation()
  return <main className="route-not-found">
    <section>
      <p>404</p>
      <h1>{message}</h1>
      {correctPath && <p>你是否要访问：<Link to={correctPath} state={state}>{correctPath}</Link></p>}
      <Link to="/">返回首页</Link>
    </section>
  </main>
}
