/** 导出下载工具：文本（Markdown/参考文献）与 ECharts PNG */

function triggerDownload(filename: string, url: string): void {
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  // 延后回收，避免个别浏览器读取竞态
  setTimeout(() => URL.revokeObjectURL(url), 10_000)
}

export function downloadText(filename: string, text: string): void {
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' })
  triggerDownload(filename, URL.createObjectURL(blob))
}

export function downloadDataUrl(filename: string, dataUrl: string): void {
  // data: URL 直接下载在部分浏览器被拦；转 Blob 下载最稳
  const comma = dataUrl.indexOf(',')
  const header = dataUrl.slice(0, comma)
  const mime = /data:([^;,]+)/.exec(header)?.[1] ?? 'application/octet-stream'
  const bin = atob(dataUrl.slice(comma + 1))
  const bytes = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i)
  triggerDownload(filename, URL.createObjectURL(new Blob([bytes], { type: mime })))
}
