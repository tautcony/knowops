<template>
  <ConfigSaveDialog ref="saveDialog" @reload="loadRegistry" />
  <n-spin :show="loading">
    <n-space justify="space-between" align="center" style="margin-bottom: 10px">
      <span v-if="registry">文件：<code>{{ registry?.file_path }}</code></span>
      <n-space>
        <n-button size="small" @click="saveDialog?.reload()">刷新</n-button>
        <n-button size="small" :disabled="!registry" @click="addSourceEntry">新增数据源</n-button>
        <n-button size="small" type="primary" :disabled="!registry" @click="saveDialog?.preview('sources', registry?.config_revision, { sources: buildCleanSources() })">校验并预览 YAML Diff</n-button>
      </n-space>
    </n-space>
    <n-alert v-if="registry && sourcesDraft.length === 0" type="info" style="margin-bottom: 12px">
      当前尚未配置任何数据源。请点击上方「新增数据源」开始配置。
    </n-alert>
    <n-tabs v-else-if="registry" :value="activeSourceTab" @update:value="selectSource" type="card" animated>
      <n-tab-pane
        v-for="(src, idx) in sourcesDraft"
        :key="idx"
        :name="String(idx)"
        :tab="`${src.source_id || '(未命名)'} (${src.source_type || 'git'})`"
      >
        <n-card size="small">
          <template #header>
            <n-space justify="space-between" align="center">
              <strong>{{ src.source_id || '(未命名)' }}</strong>
              <n-button size="tiny" type="error" @click="deleteSourceEntry(idx)">删除</n-button>
            </n-space>
          </template>
          <n-form label-placement="left" label-width="150" size="small">
            <n-form-item>
              <template #label><FieldLabel label="数据源 ID" yaml-key="source_id" /></template>
              <n-input v-model:value="src.source_id" />
            </n-form-item>
            <n-form-item>
              <template #label><FieldLabel label="数据源类型" yaml-key="source_type" /></template>
              <n-select
                v-model:value="src.source_type"
                :options="[
                  { label: 'git (Git 仓库)', value: 'git' },
                  { label: 'local_dir (本地目录)', value: 'local_dir' },
                  { label: 'upload (上传文件)', value: 'upload' },
                ]"
              />
            </n-form-item>
            <template v-if="src.source_type === 'git'">
              <n-form-item>
                <template #label><FieldLabel label="Git 仓库来源" yaml-key="url / path" /></template>
                <n-radio-group
                  v-model:value="src._git_mode"
                  size="small"
                  @update:value="(val: 'remote' | 'local') => onGitModeChange(src, val)"
                >
                  <n-radio-button value="remote">远程 Git URL</n-radio-button>
                  <n-radio-button value="local">本地 Git 仓库路径</n-radio-button>
                </n-radio-group>
              </n-form-item>
              <template v-if="src._git_mode === 'local'">
                <n-form-item>
                  <template #label><FieldLabel label="本地 Git 路径" yaml-key="path" /></template>
                  <n-input v-model:value="src.path" placeholder="如 /Users/you/repos/my-project（需包含 .git 目录）" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Branch / Ref" yaml-key="branch" /></template>
                  <n-input v-model:value="src.branch" placeholder="可选，留空默认使用当前 HEAD" />
                </n-form-item>
              </template>
              <template v-else>
                <n-form-item>
                  <template #label><FieldLabel label="Git URL" yaml-key="url" /></template>
                  <n-input v-model:value="src.url" placeholder="如 https://github.com/org/repo.git 或 git@..." />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Branch" yaml-key="branch" /></template>
                  <n-input v-model:value="src.branch" placeholder="默认 main" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="凭据引用" yaml-key="auth_env" /></template>
                  <n-input v-model:value="src.auth_env" placeholder="可选，如 KB_GIT_TOKEN" />
                </n-form-item>
              </template>
            </template>
            <n-form-item v-else>
              <template #label>
                <FieldLabel :label="src.source_type === 'upload' ? '上传目录' : '本地路径'" yaml-key="path" />
              </template>
              <n-input
                v-model:value="src.path"
                :placeholder="src.source_type === 'upload' ? `默认 kb/sources/files/${src.source_id || '<source_id>'}` : '如 /Users/you/docs'"
              />
            </n-form-item>
            <n-form-item>
              <template #label><FieldLabel label="遵循 .gitignore" yaml-key="respect_gitignore" /></template>
              <n-switch v-model:value="src.respect_gitignore" />
            </n-form-item>
            <n-form-item>
              <template #label><FieldLabel label="排除规则" yaml-key="exclude" /></template>
              <div style="width: 100%">
                <n-dynamic-tags v-model:value="src.exclude" />
                <div style="font-size: 12px; color: #9ca3af; margin-top: 4px">
                  支持 Glob 模式，如 <code>web/static/**</code>、<code>dist/**</code>、<code>**/__pycache__/**</code>
                </div>
              </div>
            </n-form-item>
            <n-form-item>
              <template #label><FieldLabel label="路径映射" yaml-key="path_mappings" /></template>
              <div style="width: 100%">
                <div
                  v-for="(pm, pIdx) in (src.path_mappings || [])"
                  :key="pIdx"
                  style="display: flex; gap: 8px; align-items: center; margin-bottom: 6px"
                >
                  <n-input v-model:value="pm.glob" placeholder="Glob 模式，如 **/*.md" style="flex: 1; min-width: 160px" />
                  <n-select
                    v-model:value="pm.doc_type"
                    filterable
                    :consistent-menu-width="false"
                    placeholder="选择知识类型"
                    :options="docTypeSelectOptions"
                    style="flex: 1.4; min-width: 280px"
                  />
                  <n-button size="tiny" type="error" @click="src.path_mappings.splice(pIdx, 1)">删除</n-button>
                </div>
                <n-button size="tiny" @click="addPathMapping(src)">+ 新增路径映射</n-button>
              </div>
            </n-form-item>
          </n-form>
        </n-card>
      </n-tab-pane>
    </n-tabs>
  </n-spin>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NDynamicTags,
  NForm,
  NFormItem,
  NInput,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSpin,
  NSwitch,
  NTabPane,
  NTabs,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'
