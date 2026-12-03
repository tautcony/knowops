import { createRouter, createWebHistory } from 'vue-router'

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/catalog' },
    { path: '/sources', component: () => import('../views/SourcesView.vue') },
    { path: '/catalog', component: () => import('../views/CatalogView.vue') },
    { path: '/docs/:docId', component: () => import('../views/DocDetailView.vue') },
    { path: '/quality', component: () => import('../views/QualityView.vue') },
    { path: '/jobs', component: () => import('../views/JobsView.vue') },
    { path: '/config', component: () => import('../views/ConfigView.vue') },
  ],
})
