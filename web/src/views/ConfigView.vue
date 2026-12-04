<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">工作区 YAML 配置中心</n-h2>
      <n-button @click="loadAllConfigs" :loading="loading">刷新磁盘配置</n-button>
    </n-space>

    <n-alert v-if="conflictState" type="error" closable style="margin-bottom: 12px" @close="conflictState = null">
      配置冲突（409）：{{ conflictState.message }}。当前表单草稿已保留，可先对比磁盘最新版本后再保存。
      <n-button text type="primary" style="margin-left: 8px" @click="loadAllConfigs">放弃草稿并加载磁盘最新</n-button>
    </n-alert>

    <n-tabs v-model:value="activeTab" type="line">
      <!-- Tab 1: Sources -->
      <n-tab-pane name="sources" tab="数据源 (kb/sources/registry.yaml)">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.sources?.file_path }}</code> | Revision: <code>{{ states.sources?.config_revision?.slice(0, 12) }}</code></span>
          <n-space>
            <n-button size="small" @click="addSourceEntry">新增数据源</n-button>
            <n-button size="small" type="primary" @click="validateAndPreview('sources', { sources: sourcesDraft })">校验并预览 YAML Diff</n-button>
          </n-space>
        </n-space>
        <n-card v-for="(src, idx) in sourcesDraft" :key="idx" size="small" style="margin-bottom: 10px">
          <n-space justify="space-between" align="center" style="margin-bottom: 8px">
            <strong>#{{ idx + 1 }} {{ src.source_id || '(未命名)' }}</strong>
            <n-button size="tiny" type="error" @click="sourcesDraft.splice(idx, 1)">删除</n-button>
          </n-space>
          <n-form label-placement="left" label-width="140" size="small">
            <n-form-item label="ID (source_id)"><n-input v-model:value="src.source_id" /></n-form-item>
            <n-form-item label="类型 (source_type)">
              <n-select v-model:value="src.source_type" :options="['git', 'local_dir', 'upload'].map((v) => ({ label: v, value: v }))" />
            </n-form-item>
            <n-form-item v-if="src.source_type === 'git'" label="Git URL"><n-input v-model:value="src.url" /></n-form-item>
            <n-form-item v-if="src.source_type === 'git'" label="Branch"><n-input v-model:value="src.branch" /></n-form-item>
            <n-form-item v-if="src.source_type !== 'git'" :label="src.source_type === 'upload' ? '上传目录' : '本地路径'">
              <n-input
                v-model:value="src.path"
                :placeholder="src.source_type === 'upload' ? `默认 kb/sources/files/${src.source_id || '<source_id>'}` : ''"
              />
            </n-form-item>
            <n-form-item label="凭据引用 (auth_env)"><n-input v-model:value="src.auth_env" placeholder="如 KB_GIT_TOKEN" /></n-form-item>
            <n-form-item label="路径映射">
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

      <!-- Tab 2: Taxonomy -->
      <n-tab-pane name="taxonomy" tab="知识类型与解析 (rules/taxonomy.yaml)">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.taxonomy?.file_path }}</code> | Revision: <code>{{ states.taxonomy?.config_revision?.slice(0, 12) }}</code></span>
          <n-button size="small" type="primary" @click="validateAndPreview('taxonomy', { categories: taxonomyDraft })">校验并预览 YAML Diff</n-button>
        </n-space>
        <n-alert v-if="profileSelectOptions.length === 0" type="info" style="margin-bottom: 10px">
          尚未配置知识萃取 Profile，绑定下拉列表为空。
          <n-button text type="primary" @click="activeTab = 'extraction'">前往「Agent 知识萃取」新增 Profile</n-button>
        </n-alert>
        <n-card v-for="(catVal, catKey) in taxonomyDraft" :key="catKey" :title="`${catVal.label || catKey} (${catKey})`" size="small" style="margin-bottom: 10px">
          <div v-for="(scnVal, scnKey) in catVal.scenarios" :key="scnKey" style="border-bottom: 1px solid #f0f0f0; padding: 8px 0">
            <n-space align="center" justify="space-between">
              <span><strong>{{ scnVal.label || scnKey }}</strong> (<code>{{ catKey }}/{{ scnKey }}</code>)</span>
              <n-space align="center">
                <span>Parser: <code>{{ scnVal.parser || '-' }}</code></span>
                <n-select
                  v-model:value="scnVal.extraction_profile"
                  clearable
                  placeholder="绑定萃取 Profile"
                  style="width: 200px"
                  size="small"
                  :options="profileSelectOptions"
                />
              </n-space>
            </n-space>
          </div>
        </n-card>
      </n-tab-pane>

      <!-- Tab 3: Extraction Profiles -->
      <n-tab-pane name="extraction" tab="Agent 知识萃取 (kb-cli.yaml)">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.workspace?.file_path }}</code> | Revision: <code>{{ states.workspace?.config_revision?.slice(0, 12) }}</code></span>
          <n-space>
            <n-input v-model:value="newProfileId" size="small" placeholder="新 Profile ID (如 project-knowledge)" style="width: 230px" />
            <n-button size="small" @click="addProfile">新增 Profile</n-button>
            <n-button size="small" type="primary" @click="validateAndPreview('workspace', { extraction: buildExtractionPatch() })">校验并预览 YAML Diff</n-button>
          </n-space>
        </n-space>
        <n-form label-placement="left" label-width="140" size="small" style="margin-bottom: 12px">
          <n-form-item label="最大并发任务数">
            <n-input-number v-model:value="extractionDraft.max_concurrent_jobs" :min="1" />
          </n-form-item>
        </n-form>
        <n-alert v-if="Object.keys(extractionDraft.profiles).length === 0" type="info" style="margin-bottom: 12px">
          当前尚未定义任何知识萃取 Profile。请在上方输入 Profile ID 并点击「新增 Profile」。
        </n-alert>
        <n-tabs
          v-else
          v-model:value="activeProfileTab"
          type="card"
          animated
        >
          <n-tab-pane
            v-for="(prof, pid) in extractionDraft.profiles"
            :key="pid"
            :name="String(pid)"
            :tab="String(pid)"
          >
            <n-card size="small">
              <template #header>
                <n-space align="center" justify="space-between">
                  <span>Profile: <code>{{ pid }}</code></span>
                  <n-space size="small">
                    <n-button
                      size="tiny"
                      type="info"
                      :loading="Boolean(verifyingPid[String(pid)])"
                      @click="verifyProfile(String(pid))"
                    >
                      可用性检查
                    </n-button>
                    <n-button size="tiny" type="error" @click="deleteProfile(String(pid))">删除</n-button>
                  </n-space>
                </n-space>
              </template>
              <n-form label-placement="left" label-width="160" size="small">
                <n-form-item label="Agent 类型">
                  <n-select
                    v-model:value="prof.agent"
                    :options="[{ label: 'acp (ACP JSON-RPC，默认)', value: 'acp' }, { label: 'pi (Pi CLI)', value: 'pi' }]"
                  />
                </n-form-item>
                <n-form-item label="Agent 启动命令 (可选)">
                  <n-input
                    v-model:value="prof.agent_bin"
                    :placeholder="prof.agent === 'acp' ? '如 pi-acp 或 npx -y @agentclientprotocol/codex-acp' : '留空默认使用 KB_PI_BIN 或 pi'"
                  />
                </n-form-item>
                <n-form-item label="Provider (可选)">
                  <n-input v-model:value="prof.provider" placeholder="如 deepseek / openai（留空则由 Model 自动匹配）" />
                </n-form-item>
                <n-form-item label="Model">
                  <div style="width: 100%">
                    <n-input v-model:value="prof.model" placeholder="如 deepseek-flash 或 openai/gpt-4o-mini" />
                    <n-space
                      v-if="verifyResults[String(pid)]?.available_models?.length"
                      size="small"
                      style="margin-top: 6px"
                    >
                      <span style="font-size: 12px; opacity: 0.75">已检测到模型：</span>
                      <n-tag
                        v-for="m in verifyResults[String(pid)].available_models"
                        :key="`${m.provider}/${m.model}`"
                        size="small"
                        style="cursor: pointer"
                        @click="applyDetectedModel(prof, m)"
                      >
                        {{ m.provider ? `${m.provider}/${m.model}` : m.model }}
                      </n-tag>
                    </n-space>
                  </div>
                </n-form-item>
                <n-form-item label="Thinking 级别">
                  <n-select
                    v-model:value="prof.thinking"
                    :options="thinkingOptions"
                    placeholder="默认（不传 --thinking）"
                  />
                </n-form-item>
                <n-form-item label="Skills">
                  <n-select v-model:value="prof.skills" multiple :options="skillSelectOptions" />
                </n-form-item>
                <n-form-item label="工具白名单 (可选)">
                  <n-input v-model:value="prof.tools" placeholder="如 read,bash,edit,write（留空使用 Agent 默认工具）" />
                </n-form-item>
                <n-form-item label="Timeout (sec)"><n-input-number v-model:value="prof.timeout_sec" :min="30" /></n-form-item>
                <n-form-item label="Max Attempts"><n-input-number v-model:value="prof.max_attempts" :min="1" /></n-form-item>
                <n-form-item label="单 Profile 并发 (可选)">
                  <n-input-number v-model:value="prof.max_concurrency" :min="1" clearable placeholder="继承全局最大并发" />
                </n-form-item>
                <n-form-item label="系统提示词 (system_prompt)">
                  <MonacoEditor v-model="prof.system_prompt" language="markdown" height="140px" />
                </n-form-item>
                <n-form-item label="任务启动提示词 (prompt)">
                  <MonacoEditor v-model="prof.prompt" language="markdown" height="160px" />
                </n-form-item>
              </n-form>
            </n-card>
          </n-tab-pane>
        </n-tabs>
      </n-tab-pane>

      <!-- Tab 4: Search / Web -->
      <n-tab-pane name="runtime" tab="检索与 Web (kb-cli.yaml)">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.workspace?.file_path }}</code> | Revision: <code>{{ states.workspace?.config_revision?.slice(0, 12) }}</code></span>
          <n-button size="small" type="primary" @click="validateAndPreview('workspace', runtimeDraft)">校验并预览 YAML Diff</n-button>
        </n-space>
        <n-form label-placement="left" label-width="160" size="small" style="max-width: 640px">
          <n-h4>Web 服务</n-h4>
          <n-form-item label="默认端口 (web.port)">
            <n-input-number v-model:value="runtimeDraft.web.port" :min="1" :max="65535" />
          </n-form-item>
          <n-h4>检索默认参数</n-h4>
          <n-form-item label="默认状态 (default_status)">
            <n-input v-model:value="runtimeDraft.search.default_status" />
          </n-form-item>
          <n-form-item label="包含待审核 (include_needs_review)">
            <n-switch v-model:value="runtimeDraft.search.include_needs_review" />
          </n-form-item>
        </n-form>
      </n-tab-pane>
    </n-tabs>

    <n-modal v-model:show="verifyModalOpen" preset="card" :title="`可用性校验结果 (${verifyModalPid})`" style="width: 90vw; max-width: 860px">
      <div v-if="activeVerifyResult" style="max-height: 70vh; overflow-y: auto">
        <n-alert :type="activeVerifyResult.ok ? 'success' : 'error'" style="margin-bottom: 12px">
          <n-space vertical size="small">
            <div v-for="(label, key) in { agent: 'Agent 可用性', model: '模型可用性', skills: 'Skill 加载', prompts: '提示词注入' }" :key="key">
              <n-tag size="small" :type="checkTagType(activeVerifyResult.checks?.[key]?.status)">
                {{ label }}: {{ activeVerifyResult.checks?.[key]?.status }}
              </n-tag>
              <span style="margin-left: 8px; font-size: 13px">{{ activeVerifyResult.checks?.[key]?.message }}</span>
            </div>
          </n-space>
        </n-alert>

        <div v-if="activeVerifyResult.available_models?.length" style="margin-bottom: 12px">
          <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">检测到可选模型（点击回填到当前 Profile）：</div>
          <n-space size="small">
            <n-tag
              v-for="m in activeVerifyResult.available_models"
              :key="`modal-${m.provider}/${m.model}`"
              size="small"
              type="info"
              style="cursor: pointer"
              @click="applyDetectedModelAndNotify(verifyModalPid, m)"
            >
              {{ m.provider ? `${m.provider}/${m.model}` : m.model }}
            </n-tag>
          </n-space>
        </div>

        <div v-if="activeVerifyResult.checks?.skills?.loaded?.length" style="margin-bottom: 12px">
          <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">已加载 Skills：</div>
          <div v-for="sk in activeVerifyResult.checks.skills.loaded" :key="sk.skill_id" style="font-size: 12px; margin-bottom: 4px">
            <code>{{ sk.skill_id }}</code> [{{ sk.source }}] → <code>{{ sk.path }}</code> ({{ sk.lines }} 行)
          </div>
        </div>

        <div v-if="activeVerifyResult.checks?.prompts?.command_preview" style="margin-bottom: 12px">
          <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">命令预览：</div>
          <pre style="margin: 0; padding: 10px; background: rgba(0, 0, 0, 0.05); border-radius: 4px; font-size: 12px; white-space: pre-wrap; word-break: break-all">{{ activeVerifyResult.checks?.prompts?.command_preview }}</pre>
        </div>

        <div v-if="activeVerifyResult.checks?.prompts?.rendered_prompt_preview">
          <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">任务提示词预览：</div>
          <pre style="margin: 0; padding: 10px; background: rgba(0, 0, 0, 0.05); border-radius: 4px; font-size: 12px; white-space: pre-wrap; word-break: break-word">{{ activeVerifyResult.checks?.prompts?.rendered_prompt_preview }}</pre>
        </div>
      </div>
      <template #footer>
        <n-space justify="end">
          <n-button type="primary" @click="verifyModalOpen = false">关闭</n-button>
        </n-space>
      </template>
    </n-modal>

    <n-modal v-model:show="previewOpen" preset="card" :title="`YAML 变更预览 (${previewConfigId})`" style="width: 90vw; max-width: 1180px">
      <n-alert v-if="previewResult?.errors?.length" type="error" style="margin-bottom: 10px">
        <div v-for="(err, i) in previewResult.errors" :key="i">{{ err.field }}: {{ err.message }}</div>
      </n-alert>
      <n-alert v-else type="success" style="margin-bottom: 10px">
        校验通过。生效范围：{{ JSON.stringify(previewResult?.effective_scope || {}) }}
      </n-alert>
      <MonacoDiffEditor
        v-if="previewOpen"
        :original="previewResult?.original_yaml || ''"
        :modified="previewResult?.proposed_yaml || ''"
        language="yaml"
        :read-only="true"
        height="460px"
      />
      <template #footer>
        <n-space justify="end">
          <n-button @click="previewOpen = false">取消</n-button>
          <n-button
            type="primary"
            :disabled="!previewResult?.valid"
            :loading="saving"
            @click="confirmSaveConfig"
          >
            确认写入磁盘
          </n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NForm,
  NFormItem,
  NH2,
  NH4,
  NInput,
  NInputNumber,
  NModal,
  NSelect,
  NSpace,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from 'naive-ui'
