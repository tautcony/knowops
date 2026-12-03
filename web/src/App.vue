<template>
  <n-config-provider>
    <n-message-provider>
      <n-layout has-sider style="min-height: 100vh">
        <n-layout-sider
          bordered
          collapse-mode="width"
          :collapsed-width="64"
          :width="210"
          show-trigger
          v-model:collapsed="collapsed"
        >
          <div style="padding: 16px; font-weight: 700; font-size: 16px; border-bottom: 1px solid #efeff5">
            {{ collapsed ? 'KB' : 'kb-cli 工作台' }}
          </div>
          <n-menu
            :collapsed="collapsed"
            :collapsed-width="64"
            :options="menuOptions"
            :value="activeKey"
            @update:value="(k: string) => router.push(k)"
          />
        </n-layout-sider>
        <n-layout>
          <n-layout-header bordered style="padding: 10px 20px; display: flex; justify-content: space-between; align-items: center">
            <span style="font-size: 13px; color: #555">
              工作区：<code>{{ wsStore.workspaceRoot || '加载中...' }}</code>
            </span>
            <n-space align="center">
              <n-tag size="small" :type="wsStore.workerHeartbeat ? 'success' : 'default'">
                Worker: {{ wsStore.workerHeartbeat ? wsStore.workerHeartbeat.status : '未检测到心跳' }}
              </n-tag>
            </n-space>
          </n-layout-header>
          <n-layout-content style="padding: 18px 24px">
            <router-view />
          </n-layout-content>
        </n-layout>
      </n-layout>
    </n-message-provider>
  </n-config-provider>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NConfigProvider,
  NLayout,
  NLayoutContent,
  NLayoutHeader,
  NLayoutSider,
  NMenu,
  NMessageProvider,
  NSpace,
  NTag,
} from 'naive-ui'
import { useWorkspaceStore } from './stores/workspace'

const route = useRoute()
const router = useRouter()
const wsStore = useWorkspaceStore()
const collapsed = ref(false)

const menuOptions = [
  { label: '数据源同步', key: '/sources' },
  { label: '知识目录与检索', key: '/catalog' },
  { label: '质量与待办', key: '/quality' },
  { label: '萃取任务队列', key: '/jobs' },
  { label: '配置中心', key: '/config' },
]

const activeKey = computed(() => {
  if (route.path.startsWith('/docs/')) return '/catalog'
  return route.path
})

onMounted(() => wsStore.startPolling())
onBeforeUnmount(() => wsStore.stopPolling())
</script>

<style>
body {
  margin: 0;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
}
.page-wrap {
  max-width: 1440px;
  margin: 0 auto;
}
</style>
