<template>
  <n-config-provider>
    <n-message-provider>
      <n-layout has-sider style="height: 100dvh; overflow: hidden">
        <n-layout-sider
          bordered
          collapse-mode="width"
          :collapsed-width="64"
          :width="216"
          show-trigger
          v-model:collapsed="collapsed"
          class="app-sidebar"
        >
          <nav class="sidebar-nav" aria-label="主导航">
            <router-link to="/catalog" class="brand" aria-label="KnowOps" title="KnowOps">
              {{ collapsed ? 'KO' : 'KnowOps' }}
            </router-link>
            <div v-for="group in navGroups" :key="group.label" class="nav-group" role="group" :aria-label="group.label">
              <div v-if="!collapsed" class="nav-heading">{{ group.label }}</div>
              <router-link
                v-for="item in group.items"
                :key="item.path"
                :to="item.path"
                class="nav-link"
                :class="{ 'is-current': activePath === item.path }"
                :aria-current="activePath === item.path ? 'page' : undefined"
                :aria-label="item.label"
                :title="collapsed ? item.label : undefined"
              >
                {{ collapsed ? item.short : item.label }}
              </router-link>
            </div>
            <div class="nav-settings">
              <router-link
                to="/config"
                class="nav-link"
                :class="{ 'is-current': activePath === '/config' }"
                aria-label="工作区设置"
                :title="collapsed ? '工作区设置' : undefined"
              >
                <span aria-hidden="true">⚙</span>
                <span v-if="!collapsed">工作区设置</span>
              </router-link>
            </div>
          </nav>
        </n-layout-sider>
        <n-layout
          style="height: 100%"
          content-style="display: flex; flex-direction: column; height: 100%; overflow: hidden"
        >
          <n-layout-header
            bordered
            style="flex: 0 0 auto; padding: 10px 20px; display: flex; justify-content: space-between; align-items: center"
          >
            <span style="font-size: 13px; color: #555">
              工作区：<code>{{ wsStore.workspaceRoot || '加载中...' }}</code>
            </span>
            <n-space align="center">
              <n-tooltip trigger="hover" placement="bottom-end">
                <template #trigger>
                  <n-tag size="small" :type="workerTagType" style="cursor: default">
                    {{ workerTagText }}
                  </n-tag>
                </template>
                <div style="font-size: 12px; line-height: 1.5">
                  <template v-if="wsStore.workerSummary.total > 0">
                    <div>
                      在线 Worker：{{ wsStore.workerSummary.total }}（工作中 {{ wsStore.workerSummary.active }} / 空闲 {{ wsStore.workerSummary.idle }}）
                    </div>
                    <div v-for="w in wsStore.workerSummary.workers" :key="w.worker_id" style="color: #d1d5db">
                      <code>{{ w.worker_id }}</code> · {{ w.status }}
                    </div>
                  </template>
                  <template v-else>
                    <div>当前无在线 Worker</div>
                    <div v-if="wsStore.workerHeartbeat" style="color: #d1d5db">
                      最近心跳：<code>{{ wsStore.workerHeartbeat.worker_id }}</code> ({{ wsStore.workerHeartbeat.status }})
                    </div>
                  </template>
                </div>
              </n-tooltip>
            </n-space>
          </n-layout-header>
          <n-layout-content
            style="flex: 1; min-height: 0"
            content-style="padding: 18px 24px; min-height: 100%; box-sizing: border-box"
          >
            <router-view />
          </n-layout-content>
        </n-layout>
      </n-layout>
    </n-message-provider>
  </n-config-provider>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  NConfigProvider,
  NLayout,
  NLayoutContent,
  NLayoutHeader,
  NLayoutSider,
  NMessageProvider,
  NSpace,
  NTag,
  NTooltip,
} from 'naive-ui'
import { useWorkspaceStore } from './stores/workspace'
import { pageTitles } from './router'

const route = useRoute()
const wsStore = useWorkspaceStore()
const collapsed = ref(false)

const navGroups = [
  {
    label: '知识库',
    items: [
      { label: pageTitles.catalog, path: '/catalog', short: '文' },
      { label: pageTitles.search, path: '/search', short: '检' },
      { label: pageTitles.graph, path: '/graph', short: '图' },
      { label: pageTitles.quality, path: '/quality', short: '审' },
    ],
  },
  {
    label: '接入与处理',
    items: [
      { label: pageTitles.sources, path: '/sources', short: '源' },
      { label: pageTitles.jobs, path: '/jobs', short: '任' },
    ],
  },
]

const activePath = computed(() => route.name === 'document' ? '/catalog' : route.path)

const workerTagType = computed<'default' | 'info' | 'success'>(() => {
  const s = wsStore.workerSummary
  if (s.total === 0) return 'default'
  return s.active > 0 ? 'success' : 'info'
})

const workerTagText = computed(() => {
  const s = wsStore.workerSummary
  if (s.total === 0) return 'Worker: 离线'
  if (s.active > 0) return `Worker: ${s.active}/${s.total} 工作中`
  return `Worker: ${s.total} 空闲`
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
.page-shell {
  display: flex;
  flex-direction: column;
  height: calc(100dvh - 88px);
  overflow: hidden;
}
.page-header {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
  margin-bottom: 12px;
}
.page-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
}
.page-tabs {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}
.page-tabs > .n-tabs-nav {
  flex: 0 0 auto;
}
.page-tabs > .n-tabs-pane-wrapper {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}
.page-tabs > .n-tab-pane,
.page-tabs > .n-tabs-pane-wrapper > .n-tab-pane {
  box-sizing: border-box;
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
}
.n-layout-sider.app-sidebar {
  height: 100dvh;
}
.sidebar-nav {
  display: flex;
  flex-direction: column;
  height: 100%;
  box-sizing: border-box;
  padding: 12px 10px;
}
.brand {
  align-items: center;
  color: #17251e;
  display: flex;
  font-size: 22px;
  font-weight: 750;
  height: 48px;
  letter-spacing: -0.04em;
  padding: 0 10px;
  text-decoration: none;
}
.nav-group {
  margin-top: 20px;
}
.nav-heading {
  color: #606a64;
  font-size: 12px;
  padding: 0 10px 6px;
}
.nav-link {
  align-items: center;
  border-radius: 6px;
  color: #303a34;
  display: flex;
  gap: 8px;
  min-height: 40px;
  padding: 0 10px;
  text-decoration: none;
  white-space: nowrap;
}
.nav-link + .nav-link {
  margin-top: 3px;
}
.nav-link:hover {
  background: #f2f5f3;
}
.nav-link.is-current {
  background: #e8f3eb;
  box-shadow: inset 3px 0 #258252;
  color: #17643b;
  font-weight: 650;
}
.nav-settings {
  border-top: 1px solid #ebefed;
  margin-top: auto;
  padding-top: 8px;
}
.n-layout-sider--collapsed .sidebar-nav .nav-link,
.n-layout-sider--collapsed .sidebar-nav .brand {
  justify-content: center;
  padding: 0;
}
.n-layout-sider--collapsed .sidebar-nav .brand {
  font-size: 17px;
}
</style>
