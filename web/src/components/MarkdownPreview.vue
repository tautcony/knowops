<template>
  <div ref="containerRef" class="kb-markdown-body" v-html="sanitizedHtml" />
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import mermaid from 'mermaid'
import { renderSafeMarkdown } from '../utils/markdown'

const props = defineProps<{
  content: string
  docId?: string
}>()

const containerRef = ref<HTMLElement | null>(null)
let mermaidInitialized = false

function ensureMermaid() {
  if (!mermaidInitialized) {
    mermaid.initialize({
      startOnLoad: false,
      securityLevel: 'strict',
      theme: 'default',
    })
    mermaidInitialized = true
  }
}

const sanitizedHtml = computed(() => renderSafeMarkdown(props.content || '', props.docId))

async function renderMermaidBlocks() {
  await nextTick()
  if (!containerRef.value) return
  const nodes = containerRef.value.querySelectorAll<HTMLElement>('pre.mermaid')
  if (nodes.length === 0) return
  ensureMermaid()
  try {
    await mermaid.run({ nodes })
  } catch {
    // Keep raw mermaid text on syntax error
  }
}

onMounted(renderMermaidBlocks)
watch(sanitizedHtml, renderMermaidBlocks)
</script>

<style scoped>
.kb-markdown-body {
  line-height: 1.65;
  word-break: break-word;
  padding: 8px 4px;
  max-width: 100%;
  min-width: 0;
  overflow-x: auto;
}
.kb-markdown-body :deep(pre.hljs) {
  background: #f6f8fa;
  padding: 12px;
  border-radius: 6px;
  overflow-x: auto;
  max-width: 100%;
  white-space: pre-wrap;
  word-break: break-word;
}
.kb-markdown-body :deep(table) {
  border-collapse: collapse;
  width: 100%;
  margin: 12px 0;
}
.kb-markdown-body :deep(th),
.kb-markdown-body :deep(td) {
  border: 1px solid #e5e7eb;
  padding: 6px 10px;
}
.kb-markdown-body :deep(img) {
  max-width: 100%;
}
</style>
