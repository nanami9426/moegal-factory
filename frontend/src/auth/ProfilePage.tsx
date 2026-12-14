import { useAccount } from "./session"
import { AvatarEditor } from "./avatar-editor"
import "./profile.css"

export function ProfilePage() {
  const { user } = useAccount()

  return (
    <section>
      <h1 id="settings-heading">基本信息</h1>
      <dl className="profile-fields">
        <div className="profile-field">
          <dt>头像</dt>
          <dd><AvatarEditor /></dd>
        </div>
        <div className="profile-field">
          <dt>用户名</dt>
          <dd className="profile-username">{user.username}</dd>
        </div>
      </dl>
    </section>
  )
}