import { ApiError, apiFetch } from '../api/client'
import MonacoDiffEditor from '../components/MonacoDiffEditor.vue'
import MonacoEditor from '../components/MonacoEditor.vue'

const route = useRoute()
const message = useMessage()
const loading = ref(false)
const saving = ref(false)
const activeTab = ref(String(route.query.tab || 'sources'))
const states = reactive<Record<string, any>>({})
const conflictState = ref<any>(null)

const sourcesDraft = ref<any[]>([])
const taxonomyDraft = ref<Record<string, any>>({})
const extractionDraft = reactive<{ max_concurrent_jobs: number; profiles: Record<string, any> }>({
  max_concurrent_jobs: 1,
  profiles: {},
})
const runtimeDraft = reactive<any>({
  web: { port: 8765 },
  search: { default_status: 'published', include_needs_review: true },
})

const previewOpen = ref(false)
const previewConfigId = ref<'workspace' | 'sources' | 'taxonomy'>('sources')
const previewPatch = ref<any>(null)
const previewResult = ref<any>(null)

const profileSelectOptions = computed(() =>
  Object.keys(extractionDraft.profiles || {}).map((p) => ({ label: p, value: p })),
)
const docTypeSelectOptions = computed(() => {
  const groups: Array<{ type: 'group'; label: string; key: string; children: Array<{ label: string; value: string }> }> = []
  for (const [ck, cv] of Object.entries(taxonomyDraft.value || {})) {
    const catLabel = (cv as any)?.label || ck
    const children: Array<{ label: string; value: string }> = []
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
const skillSelectOptions = computed(() =>
  (states.workspace?.options?.skills || []).map((s: string) => ({ label: s, value: s })),
)

async function loadAllConfigs() {
  loading.value = true
  conflictState.value = null
  try {
    const [ws, src, tax] = await Promise.all([
      apiFetch('/api/config/workspace'),
      apiFetch('/api/config/sources'),
      apiFetch('/api/config/taxonomy'),
    ])
    states.workspace = ws
    states.sources = src
    states.taxonomy = tax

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
      return normalized
    })
    taxonomyDraft.value = JSON.parse(JSON.stringify(tax.data?.categories || {}))

    const enh = ws.data?.extraction || {}
    extractionDraft.max_concurrent_jobs = enh.max_concurrent_jobs || 1
    const rawProfiles = JSON.parse(JSON.stringify(enh.profiles || {}))
    for (const pid of Object.keys(rawProfiles)) {
      const p = rawProfiles[pid] || {}
      p.agent = p.agent || 'acp'
      p.agent_bin = p.agent_bin || ''
      p.provider = p.provider || ''
      p.thinking = p.thinking || ''
      p.tools = p.tools || ''
      p.system_prompt = p.system_prompt || ''
      p.prompt = p.prompt ?? p.startup_prompt ?? ''
      p.max_concurrency = p.max_concurrency ?? null
      delete p.startup_prompt
      rawProfiles[pid] = p
    }
    extractionDraft.profiles = rawProfiles
    const profileIds = Object.keys(rawProfiles)
    if (!activeProfileTab.value || !rawProfiles[activeProfileTab.value]) {
      activeProfileTab.value = profileIds[0] || ''
    }

    Object.assign(runtimeDraft.web, { port: 8765, ...(ws.data?.web || {}) })
    Object.assign(runtimeDraft.search, { default_status: 'published', include_needs_review: true, ...(ws.data?.search || {}) })
  } catch (e: any) {
    message.error(e.message || '加载配置失败')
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
    source_type: 'local_dir',
    path: '',
    path_mappings: [{ glob: '**/*.md', doc_type: firstDefaultDocType() }],
  })
}

