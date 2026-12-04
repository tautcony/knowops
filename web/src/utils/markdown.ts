import MarkdownIt from 'markdown-it'
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import cpp from 'highlight.js/lib/languages/cpp'
import css from 'highlight.js/lib/languages/css'
import diff from 'highlight.js/lib/languages/diff'
import go from 'highlight.js/lib/languages/go'
import ini from 'highlight.js/lib/languages/ini'
import java from 'highlight.js/lib/languages/java'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdown from 'highlight.js/lib/languages/markdown'
import python from 'highlight.js/lib/languages/python'
import rust from 'highlight.js/lib/languages/rust'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'
import DOMPurify from 'dompurify'

// Only register the grammars that actually show up in knowledge-base docs.
// Importing the full highlight.js bundle pulls in ~190 languages and dominates
// the markdown chunk, even though most documents never use them.
hljs.registerLanguage('bash', bash)
hljs.registerLanguage('cpp', cpp)
hljs.registerLanguage('css', css)
hljs.registerLanguage('diff', diff)
hljs.registerLanguage('go', go)
hljs.registerLanguage('ini', ini)
hljs.registerLanguage('java', java)
hljs.registerLanguage('javascript', javascript)
hljs.registerLanguage('json', json)
hljs.registerLanguage('markdown', markdown)
hljs.registerLanguage('python', python)
hljs.registerLanguage('rust', rust)
hljs.registerLanguage('sql', sql)
hljs.registerLanguage('typescript', typescript)
hljs.registerLanguage('xml', xml)
hljs.registerLanguage('yaml', yaml)

// Highlighting a multi-megabyte block blocks the main thread for hundreds of
// milliseconds. Above this size the block is emitted as escaped plain text.
const HIGHLIGHT_MAX_CHARS = 120_000

// MarkdownIt instances are stateless after construction, so they are reused per
// document instead of being rebuilt on every render pass.
const RENDERER_CACHE_LIMIT = 8
const rendererCache = new Map<string, MarkdownIt>()

export function createSafeMarkdownRenderer(docId?: string): MarkdownIt {
  const cacheKey = docId || ''
  const cached = rendererCache.get(cacheKey)
  if (cached) return cached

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
      if (str.length > HIGHLIGHT_MAX_CHARS) {
        return `<pre class="hljs"><code>${md.utils.escapeHtml(str)}</code></pre>`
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

  if (rendererCache.size >= RENDERER_CACHE_LIMIT) rendererCache.clear()
  rendererCache.set(cacheKey, md)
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
