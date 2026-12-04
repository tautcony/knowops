<template>
  <div ref="elRef" class="kb-monaco-box" :style="{ height: height || '480px' }" />
</template>

<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { monaco } from '../monaco'

const props = defineProps<{
  modelValue: string
  language?: string
  readOnly?: boolean
  height?: string
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: string): void
}>()

const elRef = ref<HTMLElement | null>(null)
let editor: monaco.editor.IStandaloneCodeEditor | null = null
let updatingFromProp = false

onMounted(() => {
  if (!elRef.value) return
  editor = monaco.editor.create(elRef.value, {
    value: props.modelValue || '',
    language: props.language || 'markdown',
    readOnly: Boolean(props.readOnly),
    theme: 'vs',
    automaticLayout: true,
    minimap: { enabled: false },
    wordWrap: 'on',
    fontSize: 13,
    lineNumbers: 'on',
    scrollBeyondLastLine: false,
  })
  editor.onDidChangeModelContent(() => {
    if (updatingFromProp || !editor) return
    emit('update:modelValue', editor.getValue())
  })
})

watch(
  () => props.modelValue,
  (val) => {
    if (!editor) return
    if (editor.getValue() !== (val || '')) {
      updatingFromProp = true
      editor.setValue(val || '')
      updatingFromProp = false
    }
  },
)

watch(
  () => props.language,
  (lang) => {
    if (!editor || !lang) return
    const model = editor.getModel()
    if (model) monaco.editor.setModelLanguage(model, lang)
  },
)

watch(
  () => props.readOnly,
  (ro) => {
    editor?.updateOptions({ readOnly: Boolean(ro) })
  },
)

onBeforeUnmount(() => {
  editor?.dispose()
  editor = null
})
</script>

<style scoped>
.kb-monaco-box {
  width: 100%;
  min-width: 0;
  overflow: hidden;
  border: 1px solid #e5e7eb;
  border-radius: 4px;
}
</style>
