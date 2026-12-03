<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">质量与更新待办看板</n-h2>
      <n-space>
        <n-button @click="loadReport(true)" :loading="loading">重新校验</n-button>
      </n-space>
    </n-space>

    <n-tabs type="line">
      <n-tab-pane name="pending_merge" :tab="`待合并 (${pendingMerge.length})`">
        <n-data-table :columns="mergeColumns" :data="pendingMerge" :loading="loading" />
      </n-tab-pane>
      <n-tab-pane name="violations" :tab="`校验报错 (${violations.length})`">
        <n-data-table :columns="violationColumns" :data="violations" :loading="loading" />
      </n-tab-pane>
      <n-tab-pane name="needs_review" :tab="`待复核 (${needsReview.length})`">
        <n-data-table :columns="docColumns" :data="needsReview" :loading="loading" />
      </n-tab-pane>
      <n-tab-pane name="deprecated" :tab="`已废弃 (${deprecated.length})`">
        <n-data-table :columns="docColumns" :data="deprecated" :loading="loading" />
      </n-tab-pane>
    </n-tabs>

    <n-modal v-model:show="diffModalOpen" preset="card" :title="`Diff 合并：${mergeTarget?.doc_id || ''}`" style="width: 92vw; max-width: 1280px">
      <n-alert v-if="mergeTarget?.job_id" type="info" style="margin-bottom: 10px">
        Agent 萃取候选（Job ID: {{ mergeTarget.job_id }}）。右侧可编辑合并结果。
      </n-alert>
      <MonacoDiffEditor
        v-if="diffModalOpen"
        :original="originalMd"
        v-model:modified="candidateMd"
        language="markdown"
        height="520px"
      />
      <template #footer>
        <n-space justify="end">
          <n-button @click="diffModalOpen = false">取消</n-button>
          <n-button @click="submitMerge('keep_human')" :loading="merging">保留人工</n-button>
          <n-button type="info" @click="submitMerge('custom')" :loading="merging">保存右侧手工合并</n-button>
          <n-button type="primary" @click="submitMerge('accept_proposed')" :loading="merging">采纳候选</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { h, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NDataTable,
  NH2,
  NModal,
  NSpace,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'
import MonacoDiffEditor from '../components/MonacoDiffEditor.vue'

const router = useRouter()
const message = useMessage()
const loading = ref(false)
const violations = ref<any[]>([])
const pendingMerge = ref<any[]>([])
const needsReview = ref<any[]>([])
const deprecated = ref<any[]>([])

const diffModalOpen = ref(false)
const mergeTarget = ref<any>(null)
const originalMd = ref('')
const candidateMd = ref('')
const currentRevision = ref(1)
const merging = ref(false)

async function loadReport(refresh = false) {
  loading.value = true
  try {
    const res = await apiFetch(`/api/reports/validation${refresh ? '?refresh=true' : ''}`)
    violations.value = res.validation?.violations || []
    pendingMerge.value = res.pending_merge || []
    needsReview.value = res.needs_review || []
    deprecated.value = res.deprecated || []
  } catch (e: any) {
    message.error(e.message || '加载校验报告失败')
  } finally {
    loading.value = false
  }
}

async function openMergeModal(row: any) {
  try {
    const doc = await apiFetch(`/api/docs/${encodeURIComponent(row.doc_id)}`)
    mergeTarget.value = row
    originalMd.value = doc.content || ''
    currentRevision.value = doc.meta?.governance?.revision || 1
    if (row.job_id && doc.pending_enhancement_job?.candidate_content) {
      candidateMd.value = doc.pending_enhancement_job.candidate_content
    } else {
      candidateMd.value = doc.proposed_md || doc.content || ''
    }
    diffModalOpen.value = true
  } catch (e: any) {
    message.error(e.message || '加载待合并文档失败')
  }
}

async function submitMerge(action: 'accept_proposed' | 'keep_human' | 'custom') {
  if (!mergeTarget.value) return
  merging.value = true
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(mergeTarget.value.doc_id)}/merge`, {
      method: 'POST',
      body: JSON.stringify({
        expected_revision: currentRevision.value,
        action,
        job_id: mergeTarget.value.job_id || null,
        merged_content: action === 'custom' ? candidateMd.value : null,
      }),
    })
    message.success('合并操作已完成')
    diffModalOpen.value = false
    await loadReport(true)
  } catch (e: any) {
    message.error(e.message || '合并失败')
  } finally {
    merging.value = false
  }
}

async function rerunGovernance(docId: string) {
  try {
    await apiFetch('/api/governance/run', {
      method: 'POST',
      body: JSON.stringify({ doc_id: docId, stage: 'validate' }),
    })
    message.success(`已重跑校验：${docId}`)
    await loadReport(true)
  } catch (e: any) {
    message.error(e.message || '重跑失败')
  }
}

const mergeColumns = [
  { title: 'Doc ID', key: 'doc_id' },
  {
    title: '来源',
    key: 'merge_kind',
    render: (r: any) =>
      h(NTag, { size: 'small', type: r.job_id ? 'info' : 'warning' }, { default: () => (r.job_id ? `Agent (${r.job_id})` : '上游 .proposed') }),
  },
  {
    title: '操作',
    key: 'actions',
    render: (r: any) =>
      h(NButton, { size: 'small', type: 'primary', onClick: () => openMergeModal(r) }, { default: () => 'Diff 合并' }),
  },
]

const violationColumns = [
  { title: 'Doc ID', key: 'doc_id' },
  { title: '规则', key: 'rule', width: 180 },
  { title: '错误信息', key: 'message' },
  {
    title: '操作',
    key: 'actions',
    width: 180,
    render: (r: any) =>
      h(NSpace, null, {
        default: () => [
          h(NButton, { size: 'small', onClick: () => router.push(`/docs/${r.doc_id}`) }, { default: () => '查看' }),
          h(NButton, { size: 'small', type: 'primary', onClick: () => rerunGovernance(r.doc_id) }, { default: () => '重跑校验' }),
        ],
      }),
  },
]

const docColumns = [
  {
    title: '文档',
    key: 'doc_id',
    render: (r: any) =>
      h(NButton, { text: true, type: 'primary', onClick: () => router.push(`/docs/${r.doc_id}`) }, { default: () => r.title || r.doc_id }),
  },
  { title: '分类/场景', key: 'cat', render: (r: any) => `${r.category}/${r.scenario}` },
  { title: '状态', key: 'status' },
  { title: '更新时间', key: 'updated_at' },
]

onMounted(() => loadReport(false))
</script>
