// Member text -> sanitized HTML (plain Markdown; group messages carry no file:// previews or math).

import { Marked } from 'marked'
import DOMPurify from 'dompurify'

const marked = new Marked({ gfm: true, breaks: true })
const cache = new Map<string, string>()

export function renderMd(src: string, streaming = false): string {
  // Close an unterminated code fence while streaming so the partial block renders as code.
  if (streaming && (src.match(/^```/gm) || []).length % 2 === 1) src += '\n```'
  const hit = cache.get(src)
  if (hit !== undefined) return hit
  const html = DOMPurify.sanitize(marked.parse(src, { async: false }) as string)
  if (!streaming) { if (cache.size > 300) cache.clear(); cache.set(src, html) }
  return html
}