function addPathMapping(src: any) {
  if (!Array.isArray(src.path_mappings)) {
    src.path_mappings = []
  }
  src.path_mappings.push({ glob: '**/*.md', doc_type: firstDefaultDocType() })
}

const newProfileId = ref('')
const activeProfileTab = ref('')
const verifyResults = reactive<Record<string, any>>({})
const verifyingPid = reactive<Record<string, boolean>>({})
const verifyModalOpen = ref(false)
const verifyModalPid = ref('')
const activeVerifyResult = computed(() => (verifyModalPid.value ? verifyResults[verifyModalPid.value] || null : null))
const thinkingOptions = [
  { label: '默认（不指定）', value: '' },
  { label: 'off', value: 'off' },
  { label: 'minimal', value: 'minimal' },
  { label: 'low', value: 'low' },
  { label: 'medium', value: 'medium' },
  { label: 'high', value: 'high' },
  { label: 'xhigh', value: 'xhigh' },
  { label: 'max', value: 'max' },
]

function checkTagType(status: string): 'success' | 'warning' | 'error' | 'info' {
  if (status === 'ok') return 'success'
  if (status === 'warning') return 'warning'
  if (status === 'error') return 'error'
  return 'info'
}

function applyDetectedModel(prof: any, m: { provider: string; model: string }) {
  prof.provider = m.provider
  prof.model = m.model
}

