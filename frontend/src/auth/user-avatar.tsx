import { useState, type ReactElement } from "react"
import { DEFAULT_AVATAR_URL, useAccount } from "./session"

interface AvatarProps {
  size: number
  alt: string
  className?: string
}

export function UserAvatar({ size, alt, className }: AvatarProps): ReactElement {
  const { user } = useAccount()
  const version = user.avatar_version
  const [failed, setFailed] = useState<string | null>(null)
  const src = version && version !== failed ? "/auth/avatar?v=" + encodeURIComponent(version) : DEFAULT_AVATAR_URL

  return <img key={src} className={className} src={src} width={size} height={size} alt={alt}
    onError={() => { if (version) setFailed(version) }} />
}