import ConfigSaveDialog from './ConfigSaveDialog.vue'
import FieldLabel from './FieldLabel.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const saveDialog = ref<InstanceType<typeof ConfigSaveDialog> | null>(null)
const loading = ref(false)
const registry = ref<any>(null)
const sourcesDraft = ref<any[]>([])
const activeSourceTab = ref('')
const taxonomyDraft = ref<Record<string, any>>({})

const docTypeSelectOptions = computed(() => {
  const groups: Array<{ type: 'group'; label: string; key: string; children: Array<{ label: string; value: string }> }> = []
  for (const [ck, cv] of Object.entries(taxonomyDraft.value || {})) {
    const catLabel = (cv as any)?.label || ck
    const children: Array<{ label: string; value: string }> = []
    if (ck === 'code') {
      children.push({ label: '自动按后缀识别代码类型 (code/auto)', value: 'code/auto' })
    }
    for (const [sk, sv] of Object.entries((cv as any)?.scenarios || {})) {
      const scnLabel = (sv as any)?.label || sk
      const val = `${ck}/${sk}`
      children.push({ label: `${scnLabel} (${val})`, value: val })
    }
    if (children.length) {
      groups.push({ type: 'group', label: `${catLabel} (${ck})`, key: ck, children })
    }
  }
  return groups
})

function selectRequestedSource() {
  const index = typeof route.query.source_id === 'string'
    ? sourcesDraft.value.findIndex((source) => source.source_id === route.query.source_id)
    : Number(route.query.source ?? activeSourceTab.value)
  activeSourceTab.value = sourcesDraft.value.length
    ? String(Number.isInteger(index) && index >= 0 && index < sourcesDraft.value.length ? index : 0)
    : ''
}

function selectSource(index: string) {
  activeSourceTab.value = index
  router.replace({ query: { tab: 'registry', source: index } })
}

