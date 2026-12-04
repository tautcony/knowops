import MarkdownIt from 'markdown-it'
import hljs from 'highlight.js'
import DOMPurify from 'dompurify'

export function createSafeMarkdownRenderer(docId?: string): MarkdownIt {
  const md: MarkdownIt = new MarkdownIt({
    html: true,
    linkify: true,
    typographer: false,
    highlight(str: string, lang: string): string {
      if (lang === 'mermaid') {
        const escaped = str
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
        return `<pre class="mermaid">${escaped}</pre>`
      }
      if (lang && hljs.getLanguage(lang)) {
        try {
          return `<pre class="hljs"><code>${hljs.highlight(str, { language: lang, ignoreIllegals: true }).value}</code></pre>`
        } catch {
          // ignore
        }
      }
      return `<pre class="hljs"><code>${md.utils.escapeHtml(str)}</code></pre>`
    },
  })

  // Prevent bare filenames with ccTLD extensions (e.g. cli.py, run.sh, README.md) from being auto-linked.
  md.linkify.set({ fuzzyLink: false, fuzzyEmail: false, fuzzyIP: false })

  if (docId) {
    const defaultImage = md.renderer.rules.image || ((tokens: any, idx: number, options: any, _env: any, self: any) => self.renderToken(tokens, idx, options))
    md.renderer.rules.image = (tokens: any, idx: number, options: any, env: any, self: any) => {
      const src = tokens[idx].attrGet('src') || ''
      if (src.startsWith('./assets/')) {
        tokens[idx].attrSet('src', `/api/docs/${encodeURIComponent(docId)}/assets/${src.slice('./assets/'.length)}`)
      }
      return defaultImage(tokens, idx, options, env, self)
    }
  }

  return md
}

export function renderSafeMarkdown(raw: string, docId?: string): string {
  const md = createSafeMarkdownRenderer(docId)
  const html = md.render(raw || '')
  return DOMPurify.sanitize(html, {
    FORBID_TAGS: ['script', 'style', 'iframe', 'object', 'embed'],
    FORBID_ATTR: ['onerror', 'onload', 'onclick', 'onmouseover', 'onfocus'],
  })
}
