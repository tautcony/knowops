<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-space align="center">
        <n-button @click="router.push('/catalog')">返回目录</n-button>
        <n-h2 style="margin: 0">{{ doc?.meta?.title || docId }}</n-h2>
        <n-tag v-if="doc" size="small">Rev {{ doc.meta?.governance?.revision }}</n-tag>
        <n-tag v-if="doc" size="small" type="info">{{ doc.llm_processing_state }}</n-tag>
      </n-space>
      <n-space>
        <n-button v-if="!editMode" type="primary" @click="enterEditMode">编辑源码</n-button>
        <template v-else>
          <n-button @click="cancelEdit">取消</n-button>
          <n-button type="primary" :loading="saving" @click="saveDoc">保存正文</n-button>
        </template>
      </n-space>
    </n-space>

    <n-alert v-if="conflictBanner" type="error" closable style="margin-bottom: 12px" @close="conflictBanner = ''">
      {{ conflictBanner }}
      <n-button text type="primary" style="margin-left: 8px" @click="loadDoc">刷新最新版本</n-button>
    </n-alert>

    <n-split v-if="doc" direction="horizontal" :default-size="0.62" :min="0.4" :max="0.8" style="min-height: 580px">
      <template #1>
        <n-card size="small" style="height: 100%; overflow: auto">
          <n-space v-if="!editMode && doc.extraction_md" justify="space-between" align="center" style="margin-bottom: 10px">
            <n-radio-group v-model:value="viewTarget" size="small">
              <n-radio-button value="doc">基础正文 (doc.md)</n-radio-button>
              <n-radio-button value="extraction">萃取全文 (extraction.md)</n-radio-button>
            </n-radio-group>
            <n-tag size="small" type="info">{{ extractionItems.length }} 条萃取知识</n-tag>
          </n-space>
          <MonacoEditor v-if="editMode" v-model="draftContent" language="markdown" height="540px" />
          <MarkdownPreview v-else-if="viewTarget === 'extraction' && doc.extraction_md" :content="doc.extraction_md" :doc-id="docId" />
          <MarkdownPreview v-else :content="doc.content" :doc-id="docId" />
        </n-card>
      </template>
      <template #2>
        <n-card size="small" style="height: 100%; overflow: auto">
          <n-tabs type="line">
            <n-tab-pane name="meta" tab="元数据与版本">
              <n-form label-placement="top" size="small">
                <n-form-item label="标题">
                  <n-input v-model:value="metaForm.title" />
                </n-form-item>
                <n-form-item label="状态">
                  <n-select v-model:value="metaForm.status" :options="statusOptions" />
                </n-form-item>
                <n-form-item label="Owner">
                  <n-input v-model:value="metaForm.owner" />
                </n-form-item>
                <n-form-item label="人工锁 (lock_human_edits)">
                  <n-switch v-model:value="metaForm.lock_human_edits" />
                </n-form-item>
                <n-form-item label="Curated Notes">
                  <n-input v-model:value="metaForm.curated_notes" type="textarea" :rows="3" />
                </n-form-item>
                <n-button type="primary" size="small" :loading="saving" @click="saveMeta">保存元数据</n-button>
              </n-form>
              <n-divider />
              <n-h4>上传新版本</n-h4>
              <n-upload :custom-request="handleUpload" :show-file-list="false">
                <n-button size="small">选择文件上传并更新</n-button>
              </n-upload>
            </n-tab-pane>

            <n-tab-pane name="extract" tab="Agent 萃取">
              <n-descriptions bordered :column="1" size="small" style="margin-bottom: 12px">
                <n-descriptions-item label="萃取状态">{{ doc.llm_processing_state }}</n-descriptions-item>
                <n-descriptions-item label="上次采用 Profile">{{ doc.last_applied?.profile_id || '-' }}</n-descriptions-item>
                <n-descriptions-item label="上次采用时间">{{ doc.last_applied?.applied_at || '-' }}</n-descriptions-item>
              </n-descriptions>
              <n-space vertical>
                <n-select v-model:value="selectedProfile" placeholder="选择萃取 Profile (可选)" clearable :options="profileOptions" />
                <n-space>
                  <n-button size="small" type="primary" @click="submitExtract('submit')">发起萃取</n-button>
                  <n-button size="small" @click="submitExtract('rerun')">重跑萃取</n-button>
                  <n-button v-if="doc.pending_extraction_job" size="small" type="warning" @click="router.push('/quality')">
                    前往 Diff 合并
                  </n-button>
                </n-space>
              </n-space>

              <template v-if="extractionItems.length">
                <n-divider />
                <n-space justify="space-between" align="center" style="margin-bottom: 8px">
                  <n-h4 style="margin: 0">已萃取知识 ({{ extractionItems.length }})</n-h4>
                  <n-space size="small">
                    <n-tag v-if="doc.llm_processing_state === 'stale'" size="tiny" type="warning">对应旧正文 (stale)</n-tag>
                    <n-tag size="tiny" type="success">Fact: {{ kindCounts.fact }}</n-tag>
                    <n-tag size="tiny" type="warning">Conflict: {{ kindCounts.conflict }}</n-tag>
                    <n-tag size="tiny" type="info">Question: {{ kindCounts.open_question }}</n-tag>
                  </n-space>
                </n-space>
                <n-alert
                  v-if="doc.llm_processing_state === 'stale'"
                  type="warning"
                  size="small"
                  :bordered="false"
                  style="margin-bottom: 8px"
                >
                  当前知识卡片对应旧正文（已过期），建议重跑萃取以同步最新内容。
                </n-alert>
                <n-collapse>
                  <n-collapse-item v-for="(item, idx) in extractionItems" :key="idx" :name="idx">
                    <template #header>
                      <n-space align="center" size="small" :wrap="false" style="max-width: 340px">
                        <n-tag size="tiny" :type="kindTagType(item.kind)">{{ item.kind }}</n-tag>
                        <span style="font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">{{ item.title }}</span>
                      </n-space>
                    </template>
                    <div style="font-size: 13px; line-height: 1.6; margin-bottom: 8px; white-space: pre-wrap">{{ item.content }}</div>
                    <div v-if="(item.evidences || []).length" style="background: #fafafa; border: 1px solid #eee; border-radius: 6px; padding: 6px 8px">
                      <div style="font-size: 11px; font-weight: 600; color: #666; margin-bottom: 4px">
                        原文证据 ({{ item.evidences.length }})
                      </div>
                      <div v-for="(ev, eidx) in item.evidences" :key="eidx" style="font-size: 12px; margin-bottom: 4px">
                        <n-tag size="tiny" type="default">{{ ev.input_id || 'primary' }} L{{ ev.start_line }}-L{{ ev.end_line }}</n-tag>
                        <span style="margin-left: 6px; color: #444">{{ ev.quote }}</span>
                      </div>
                    </div>
                  </n-collapse-item>
                </n-collapse>
              </template>

              <n-divider />
              <n-h4>最近任务</n-h4>
              <n-list size="small" bordered>
                <n-list-item v-for="j in doc.recent_jobs" :key="j.job_id">
                  <n-space justify="space-between">
                    <span>{{ j.job_id }} ({{ j.profile_id }})</span>
                    <n-tag size="small">{{ j.status }}</n-tag>
                  </n-space>
                </n-list-item>
              </n-list>
            </n-tab-pane>

            <n-tab-pane name="relations" tab="关联 & CodeGraph">
              <n-h4>Outgoing 关联</n-h4>
              <n-list size="small" bordered style="margin-bottom: 12px">
                <n-list-item v-for="r in doc.relations?.outgoing || []" :key="r.target_doc_id">
                  <n-button text type="primary" @click="router.push(`/docs/${r.target_doc_id}`)">
                    {{ r.target_doc_id }} ({{ r.relation_type }})
                  </n-button>
                </n-list-item>
              </n-list>
              <n-h4>Incoming 关联</n-h4>
              <n-list size="small" bordered style="margin-bottom: 12px">
                <n-list-item v-for="r in doc.relations?.incoming || []" :key="r.source_doc_id">
                  <n-button text type="primary" @click="router.push(`/docs/${r.source_doc_id}`)">
                    {{ r.source_doc_id }} ({{ r.relation_type }})
                  </n-button>
                </n-list-item>
              </n-list>
              <n-h4>CodeGraph 查询</n-h4>
              <n-space style="margin-bottom: 8px">
                <n-input v-model:value="cgQuery" placeholder="符号 / 表名 / 配置键..." size="small" style="width: 180px" />
                <n-button size="small" @click="queryCodeGraph">查询</n-button>
              </n-space>
              <n-code v-if="cgResult" :code="JSON.stringify(cgResult, null, 2)" language="json" word-wrap />
            </n-tab-pane>
          </n-tabs>
        </n-card>
      </template>
    </n-split>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NCode,
  NCollapse,
  NCollapseItem,
  NDescriptions,
  NDescriptionsItem,
  NDivider,
  NForm,
  NFormItem,
  NH2,
  NH4,
  NInput,
  NList,
  NListItem,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSplit,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  NUpload,
  type UploadCustomRequestOptions,
  useMessage,
} from 'naive-ui'
import { ApiError, apiFetch } from '../api/client'
import MarkdownPreview from '../components/MarkdownPreview.vue'
import MonacoEditor from '../components/MonacoEditor.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()