function applyDetectedModelAndNotify(pid: string, m: { provider: string; model: string }) {
  const prof = extractionDraft.profiles[pid]
  if (!prof) return
  applyDetectedModel(prof, m)
  const label = m.provider ? `${m.provider}/${m.model}` : m.model
  message.success(`已将模型设置为 ${label}`)
}

function buildCleanProfile(p: any) {
  const out: Record<string, any> = {
    agent: p.agent || 'acp',
    model: p.model || '',
    skills: Array.isArray(p.skills) ? p.skills : [],
    timeout_sec: p.timeout_sec ?? 1800,
    max_attempts: p.max_attempts ?? 3,
    prompt: p.prompt ?? '',
  }
  if (p.agent_bin?.trim()) out.agent_bin = p.agent_bin.trim()
  if (p.provider?.trim()) out.provider = p.provider.trim()
  if (p.thinking?.trim()) out.thinking = p.thinking.trim()
  if (p.tools?.trim()) out.tools = p.tools.trim()
  if (p.system_prompt?.trim()) out.system_prompt = p.system_prompt
  if (p.max_concurrency != null) out.max_concurrency = p.max_concurrency
  return out
}

function buildExtractionPatch() {
  const cleanProfiles: Record<string, any> = {}
  for (const [pid, p] of Object.entries(extractionDraft.profiles || {})) {
    cleanProfiles[pid] = buildCleanProfile(p)
  }
  return {
    max_concurrent_jobs: extractionDraft.max_concurrent_jobs,
    profiles: cleanProfiles,
  }
}

