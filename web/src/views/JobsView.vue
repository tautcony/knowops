<template>
  <div class="page-wrap">
    <n-h2 style="margin: 0 0 12px">处理任务</n-h2>
    <n-tabs :value="activeTab" type="line" @update:value="selectTab">
      <n-tab-pane name="sync" tab="同步">
        <SyncJobs />
      </n-tab-pane>
      <n-tab-pane name="extraction" tab="知识提炼">
        <ExtractionJobs />
      </n-tab-pane>
      <n-tab-pane name="workers" tab="Worker 集群">
        <WorkerGroups />
      </n-tab-pane>
    </n-tabs>
  </div>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { NH2, NTabPane, NTabs } from 'naive-ui'
import SyncJobs from '../components/SyncJobs.vue'

const ExtractionJobs = defineAsyncComponent(() => import('../components/ExtractionJobs.vue'))
const WorkerGroups = defineAsyncComponent(() => import('../components/WorkerGroups.vue'))
const route = useRoute()
const router = useRouter()
const activeTab = computed(() => {
  if (route.query.tab === 'sync') return 'sync'
  if (route.query.tab === 'workers') return 'workers'
  return 'extraction'
})

function selectTab(tab: string) {
  router.push({ name: 'jobs', query: { tab } })
}
</script>
