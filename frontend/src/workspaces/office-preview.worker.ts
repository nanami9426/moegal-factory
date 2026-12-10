import { OfficeParser } from "officeparser/slim"
import type { OfficeFormat, OfficePreviewResult } from "./preview-formats"

// 文档解包和转换可能耗时，关闭预览时可直接终止这个 worker。
self.onmessage = async (event: MessageEvent<{ file: Blob; extension: OfficeFormat }>) => {
  let result: OfficePreviewResult
  try {
    const ast = await OfficeParser.parseOffice(await event.data.file.arrayBuffer(), {
      fileType: event.data.extension,
      extractAttachments: true,
      allowRemoteAssets: false,
    })
    const { value } = await ast.to("html", {
      includeCharts: false,
      htmlConfig: { standalone: false, sheetLayout: "tables", gatedEmbeds: true },
    })
    result = { html: value }
  } catch {
    result = { failed: true }
  }
  self.postMessage(result)
}
