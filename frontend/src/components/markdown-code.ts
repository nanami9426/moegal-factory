import type { Root as HtmlRoot } from "hast"
import type { Root as MarkdownRoot } from "mdast"
import { visit } from "unist-util-visit"
import type { VFile } from "vfile"

declare module "hast" {
  interface ElementData {
    clipboardText?: string
  }
}

declare module "vfile" {
  interface DataMap {
    fencedCode: globalThis.Map<number, string>
  }
}

// Markdown code nodes preserve indentation and blank lines, but omit the last line ending.
export function rememberFencedCode() {
  return (tree: MarkdownRoot, file: VFile) => {
    const source = file.toString()
    const blocks = new Map<number, string>()
    visit(tree, "code", node => {
      const start = node.position?.start.offset
      const end = node.position?.end.offset
      if (start === undefined || end === undefined) return
      const raw = source.slice(start, end)
      if (!/^(`{3,}|~{3,})/.test(raw)) return
      const lineCount = node.value.split(/\r\n|[\r\n]/).length
      const breaks = raw.match(/\r\n|[\r\n]/g) ?? []
      // The first break ends the opening fence. An enclosing quote can also end the block early.
      const trailing = breaks[lineCount] ?? (node.value && source.slice(end, end + 2).match(/^(?:\r\n|[\r\n])/)?.[0])
      blocks.set(start, node.value + (trailing ?? ""))
    })
    file.data.fencedCode = blocks
  }
}

// Keep clipboard text on the syntax tree, outside the rendered HTML and syntax highlighting.
export function attachFencedCode() {
  return (tree: HtmlRoot, file: VFile) => {
    visit(tree, "element", node => {
      if (node.tagName !== "pre" || node.position?.start.offset === undefined) return
      const text = file.data.fencedCode?.get(node.position.start.offset)
      if (text !== undefined) node.data = { ...node.data, clipboardText: text }
    })
  }
}