async function verifyProfile(pid: string) {
  const prof = extractionDraft.profiles[pid]
  if (!prof) return
  verifyingPid[pid] = true
  try {
    const res = await apiFetch('/api/config/extraction/verify', {
      method: 'POST',
      body: JSON.stringify({
        profile_id: pid,
        profile: buildCleanProfile(prof),
      }),
    })
    verifyResults[pid] = res
    verifyModalPid.value = pid
    verifyModalOpen.value = true
    if (res.ok) {
      message.success(`Profile "${pid}" 可用性检查通过`)
    } else {
      message.warning(`Profile "${pid}" 检查发现问题，请查看详情`)
    }
  } catch (e: any) {
    message.error(e.message || '可用性检查失败')
  } finally {
    verifyingPid[pid] = false
  }
}

function addProfile() {
  const candidate = newProfileId.value.trim() || `profile-${Object.keys(extractionDraft.profiles).length + 1}`
  if (extractionDraft.profiles[candidate]) {
    message.warning(`Profile "${candidate}" 已存在`)
    return
  }
  extractionDraft.profiles[candidate] = {
    agent: 'acp',
    agent_bin: '',
    provider: '',
    model: 'deepseek-flash',
    thinking: '',
    tools: '',
    system_prompt: '',
    prompt: '',
    skills: [],
    timeout_sec: 1800,
    max_attempts: 3,
    max_concurrency: null,
  }
  activeProfileTab.value = candidate
  newProfileId.value = ''
}

