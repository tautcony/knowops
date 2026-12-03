import { defineStore } from 'pinia'
import { ref } from 'vue'
import { apiFetch } from '../api/client'

export interface WorkerHeartbeat {
  worker_id: string
  status: string
  active_job_id?: string | null
  last_heartbeat_at: string
}

export const useWorkspaceStore = defineStore('workspace', () => {
  const workspaceRoot = ref('')
  const workerHeartbeat = ref<WorkerHeartbeat | null>(null)
  const healthy = ref(false)
  let timer: number | null = null

  async function refreshHealth() {
    try {
      const res = await apiFetch<{ ok: boolean; workspace_root: string; worker_heartbeat: WorkerHeartbeat | null }>('/api/health')
      healthy.value = res.ok
      workspaceRoot.value = res.workspace_root
      workerHeartbeat.value = res.worker_heartbeat
    } catch {
      healthy.value = false
    }
  }

  function startPolling(intervalMs = 8000) {
    if (timer !== null) return
    refreshHealth()
    timer = window.setInterval(refreshHealth, intervalMs)
  }

  function stopPolling() {
    if (timer !== null) {
      window.clearInterval(timer)
      timer = null
    }
  }

  return { workspaceRoot, workerHeartbeat, healthy, refreshHealth, startPolling, stopPolling }
})
