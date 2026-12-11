import { DEFAULT_AVATAR_URL, useAccount } from "./session"
import "./profile.css"

export function ProfilePage() {
  const { user } = useAccount()

  return (
    <main className="profile-main" aria-labelledby="profile-heading">
      <section className="profile-content">
        <h1 id="profile-heading">基本信息</h1>
        <dl className="profile-fields">
          <div className="profile-field">
            <dt>头像</dt>
            <dd><img className="profile-avatar" src={DEFAULT_AVATAR_URL} width={60} height={60} alt="用户头像" /></dd>
          </div>
          <div className="profile-field">
            <dt>用户名</dt>
            <dd className="profile-username">{user.username}</dd>
          </div>
        </dl>
      </section>
    </main>
  )
}