const docId = computed(() => String(route.params.docId))
const doc = ref<any>(null)
const viewTarget = ref<'doc' | 'extraction'>('doc')
const editMode = ref(false)
const draftContent = ref('')
const saving = ref(false)
const conflictBanner = ref('')
const selectedProfile = ref<string | null>(null)
const profileOptions = ref<Array<{ label: string; value: string }>>([])
const cgQuery = ref('')
const cgResult = ref<any>(null)

const extractionItems = computed<any[]>(() => doc.value?.extraction?.items || [])
const kindCounts = computed(() => {
  const counts = { fact: 0, conflict: 0, open_question: 0 }
  for (const it of extractionItems.value) {
    if (it.kind === 'fact') counts.fact += 1
    else if (it.kind === 'conflict') counts.conflict += 1
    else if (it.kind === 'open_question') counts.open_question += 1
  }
  return counts
})

function kindTagType(kind: string): 'success' | 'warning' | 'info' {
  if (kind === 'fact') return 'success'
  if (kind === 'conflict') return 'warning'
  return 'info'
}

const metaForm = reactive({
  title: '',
  status: 'draft',
  owner: '',
  lock_human_edits: false,
  curated_notes: '',
})

const statusOptions = [
  { label: 'draft', value: 'draft' },
  { label: 'reviewed', value: 'reviewed' },
  { label: 'published', value: 'published' },
  { label: 'deprecated', value: 'deprecated' },
]

