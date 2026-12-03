<template>
  <div ref="elRef" class="kb-monaco-diff" :style="{ height: height || '520px' }" />
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { monaco } from '../monaco'

const props = defineProps<{
  original: string
  modified: string
  language?: string
  readOnly?: boolean
  height?: string
}>()

const emit = defineEmits<{
  (e: 'update:modified', value: string): void
}>()

const elRef = ref<HTMLElement | null>(null)
let diffEditor: monaco.editor.IStandaloneDiffEditor | null = null
let origModel: monaco.editor.ITextModel | null = null
let modModel: monaco.editor.ITextModel | null = null
let updatingFromProp = false

onMounted(() => {
  if (!elRef.value) return
  const lang = props.language || 'markdown'
  origModel = monaco.editor.createModel(props.original || '', lang)
  modModel = monaco.editor.createModel(props.modified || '', lang)
  diffEditor = monaco.editor.createDiffEditor(elRef.value, {
    theme: 'vs',
    automaticLayout: true,
    readOnly: Boolean(props.readOnly),
    renderSideBySide: true,
    minimap: { enabled: false },
    fontSize: 13,
  })
  diffEditor.setModel({ original: origModel, modified: modModel })
  modModel.onDidChangeContent(() => {
    if (updatingFromProp || !modModel) return
    emit('update:modified', modModel.getValue())
  })
})

watch(
  () => props.original,
  (val) => {
    if (origModel && origModel.getValue() !== (val || '')) {
      origModel.setValue(val || '')
    }
  },
)

watch(
  () => props.modified,
  (val) => {
    if (modModel && modModel.getValue() !== (val || '')) {
      updatingFromProp = true
      modModel.setValue(val || '')
      updatingFromProp = false
    }
  },
)

onBeforeUnmount(() => {
  diffEditor?.dispose()
  origModel?.dispose()
  modModel?.dispose()
  diffEditor = null
  origModel = null
  modModel = null
})
</script>

<style scoped>
.kb-monaco-diff {
  width: 100%;
  border: 1px solid #e5e7eb;
  border-radius: 4px;
}
</style>
