<template>
  <n-alert v-if="conflictMessage" type="error" closable style="margin-bottom: 12px" @close="conflictMessage = ''">
    配置冲突（409）：{{ conflictMessage }}。当前表单草稿已保留，可先对比磁盘最新版本后再保存。
    <n-button text type="primary" style="margin-left: 8px" @click="reload">放弃草稿并加载磁盘最新</n-button>
  </n-alert>

  <n-modal v-model:show="previewOpen" preset="card" title="YAML 变更预览" style="width: 90vw; max-width: 1180px">
    <n-alert v-if="previewResult?.errors?.length" type="error" style="margin-bottom: 10px">
      <div v-for="(err, i) in previewResult.errors" :key="i">{{ err.field }}: {{ err.message }}</div>
    </n-alert>
    <n-alert v-else type="success" style="margin-bottom: 10px">
      校验通过。生效范围：{{ JSON.stringify(previewResult?.effective_scope || {}) }}
    </n-alert>
    <MonacoDiffEditor
      v-if="previewOpen"
      :original="previewResult?.original_yaml || ''"
      :modified="previewResult?.proposed_yaml || ''"
      language="yaml"
      :read-only="true"
      height="460px"
    />
    <template #footer>
      <n-space justify="end">
        <n-button @click="previewOpen = false">取消</n-button>
        <n-button
          type="primary"
          :disabled="!previewResult?.valid"
          :loading="saving"
          @click="confirmSaveConfig"
        >
          确认写入磁盘
        </n-button>
      </n-space>
    </template>
  </n-modal>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { NAlert, NButton, NModal, NSpace, useMessage } from 'naive-ui'
import { ApiError, apiFetch } from '../api/client'
import MonacoDiffEditor from './MonacoDiffEditor.vue'

const emit = defineEmits<{ reload: [] }>()
const message = useMessage()
const conflictMessage = ref('')
const previewOpen = ref(false)
const previewResult = ref<any>(null)
const saving = ref(false)
let pending: { configId: string; body: string } | null = null

function reload() {
  conflictMessage.value = ''
  emit('reload')
}

async function preview(configId: 'workspace' | 'sources' | 'taxonomy', revision: string | undefined, patch: unknown) {
  if (!revision) {
    message.error('请先加载磁盘配置')
    return
  }
  const body = JSON.stringify({ expected_config_revision: revision, patch })
  try {
    previewResult.value = await apiFetch(`/api/config/${configId}/validate`, { method: 'POST', body })
    pending = { configId, body }
    previewOpen.value = true
    conflictMessage.value = ''
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) conflictMessage.value = error.message
    else message.error(error instanceof Error ? error.message : '校验失败')
  }
}

async function confirmSaveConfig() {
  if (!pending || saving.value) return
  saving.value = true
  try {
    const res = await apiFetch(`/api/config/${pending.configId}`, { method: 'PATCH', body: pending.body })
    message.success(`已保存 ${res.file_path} (Rev ${String(res.config_revision).slice(0, 8)})`)
    previewOpen.value = false
    reload()
  } catch (error) {
    previewOpen.value = false
    if (error instanceof ApiError && error.status === 409) conflictMessage.value = error.message
    else message.error(error instanceof Error ? error.message : '保存失败')
  } finally {
    saving.value = false
  }
}

defineExpose({ preview, reload })
</script>
