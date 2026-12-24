const officeFormats = ["docx", "xlsx", "pptx", "odt", "ods", "odp", "rtf", "csv"] as const
export type OfficeFormat = typeof officeFormats[number]
export type OfficePreviewResult = { html: string } | { failed: true }

export function fileSize(bytes: number): string {
  if (bytes < 1024) return bytes + " B"
  if (bytes >= 1024 ** 3) return (bytes / 1024 ** 3).toFixed(2) + " GiB"
  return bytes < 1024 ** 2 ? Math.ceil(bytes / 1024) + " KiB" : (bytes / 1024 ** 2).toFixed(1) + " MiB"
}

const textFormats = new Set(
  "txt md markdown log json jsonl xml html htm css js jsx ts tsx py toml ini cfg yaml yml sh sql c h cpp hpp java rs go tsv".split(" "),
)
const mediaTypes: Record<string, string> = {
  pdf: "application/pdf", png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg",
  gif: "image/gif", webp: "image/webp", bmp: "image/bmp", avif: "image/avif", svg: "image/svg+xml",
  mp3: "audio/mpeg", wav: "audio/wav", ogg: "audio/ogg", flac: "audio/flac", m4a: "audio/mp4",
  mp4: "video/mp4", webm: "video/webm", mov: "video/quicktime", ogv: "video/ogg",
}

type PreviewFormat =
  | { kind: "office"; extension: OfficeFormat }
  | { kind: "pdf" | "image" | "audio" | "video"; mime: string }
  | { kind: "text" | "unsupported" }

export function usesImagePreview(file: { name: string; media_type?: string | null }): boolean {
  return /\.(?:jpe?g|png|gif|webp)$/i.test(file.name) ||
    /^image\/(jpeg|png|gif|webp)$/i.test(file.media_type ?? "")
}

export function previewFormat(name: string): PreviewFormat {
  const extension = name.includes(".") ? name.split(".").pop()!.toLowerCase() : ""
  const office = officeFormats.find(format => format === extension)
  if (office) return { kind: "office", extension: office }
  if (textFormats.has(extension)) return { kind: "text" }
  if (!Object.hasOwn(mediaTypes, extension)) return { kind: "unsupported" }
  const mime = mediaTypes[extension]
  if (extension === "pdf") return { kind: "pdf", mime }
  if (mime.startsWith("audio/")) return { kind: "audio", mime }
  if (mime.startsWith("video/")) return { kind: "video", mime }
  return { kind: "image", mime }
}