async function loadRegistry() {
  loading.value = true
  try {
    const [src, taxonomy] = await Promise.all([
      apiFetch('/api/config/sources'),
      apiFetch('/api/config/taxonomy'),
    ])
    registry.value = src
    taxonomyDraft.value = taxonomy.data?.categories || {}
    sourcesDraft.value = JSON.parse(JSON.stringify(src.data?.sources || [])).map((item: any) => {
      const normalized = { ...item }
      if (!normalized.source_id && normalized.id) {
        normalized.source_id = normalized.id
        delete normalized.id
      }
      if (!normalized.source_type && normalized.type) {
        normalized.source_type = normalized.type
        delete normalized.type
      }
      if (!Array.isArray(normalized.path_mappings)) {
        normalized.path_mappings = []
      }
      if (!Array.isArray(normalized.exclude)) {
        normalized.exclude = []
      }
      normalized.respect_gitignore = normalized.respect_gitignore !== false
      normalized._git_mode = normalized.source_type === 'git' && normalized.path && !normalized.url ? 'local' : 'remote'
      return normalized
    })
    selectRequestedSource()
  } catch (error) {
    message.error(error instanceof Error ? error.message : '加载数据源配置失败')
  } finally {
    loading.value = false
  }
}

function firstDefaultDocType(): string {
  return docTypeSelectOptions.value[0]?.children?.[0]?.value || 'product_doc/requirement_spec'
}

function addSourceEntry() {
  sourcesDraft.value.push({
    source_id: `source-${sourcesDraft.value.length + 1}`,
    source_type: 'git',
    _git_mode: 'local',
    path: '',
    url: '',
    branch: '',
    respect_gitignore: true,
    exclude: [],
    path_mappings: [{ glob: '**/*', doc_type: firstDefaultDocType() }],
  })
  activeSourceTab.value = String(sourcesDraft.value.length - 1)
}

function deleteSourceEntry(idx: number) {
  sourcesDraft.value.splice(idx, 1)
  if (sourcesDraft.value.length === 0) {
    activeSourceTab.value = ''
    return
  }
  const current = Number(activeSourceTab.value)
  if (Number.isNaN(current) || current >= sourcesDraft.value.length) {
    activeSourceTab.value = String(sourcesDraft.value.length - 1)
  } else if (current > idx) {
    activeSourceTab.value = String(current - 1)
  }
}

function onGitModeChange(src: any, mode: 'remote' | 'local') {
  if (mode === 'local') {
    src.url = ''
    src.auth_env = ''
  } else {
    src.path = ''
  }
}

function buildCleanSources() {
  return sourcesDraft.value.map((raw: any) => {
    const clean = { ...raw }
    const gitMode = clean._git_mode
    delete clean._git_mode
    if (clean.source_type === 'git') {
      if (gitMode === 'local') {
        if (!clean.url) delete clean.url
        if (!clean.auth_env) delete clean.auth_env
        if (!clean.branch) delete clean.branch
      } else {
        if (!clean.path) delete clean.path
      }
    } else {
      delete clean.url
      delete clean.branch
      delete clean.auth_env
      if (clean.source_type === 'upload' && !clean.path && clean.source_id) {
        clean.path = `kb/sources/files/${clean.source_id}`
      }
    }
    if (clean.respect_gitignore !== false) {
      delete clean.respect_gitignore
    }
    if (!Array.isArray(clean.exclude) || clean.exclude.length === 0) {
      delete clean.exclude
    } else {
      clean.exclude = clean.exclude.map((s: string) => String(s).trim()).filter(Boolean)
      if (clean.exclude.length === 0) delete clean.exclude
    }
    return clean
  })
}

function addPathMapping(src: any) {
  if (!Array.isArray(src.path_mappings)) {
    src.path_mappings = []
  }
  src.path_mappings.push({ glob: '**/*.md', doc_type: firstDefaultDocType() })
}

watch(() => [route.query.source, route.query.source_id], selectRequestedSource)
onMounted(loadRegistry)
</script>
