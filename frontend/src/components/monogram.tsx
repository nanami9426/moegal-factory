export function Monogram({ size }: { size: "brand" | "hero" | "avatar" }) {
  return <img className={`monogram monogram--${size}`} src="/moegal-mark.svg" alt="" width="128" height="128" />
}
