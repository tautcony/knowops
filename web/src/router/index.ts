import { createRouter, createWebHistory } from 'vue-router'

export const pageTitles = {
  catalog: '文档',
  search: '检索链路',
  document: '文档详情',
  graph: '关联与图谱',
  quality: '审核与质量',
  sources: '数据源',
  jobs: '处理任务',
  config: '工作区设置',
} as const

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/catalog' },
    { path: '/sources', name: 'sources', component: () => import('../views/SourcesView.vue') },
    { path: '/catalog', name: 'catalog', component: () => import('../views/CatalogView.vue') },
    { path: '/search', name: 'search', component: () => import('../views/SearchView.vue') },
    { path: '/docs/:docId', name: 'document', component: () => import('../views/DocDetailView.vue') },
    { path: '/graph', name: 'graph', component: () => import('../views/GraphView.vue') },
    { path: '/quality', name: 'quality', component: () => import('../views/QualityView.vue') },
    { path: '/jobs', name: 'jobs', component: () => import('../views/JobsView.vue') },
    { path: '/config', name: 'config', component: () => import('../views/ConfigView.vue') },
  ],
})

router.beforeEach((to) => {
  if (to.name === 'config' && to.query.tab === 'sources') {
    return { name: 'sources', query: { tab: 'registry', source: to.query.source }, hash: to.hash, replace: true }
  }
})

router.afterEach((to, _from, failure) => {
  if (failure) return
  const title = pageTitles[to.name as keyof typeof pageTitles]
  document.title = title ? `${title} · KnowOps` : 'KnowOps'
})