async function loadDoc() {
  conflictBanner.value = ''
  try {
    const res = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`)
    doc.value = res
    draftContent.value = res.content || ''
    metaForm.title = res.meta?.title || ''
    metaForm.status = res.meta?.governance?.status || 'draft'
    metaForm.owner = res.meta?.governance?.owner || ''
    metaForm.lock_human_edits = Boolean(res.meta?.governance?.lock_human_edits)
    metaForm.curated_notes = res.meta?.curated?.notes || ''
  } catch (e: any) {
    message.error(e.message || '加载文档失败')
  }
}

async function loadProfiles() {
  try {
    const res = await apiFetch('/api/extraction/profiles')
    profileOptions.value = Object.keys(res.profiles || {}).map((k) => ({ label: k, value: k }))
  } catch {
    profileOptions.value = []
  }
}

function enterEditMode() {
  draftContent.value = doc.value?.content || ''
  editMode.value = true
}

function cancelEdit() {
  editMode.value = false
  draftContent.value = doc.value?.content || ''
}

async function saveDoc() {
  saving.value = true
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`, {
      method: 'PUT',
      body: JSON.stringify({
        expected_revision: doc.value.meta.governance.revision,
        content: draftContent.value,
      }),
    })
    message.success('文档已保存')
    editMode.value = false
    await loadDoc()
  } catch (e: any) {
    if (e instanceof ApiError && e.status === 409) {
      conflictBanner.value = `版本冲突：磁盘已是 Rev ${e.detail?.current_revision}，当前草稿已保留。`
    } else {
      message.error(e.message || '保存失败')
    }
  } finally {
    saving.value = false
  }
}

async function saveMeta() {
  saving.value = true
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`, {
      method: 'PUT',
      body: JSON.stringify({
        expected_revision: doc.value.meta.governance.revision,
        title: metaForm.title,
        status: metaForm.status,
        owner: metaForm.owner,
        lock_human_edits: metaForm.lock_human_edits,
        curated_notes: metaForm.curated_notes,
      }),
    })
    message.success('元数据已更新')
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '更新元数据失败')
  } finally {
    saving.value = false
  }
}

async function handleUpload({ file }: UploadCustomRequestOptions) {
  if (!file.file) return
  const fd = new FormData()
  fd.append('file', file.file)
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}/upload`, { method: 'POST', body: fd })
    message.success('新版本上传并治理完成')
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '上传失败')
  }
}

async function submitExtract(mode: 'submit' | 'rerun') {
  try {
    const res = await apiFetch('/api/extraction/jobs', {
      method: 'POST',
      headers: { 'Idempotency-Key': `doc-${docId.value}-${mode}-${Date.now()}` },
      body: JSON.stringify({
        docs: [{ doc_id: docId.value, expected_revision: doc.value.meta.governance.revision }],
        profile_id: selectedProfile.value,
        mode,
      }),
    })
    const item = (res.results || [])[0]
    message.info(`结果: ${item?.outcome || 'ok'}`)
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '提交失败')
  }
}

async function queryCodeGraph() {
  if (!cgQuery.value.trim()) return
  try {
    cgResult.value = await apiFetch(`/api/codegraph?q=${encodeURIComponent(cgQuery.value.trim())}`)
  } catch (e: any) {
    message.error(e.message || 'CodeGraph 查询失败')
  }
}

watch(docId, loadDoc)
onMounted(() => {
  loadDoc()
  loadProfiles()
})
</script>