function deleteProfile(pid: string) {
  delete extractionDraft.profiles[pid]
  delete verifyResults[pid]
  if (activeProfileTab.value === pid) {
    activeProfileTab.value = Object.keys(extractionDraft.profiles)[0] || ''
  }
}

async function validateAndPreview(configId: 'workspace' | 'sources' | 'taxonomy', patch: any) {
  previewConfigId.value = configId
  previewPatch.value = patch
  try {
    previewResult.value = await apiFetch(`/api/config/${configId}/validate`, {
      method: 'POST',
      body: JSON.stringify({
        expected_config_revision: states[configId]?.config_revision,
        patch,
      }),
    })
    previewOpen.value = true
  } catch (e: any) {
    message.error(e.message || '校验失败')
  }
}

async function confirmSaveConfig() {
  saving.value = true
  try {
    const cid = previewConfigId.value
    const res = await apiFetch(`/api/config/${cid}`, {
      method: 'PATCH',
      body: JSON.stringify({
        expected_config_revision: states[cid]?.config_revision,
        patch: previewPatch.value,
      }),
    })
    message.success(`已保存 ${res.file_path} (Rev ${String(res.config_revision).slice(0, 8)})`)
    previewOpen.value = false
    await loadAllConfigs()
  } catch (e: any) {
    previewOpen.value = false
    if (e instanceof ApiError && e.status === 409) {
      conflictState.value = e.detail
    } else {
      message.error(e.message || '保存失败')
    }
  } finally {
    saving.value = false
  }
}

onMounted(loadAllConfigs)
</script>
