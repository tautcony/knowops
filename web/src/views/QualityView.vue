<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">审核与质量</n-h2>
      <n-space>
        <n-button @click="loadReport(true)" :loading="loading">重新校验</n-button>
      </n-space>
    </n-space>

    <n-tabs v-model:value="activeTab" type="line">
      <n-tab-pane name="pending_merge" :tab="`待合并 (${pendingMerge.length})`">
        <n-data-table size="small" :columns="mergeColumns" :data="pendingMerge" :loading="loading" :scroll-x="820" />
      </n-tab-pane>
      <n-tab-pane name="needs_review" :tab="`待复核 (${needsReview.length})`">
        <n-data-table size="small" :columns="docColumns" :data="needsReview" :loading="loading" :scroll-x="860" />
      </n-tab-pane>
      <n-tab-pane name="violations" :tab="`校验报错 (${violations.length})`">
        <n-data-table size="small" :columns="violationColumns" :data="violations" :loading="loading" :scroll-x="900" />
      </n-tab-pane>
      <n-tab-pane name="deprecated" :tab="`已废弃 (${deprecated.length})`">
        <n-data-table size="small" :columns="docColumns" :data="deprecated" :loading="loading" :scroll-x="860" />
      </n-tab-pane>
    </n-tabs>

    <n-modal :show="diffModalOpen" preset="card" :title="`审核候选稿：${mergeTarget?.docId || ''}`" style="width: 92vw; max-width: 1280px" @update:show="(show) => { if (!show) closeMerge() }">
      <n-alert v-if="jobQuery && !mergeTarget?.jobId" type="warning" style="margin-bottom: 10px">
        这篇文档有上游变更。处理本次变更后将打开知识提炼候选稿。
      </n-alert>
      <n-alert v-else-if="mergeTarget?.jobId" type="info" style="margin-bottom: 10px">
        知识提炼候选稿（任务 ID: {{ mergeTarget.jobId }}）。左侧为当前提炼结果，右侧可编辑。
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
          <n-button :disabled="merging" @click="closeMerge">取消</n-button>
          <n-button @click="submitMerge('keep_human')" :loading="merging">保留人工</n-button>
          <n-button type="info" @click="submitMerge('custom')" :loading="merging">保存右侧手工合并</n-button>
          <n-button type="primary" @click="submitMerge('accept_proposed')" :loading="merging">采纳候选</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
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
const route = useRoute()
const message = useMessage()
const loading = ref(false)
const violations = ref<any[]>([])
const pendingMerge = ref<any[]>([])
const needsReview = ref<any[]>([])
const deprecated = ref<any[]>([])
const activeTab = ref('pending_merge')

const diffModalOpen = ref(false)
const mergeTarget = ref<{ docId: string; jobId: string | null } | null>(null)
const originalMd = ref('')
const candidateMd = ref('')
const currentRevision = ref(1)
const merging = ref(false)
const docQuery = computed(() => route.name === 'quality' && typeof route.query.doc === 'string' ? route.query.doc : '')
const jobQuery = computed(() => route.name === 'quality' && typeof route.query.job === 'string' ? route.query.job : '')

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

async function loadMergeFromRoute() {
  const docId = docQuery.value
  const jobId = jobQuery.value
  diffModalOpen.value = false
  if (!docId) return
  activeTab.value = 'pending_merge'
  try {
    const doc = await apiFetch(`/api/docs/${encodeURIComponent(docId)}`)
    if (docId !== docQuery.value || jobId !== jobQuery.value) return

    if (doc.proposed_md != null || doc.proposed_meta != null) {
      mergeTarget.value = { docId, jobId: null }
      originalMd.value = doc.content ?? ''
      candidateMd.value = doc.proposed_md ?? originalMd.value
    } else if (jobId && doc.pending_extraction_job?.job_id === jobId && doc.pending_extraction_job.candidate_content != null) {
      mergeTarget.value = { docId, jobId }
      originalMd.value = doc.extraction_md ?? ''
      candidateMd.value = doc.pending_extraction_job.candidate_content
    } else {
      message.warning('该候选稿已处理或无法获取')
      return
    }
    currentRevision.value = doc.meta?.governance?.revision || 1
    diffModalOpen.value = true
  } catch (error) {
    if (docId === docQuery.value && jobId === jobQuery.value) {
      message.error(error instanceof Error ? error.message : '加载待合并文档失败')
    }
  }
}

function closeMerge() {
  if (merging.value) return
  diffModalOpen.value = false
  router.replace({ query: { ...route.query, doc: undefined, job: undefined } })
}

async function submitMerge(action: 'accept_proposed' | 'keep_human' | 'custom') {
  const target = mergeTarget.value
  if (!target || merging.value) return
  merging.value = true
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(target.docId)}/merge`, {
      method: 'POST',
      body: JSON.stringify({
        expected_revision: currentRevision.value,
        action,
        job_id: target.jobId,
        merged_content: action === 'custom' ? candidateMd.value : null,
      }),
    })
    message.success('合并操作已完成')
    if (target.docId !== docQuery.value) return
    if (jobQuery.value && !target.jobId) await loadMergeFromRoute()
    else await router.replace({ query: { ...route.query, doc: undefined, job: undefined } })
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
  { title: 'Doc ID', key: 'doc_id', minWidth: 240, ellipsis: { tooltip: true } },
  {
    title: '来源',
    key: 'merge_kind',
    width: 200,
    render: (r: any) =>
      h(NTag, { size: 'small', type: r.job_id ? 'info' : 'warning' }, { default: () => (r.job_id ? `Agent (${r.job_id})` : '上游 .proposed') }),
  },
  {
    title: '操作',
    key: 'actions',
    width: 140,
    render: (r: any) =>
      h(NButton, {
        size: 'small',
        type: 'primary',
        onClick: () => router.push({ name: 'quality', query: { doc: r.doc_id, job: r.job_id || undefined } }),
      }, { default: () => '审核候选稿' }),
  },
]

const violationColumns = [
  { title: 'Doc ID', key: 'doc_id', minWidth: 200, ellipsis: { tooltip: true } },
  { title: '规则', key: 'rule', width: 180, ellipsis: { tooltip: true } },
  { title: '错误信息', key: 'message', minWidth: 240, ellipsis: { tooltip: true } },
  {
    title: '操作',
    key: 'actions',
    width: 180,
    render: (r: any) =>
      h(NSpace, { wrap: false }, {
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
    minWidth: 240,
    ellipsis: { tooltip: true },
    render: (r: any) =>
      h(
        'a',
        {
          href: 'javascript:void(0)',
          title: r.title || r.doc_id,
          style: 'display: block; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #18a058; text-decoration: none; line-height: 1.6; vertical-align: middle;',
          onClick: (e: Event) => {
            e.preventDefault()
            router.push(`/docs/${r.doc_id}`)
          },
        },
        r.title || r.doc_id,
      ),
  },
  { title: '分类/场景', key: 'cat', width: 200, ellipsis: { tooltip: true }, render: (r: any) => `${r.category}/${r.scenario}` },
  { title: '状态', key: 'status', width: 110 },
  { title: '更新时间', key: 'updated_at', width: 190 },
]

onMounted(() => loadReport(false))
watch([docQuery, jobQuery], loadMergeFromRoute, { immediate: true })
</script>
