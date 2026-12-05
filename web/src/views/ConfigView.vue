<template>
  <div class="page-wrap page-shell">
    <div class="page-header">
      <n-h2 style="margin: 0">工作区设置</n-h2>
      <n-button @click="saveDialog?.reload()" :loading="loading">刷新磁盘配置</n-button>
    </div>

    <ConfigSaveDialog ref="saveDialog" @reload="loadAllConfigs" />

    <n-tabs v-model:value="activeTab" type="line" class="page-tabs">
      <n-tab-pane name="taxonomy" tab="分类与解析">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.taxonomy?.file_path }}</code></span>
          <n-space>
            <n-input v-model:value="newCategoryKey" size="small" placeholder="新一级分类 Key (如 domain_doc)" style="width: 220px" />
            <n-button size="small" @click="addCategory">新增一级分类</n-button>
            <n-button size="small" type="primary" @click="validateAndPreview('taxonomy', { categories: buildCleanTaxonomy() })">校验并预览 YAML Diff</n-button>
          </n-space>
        </n-space>
        <n-alert v-if="profileSelectOptions.length === 0" type="info" style="margin-bottom: 10px">
          尚未配置知识提炼 Profile，绑定下拉列表为空。
          <n-button text type="primary" @click="activeTab = 'extraction'">前往「提炼配置」新增 Profile</n-button>
        </n-alert>
        <n-alert v-if="Object.keys(taxonomyDraft).length === 0" type="info" style="margin-bottom: 12px">
          当前尚未定义任何一级分类。请在上方输入分类 Key 并点击「新增一级分类」。
        </n-alert>
        <n-tabs v-else v-model:value="activeCategoryTab" type="card" animated>
          <n-tab-pane
            v-for="(catVal, catKey) in taxonomyDraft"
            :key="catKey"
            :name="String(catKey)"
            :tab="`${catVal.label || catKey} (${catKey})`"
          >
            <n-card size="small" style="margin-bottom: 12px">
              <template #header>
                <n-space justify="space-between" align="center">
                  <span>一级分类：<code>{{ catKey }}</code></span>
                  <n-space size="small">
                    <n-input
                      v-model:value="newScenarioKey"
                      size="tiny"
                      placeholder="新场景 Key (如 api_spec)"
                      style="width: 180px"
                    />
                    <n-button size="tiny" @click="addScenario(String(catKey))">+ 新增场景</n-button>
                    <n-button size="tiny" type="error" @click="deleteCategory(String(catKey))">删除分类</n-button>
                  </n-space>
                </n-space>
              </template>
              <n-form label-placement="left" label-width="140" size="small" style="margin-bottom: 8px">
                <n-form-item>
                  <template #label><FieldLabel label="分类显示名称" yaml-key="label" /></template>
                  <n-input v-model:value="catVal.label" placeholder="如 代码类 / 产品类文档" style="max-width: 360px" />
                </n-form-item>
              </n-form>

              <n-alert v-if="Object.keys(catVal.scenarios || {}).length === 0" type="info" style="margin-bottom: 8px">
                该分类下暂无二级场景，可在右上角输入场景 Key 新增。
              </n-alert>

              <n-card
                v-for="(scnVal, scnKey) in (catVal.scenarios || {})"
                :key="scnKey"
                size="small"
                embedded
                style="margin-bottom: 10px"
              >
                <template #header>
                  <n-space align="center" justify="space-between">
                    <span><strong>{{ scnVal.label || scnKey }}</strong> (<code>{{ catKey }}/{{ scnKey }}</code>)</span>
                    <n-button size="tiny" type="error" @click="deleteScenario(String(catKey), String(scnKey))">删除场景</n-button>
                  </n-space>
                </template>
                <n-form label-placement="left" label-width="160" size="small">
                  <n-form-item>
                    <template #label><FieldLabel label="场景名称" yaml-key="label" /></template>
                    <n-input v-model:value="scnVal.label" placeholder="如 JAVA / 总体架构图" />
                  </n-form-item>
                  <n-form-item>
                    <template #label><FieldLabel label="默认解析器" yaml-key="parser" /></template>
                    <n-select
                      v-model:value="scnVal.parser"
                      filterable
                      tag
                      clearable
                      placeholder="选择或输入解析器"
                      :options="parserSelectOptions"
                    />
                  </n-form-item>
                  <n-form-item>
                    <template #label><FieldLabel label="提炼 Profile" yaml-key="extraction_profile" /></template>
                    <n-select
                      v-model:value="scnVal.extraction_profile"
                      clearable
                      placeholder="绑定提炼 Profile（可选）"
                      :options="profileSelectOptions"
                    />
                  </n-form-item>
                  <n-form-item>
                    <template #label><FieldLabel label="CodeGraph 启用" yaml-key="codegraph_enabled" /></template>
                    <n-switch v-model:value="scnVal.codegraph_enabled" />
                  </n-form-item>
                  <n-form-item>
                    <template #label><FieldLabel label="模板路径" yaml-key="template" /></template>
                    <n-input v-model:value="scnVal.template" placeholder="如 templates/doc_code.md" />
                  </n-form-item>
                  <n-form-item>
                    <template #label><FieldLabel label="默认数据源类型" yaml-key="default_source_types" /></template>
                    <n-select
                      v-model:value="scnVal.default_source_types"
                      multiple
                      clearable
                      placeholder="可选：git / local_dir / upload"
                      :options="sourceTypeSelectOptions"
                    />
                  </n-form-item>
                  <n-form-item>
                    <template #label><FieldLabel label="格式解析规则" yaml-key="parsers" /></template>
                    <div style="width: 100%">
                      <div
                        v-for="(rule, rIdx) in (scnVal.parsers || [])"
                        :key="rIdx"
                        style="display: flex; gap: 8px; align-items: center; margin-bottom: 6px"
                      >
                        <n-input
                          :value="Array.isArray(rule.formats) ? rule.formats.join(', ') : ''"
                          @update:value="(val: string) => updateScenarioRuleFormats(rule, val)"
                          placeholder="扩展名，逗号分隔如 .md, .txt"
                          style="flex: 1.3; min-width: 180px"
                        />
                        <n-select
                          v-model:value="rule.parser"
                          filterable
                          tag
                          placeholder="解析器"
                          :options="parserSelectOptions"
                          style="flex: 1; min-width: 160px"
                        />
                        <n-button size="tiny" type="error" @click="scnVal.parsers.splice(rIdx, 1)">删除</n-button>
                      </div>
                      <n-button size="tiny" @click="addScenarioParserRule(scnVal)">+ 新增格式规则</n-button>
                    </div>
                  </n-form-item>
                </n-form>
              </n-card>
            </n-card>
          </n-tab-pane>
        </n-tabs>
      </n-tab-pane>

      <n-tab-pane name="extraction" tab="提炼配置">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.workspace?.file_path }}</code></span>
          <n-space>
            <n-input v-model:value="newProfileId" size="small" placeholder="新 Profile ID (如 project-knowledge)" style="width: 230px" />
            <n-button size="small" @click="addProfile">新增 Profile</n-button>
            <n-button size="small" type="primary" @click="validateAndPreview('workspace', { extraction: buildExtractionPatch() })">校验并预览 YAML Diff</n-button>
          </n-space>
        </n-space>
        <n-form label-placement="left" label-width="140" size="small" style="margin-bottom: 12px">
          <n-form-item>
            <template #label><FieldLabel label="最大并发任务数" yaml-key="extraction.max_concurrent_jobs" /></template>
            <n-input-number v-model:value="extractionDraft.max_concurrent_jobs" :min="1" />
          </n-form-item>
        </n-form>
        <n-alert v-if="Object.keys(extractionDraft.profiles).length === 0" type="info" style="margin-bottom: 12px">
          当前尚未定义任何知识提炼 Profile。请在上方输入 Profile ID 并点击「新增 Profile」。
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
                <n-form-item>
                  <template #label><FieldLabel label="Agent 类型" yaml-key="agent" /></template>
                  <n-select
                    v-model:value="prof.agent"
                    :options="[
                      { label: 'acp (ACP JSON-RPC，默认)', value: 'acp' },
                      { label: 'pi (Pi CLI)', value: 'pi' },
                      { label: 'icode (iCode CLI)', value: 'icode' },
                    ]"
                    @update:value="(v: any) => onAgentChange(prof, v)"
                  />
                </n-form-item>
                <n-form-item v-if="prof.agent === 'icode'">
                  <template #label><FieldLabel label="iCode Agent 档案" yaml-key="agent_profile" /></template>
                  <n-input v-model:value="prof.agent_profile" placeholder="icode run -a 的取值，留空默认 Code（可选 Explore / General / QA 或自定义档案）" />
                </n-form-item>
                <n-form-item required>
                  <template #label><FieldLabel label="Agent 启动命令" yaml-key="agent_bin" /></template>
                  <n-input
                    v-model:value="prof.agent_bin"
                    :placeholder="agentBinPlaceholder(prof.agent)"
                  />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Provider" yaml-key="provider" /></template>
                  <n-input v-model:value="prof.provider" placeholder="可选，如 deepseek / openai（留空由 Model 自动匹配）" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Model" yaml-key="model" /></template>
                  <div style="width: 100%">
                    <n-input
                      v-model:value="prof.model"
                      :placeholder="prof.agent === 'icode' ? 'iCode model list 中的档案 id 或名称，如 156319b07d50；留空用当前激活档案' : '如 deepseek-flash 或 openai/gpt-4o-mini'"
                    />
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
                <n-form-item>
                  <template #label><FieldLabel label="Thinking 级别" yaml-key="thinking" /></template>
                  <n-select
                    v-model:value="prof.thinking"
                    :options="thinkingOptions"
                    placeholder="默认（不传 --thinking）"
                  />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Skills" yaml-key="skills" /></template>
                  <n-select v-model:value="prof.skills" multiple :options="skillSelectOptions" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="工具白名单" yaml-key="tools" /></template>
                  <n-input v-model:value="prof.tools" placeholder="可选，如 read,bash,edit,write（留空使用 Agent 默认工具）" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="超时时间 (秒)" yaml-key="timeout_sec" /></template>
                  <n-input-number v-model:value="prof.timeout_sec" :min="30" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="最大尝试次数" yaml-key="max_attempts" /></template>
                  <n-input-number v-model:value="prof.max_attempts" :min="1" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="单 Profile 并发" yaml-key="max_concurrency" /></template>
                  <n-input-number v-model:value="prof.max_concurrency" :min="1" clearable placeholder="可选，继承全局最大并发" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="系统提示词" yaml-key="system_prompt" /></template>
                  <MonacoEditor v-model="prof.system_prompt" language="markdown" height="140px" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="任务启动提示词" yaml-key="prompt" /></template>
                  <MonacoEditor v-model="prof.prompt" language="markdown" height="160px" />
                </n-form-item>
              </n-form>
            </n-card>
          </n-tab-pane>
        </n-tabs>
      </n-tab-pane>

      <n-tab-pane name="runtime" tab="检索与 Web">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.workspace?.file_path }}</code></span>
          <n-button size="small" type="primary" @click="validateAndPreview('workspace', runtimeDraft)">校验并预览 YAML Diff</n-button>
        </n-space>
        <n-form label-placement="left" label-width="160" size="small" style="max-width: 640px">
          <n-h4>Web 服务</n-h4>
          <n-form-item>
            <template #label><FieldLabel label="默认端口" yaml-key="web.port" /></template>
            <n-input-number v-model:value="runtimeDraft.web.port" :min="1" :max="65535" />
          </n-form-item>
          <n-h4>检索默认参数</n-h4>
          <n-form-item>
            <template #label><FieldLabel label="包含待审核" yaml-key="search.include_needs_review" /></template>
            <n-switch v-model:value="runtimeDraft.search.include_needs_review" />
          </n-form-item>
          <n-form-item>
            <template #label><FieldLabel label="允许将关联标记为已审阅" yaml-key="graph.allow_draft_unlock" /></template>
            <n-switch v-model:value="runtimeDraft.graph.allow_draft_unlock" />
          </n-form-item>
          <n-h4>同步与流水线</n-h4>
          <n-form-item>
            <template #label><FieldLabel label="同步分块大小" yaml-key="pipeline.chunk_size" /></template>
            <n-input-number v-model:value="runtimeDraft.pipeline.chunk_size" :min="1" :max="5000" />
          </n-form-item>
        </n-form>
      </n-tab-pane>

      <n-tab-pane name="skills" tab="提炼 Skills">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span style="font-size: 13px; color: #6b7280">
            工作区自定义 <code>skills/extraction/*/SKILL.md</code> 可按产品情况新增与编辑；继承自当前项目或内置合约的 Skills 为只读。
          </span>
          <n-space size="small">
            <n-input
              v-model:value="newSkillId"
              size="small"
              placeholder="新 Skill ID (如 product-domain-rules)"
              style="width: 240px"
            />
            <n-button size="small" type="primary" @click="createSkill">+ 新建 Skill</n-button>
            <n-button size="small" @click="loadSkills" :loading="skillsLoading">刷新</n-button>
          </n-space>
        </n-space>

        <div style="display: grid; grid-template-columns: 300px minmax(0, 1fr); gap: 14px; align-items: start">
          <n-card size="small" title="Skills 列表" style="max-height: 620px; overflow-y: auto; min-width: 0">
            <n-list v-if="skillsList.length > 0" size="small" hoverable clickable>
              <n-list-item
                v-for="sk in skillsList"
                :key="sk.skill_id"
                :style="selectedSkillId === sk.skill_id ? 'background: rgba(24, 160, 88, 0.08); border-radius: 4px' : ''"
                @click="selectSkill(sk)"
              >
                <div style="display: flex; justify-content: space-between; align-items: flex-start; gap: 6px">
                  <span style="font-weight: 500; font-size: 13px; min-width: 0; word-break: break-all">{{ sk.skill_id }}</span>
                  <n-tag
                    size="tiny"
                    style="flex-shrink: 0"
                    :type="sk.editable ? 'success' : sk.origin === 'builtin' ? 'info' : 'default'"
                  >
                    {{ sk.editable ? '工作区' : sk.origin === 'builtin' ? '内置只读' : '项目只读' }}
                  </n-tag>
                </div>
                <div v-if="sk.description" style="font-size: 12px; color: #6b7280; margin-top: 2px">
                  {{ sk.description }}
                </div>
              </n-list-item>
            </n-list>
            <div v-else style="font-size: 12px; color: #9ca3af">暂无可用 Skills</div>
          </n-card>

          <n-card v-if="selectedSkill" size="small" style="min-width: 0; overflow: hidden">
            <template #header>
              <n-space justify="space-between" align="center">
                <span>
                  <code>{{ selectedSkill.skill_id }}</code>
                  <span style="font-size: 12px; color: #6b7280; margin-left: 8px">{{ selectedSkill.path }}</span>
                </span>
                <n-space size="small">
                  <n-tag
                    size="small"
                    :type="selectedSkill.editable ? 'success' : 'warning'"
                  >
                    {{ selectedSkill.editable ? '可编辑 (工作区)' : '继承只读' }}
                  </n-tag>
                  <n-button
                    v-if="selectedSkill.editable"
                    size="small"
                    type="primary"
                    :loading="skillSaving"
                    @click="saveSelectedSkill"
                  >
                    保存 Skill
                  </n-button>
                  <n-button
                    v-if="selectedSkill.editable"
                    size="small"
                    type="error"
                    :loading="skillSaving"
                    @click="deleteSelectedSkill"
                  >
                    删除
                  </n-button>
                </n-space>
              </n-space>
            </template>
            <n-alert v-if="!selectedSkill.editable" type="info" style="margin-bottom: 10px">
              该 Skill 继承自{{ selectedSkill.origin === 'builtin' ? '内置默认合约' : '当前打开的项目 (.agents/skills 或 .claude/skills)' }}，为只读状态，不可在此编辑或删除。
            </n-alert>
            <MonacoEditor
              v-model="skillDraftContent"
              language="markdown"
              :read-only="!selectedSkill.editable"
              height="520px"
            />
          </n-card>
          <n-card v-else size="small">
            <div style="font-size: 13px; color: #9ca3af">请从左侧选择一个 Skill 查看或编辑</div>
          </n-card>
        </div>
      </n-tab-pane>

      <n-tab-pane name="pricing" tab="模型定价">
        <ModelPricingSettings />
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

  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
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
  NList,
  NListItem,
  NModal,
  NSelect,
  NSpace,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'
import FieldLabel from '../components/FieldLabel.vue'
import ConfigSaveDialog from '../components/ConfigSaveDialog.vue'
import ModelPricingSettings from '../components/ModelPricingSettings.vue'
import MonacoEditor from '../components/MonacoEditor.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const loading = ref(false)
const saveDialog = ref<InstanceType<typeof ConfigSaveDialog> | null>(null)
const configReady = ref(false)
const activeTab = ref(String(route.query.tab || 'taxonomy'))
const states = reactive<Record<string, any>>({})
const taxonomyDraft = ref<Record<string, any>>({})
const extractionDraft = reactive<{ max_concurrent_jobs: number; profiles: Record<string, any> }>({
  max_concurrent_jobs: 1,
  profiles: {},
})
const runtimeDraft = reactive<any>({
  web: { port: 8765 },
  search: { include_needs_review: true },
  graph: { allow_draft_unlock: true },
  pipeline: { chunk_size: 50 },
})

const profileSelectOptions = computed(() =>
  Object.keys(extractionDraft.profiles || {}).map((p) => ({ label: p, value: p })),
)
const skillSelectOptions = computed(() => {
  const merged = new Set<string>(states.workspace?.options?.skills || [])
  for (const sk of skillsList.value) {
    merged.add(sk.skill_id)
  }
  return Array.from(merged)
    .sort()
    .map((s) => ({ label: s, value: s }))
})

const skillsList = ref<any[]>([])
const skillsLoading = ref(false)
const skillSaving = ref(false)
const selectedSkillId = ref('')
const skillDraftContent = ref('')
const newSkillId = ref('')
const selectedSkill = computed(() => skillsList.value.find((s) => s.skill_id === selectedSkillId.value) || null)

function selectSkill(sk: any) {
  selectedSkillId.value = sk.skill_id
  skillDraftContent.value = sk.content || ''
}

async function loadSkills() {
  skillsLoading.value = true
  try {
    const res = await apiFetch('/api/extraction/skills')
    skillsList.value = res.skills || []
    if (skillsList.value.length > 0) {
      const cur = skillsList.value.find((s) => s.skill_id === selectedSkillId.value) || skillsList.value[0]
      selectSkill(cur)
    } else {
      selectedSkillId.value = ''
      skillDraftContent.value = ''
    }
  } catch (e: any) {
    message.error(e.message || '加载 Skills 失败')
  } finally {
    skillsLoading.value = false
  }
}

async function createSkill() {
  const sid = newSkillId.value.trim()
  if (!sid) {
    message.warning('请输入新 Skill ID')
    return
  }
  const template = `---\nname: ${sid}\ndescription: 产品定制提炼规则说明\n---\n\n# ${sid}\n\n在此编写适用于当前产品/领域的知识提炼规范与输出要求。\n`
  skillSaving.value = true
  try {
    await apiFetch(`/api/extraction/skills/${encodeURIComponent(sid)}`, {
      method: 'PUT',
      body: JSON.stringify({ content: template }),
    })
    newSkillId.value = ''
    message.success(`已创建 Skill: ${sid}`)
    selectedSkillId.value = sid
    await loadSkills()
  } catch (e: any) {
    message.error(e.message || '创建 Skill 失败')
  } finally {
    skillSaving.value = false
  }
}

async function saveSelectedSkill() {
  if (!selectedSkill.value || !selectedSkill.value.editable) return
  skillSaving.value = true
  try {
    await apiFetch(`/api/extraction/skills/${encodeURIComponent(selectedSkill.value.skill_id)}`, {
      method: 'PUT',
      body: JSON.stringify({ content: skillDraftContent.value }),
    })
    message.success(`已保存 Skill: ${selectedSkill.value.skill_id}`)
    await loadSkills()
  } catch (e: any) {
    message.error(e.message || '保存 Skill 失败')
  } finally {
    skillSaving.value = false
  }
}

async function deleteSelectedSkill() {
  if (!selectedSkill.value || !selectedSkill.value.editable) return
  const sid = selectedSkill.value.skill_id
  skillSaving.value = true
  try {
    await apiFetch(`/api/extraction/skills/${encodeURIComponent(sid)}`, { method: 'DELETE' })
    message.success(`已删除 Skill: ${sid}`)
    selectedSkillId.value = ''
    await loadSkills()
  } catch (e: any) {
    message.error(e.message || '删除 Skill 失败')
  } finally {
    skillSaving.value = false
  }
}
const parserSelectOptions = computed(() => {
  const fromApi: string[] = states.taxonomy?.options?.parsers || states.workspace?.options?.parsers || []
  const defaults = [
    'text', 'code_java', 'code_python', 'code_js_ts', 'code_sql', 'code_shell', 'code_pkg_prc', 'code_generic',
    'doc_office', 'doc_table', 'doc_api', 'doc_diagram',
    'log_pattern', 'config_kv', 'test_excel', 'test_issue',
    'release_log', 'release_artifact', 'release_scan',
  ]
  const merged = Array.from(new Set([...fromApi, ...defaults])).sort()
  return merged.map((p) => ({ label: p, value: p }))
})
const sourceTypeSelectOptions = [
  { label: 'git', value: 'git' },
  { label: 'local_dir', value: 'local_dir' },
  { label: 'upload', value: 'upload' },
]
const activeCategoryTab = ref(route.query.category !== undefined ? String(route.query.category) : '')
const newCategoryKey = ref('')
const newScenarioKey = ref('')

async function loadAllConfigs() {
  loading.value = true
  try {
    const [ws, tax] = await Promise.all([
      apiFetch('/api/config/workspace'),
      apiFetch('/api/config/taxonomy'),
    ])
    states.workspace = ws
    states.taxonomy = tax

    const rawTax = JSON.parse(JSON.stringify(tax.data?.categories || {}))
    for (const ck of Object.keys(rawTax)) {
      const cv = rawTax[ck] || {}
      if (!cv.scenarios || typeof cv.scenarios !== 'object') {
        cv.scenarios = {}
      }
      for (const sk of Object.keys(cv.scenarios)) {
        const sv = cv.scenarios[sk] || {}
        sv.codegraph_enabled = Boolean(sv.codegraph_enabled)
        if (!Array.isArray(sv.parsers)) {
          sv.parsers = []
        }
        if (!Array.isArray(sv.default_source_types)) {
          sv.default_source_types = []
        }
        cv.scenarios[sk] = sv
      }
      rawTax[ck] = cv
    }
    taxonomyDraft.value = rawTax
    const catKeys = Object.keys(rawTax)
    if (!activeCategoryTab.value || !rawTax[activeCategoryTab.value]) {
      activeCategoryTab.value = catKeys[0] || ''
    }

    const enh = ws.data?.extraction || {}
    extractionDraft.max_concurrent_jobs = enh.max_concurrent_jobs || 1
    const rawProfiles = JSON.parse(JSON.stringify(enh.profiles || {}))
    for (const pid of Object.keys(rawProfiles)) {
      const p = rawProfiles[pid] || {}
      p.agent = p.agent || 'acp'
      p.agent_bin = p.agent_bin || defaultAgentBin(p.agent)
      p.agent_profile = p.agent_profile || ''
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
    runtimeDraft.search.include_needs_review = ws.data?.search?.include_needs_review ?? true
    runtimeDraft.graph.allow_draft_unlock = ws.data?.graph?.allow_draft_unlock ?? true
    Object.assign(runtimeDraft.pipeline, { chunk_size: 50, ...(ws.data?.pipeline || {}) })
    configReady.value = true
    syncRouteQuery()
  } catch (e: any) {
    message.error(e.message || '加载配置失败')
  } finally {
    loading.value = false
  }
}

function addCategory() {
  const key = newCategoryKey.value.trim()
  if (!key) {
    message.warning('请输入一级分类 Key')
    return
  }
  if (taxonomyDraft.value[key]) {
    message.warning(`分类 "${key}" 已存在`)
    return
  }
  taxonomyDraft.value[key] = {
    label: key,
    scenarios: {},
  }
  activeCategoryTab.value = key
  newCategoryKey.value = ''
}

function deleteCategory(catKey: string) {
  delete taxonomyDraft.value[catKey]
  if (activeCategoryTab.value === catKey) {
    activeCategoryTab.value = Object.keys(taxonomyDraft.value)[0] || ''
  }
}

function addScenario(catKey: string) {
  const cat = taxonomyDraft.value[catKey]
  if (!cat) return
  const key = newScenarioKey.value.trim()
  if (!key) {
    message.warning('请输入二级场景 Key')
    return
  }
  if (!cat.scenarios) cat.scenarios = {}
  if (cat.scenarios[key]) {
    message.warning(`场景 "${catKey}/${key}" 已存在`)
    return
  }
  cat.scenarios[key] = {
    label: key,
    parser: 'text',
    parsers: [],
    codegraph_enabled: false,
    template: '',
    default_source_types: [],
    extraction_profile: null,
  }
  newScenarioKey.value = ''
}

function deleteScenario(catKey: string, scnKey: string) {
  const cat = taxonomyDraft.value[catKey]
  if (!cat?.scenarios) return
  delete cat.scenarios[scnKey]
}

function addScenarioParserRule(scnVal: any) {
  if (!Array.isArray(scnVal.parsers)) {
    scnVal.parsers = []
  }
  scnVal.parsers.push({ formats: ['.md'], parser: scnVal.parser || 'text' })
}

function updateScenarioRuleFormats(rule: any, val: string) {
  rule.formats = val
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
}

function buildCleanTaxonomy() {
  const out: Record<string, any> = {}
  for (const [ck, cv] of Object.entries(taxonomyDraft.value || {})) {
    const cleanScenarios: Record<string, any> = {}
    for (const [sk, rawSv] of Object.entries((cv as any)?.scenarios || {})) {
      const sv: any = { ...(rawSv as any) }
      if (!sv.extraction_profile) delete sv.extraction_profile
      if (!sv.template) delete sv.template
      if (!sv.codegraph_enabled) delete sv.codegraph_enabled
      if (!Array.isArray(sv.parsers) || sv.parsers.length === 0) {
        delete sv.parsers
      } else {
        sv.parsers = sv.parsers
          .filter((r: any) => (r.formats && r.formats.length > 0) || r.parser)
          .map((r: any) => ({ formats: r.formats || [], parser: r.parser || 'text' }))
        if (sv.parsers.length === 0) delete sv.parsers
      }
      if (!Array.isArray(sv.default_source_types) || sv.default_source_types.length === 0) {
        delete sv.default_source_types
      }
      cleanScenarios[sk] = sv
    }
    out[ck] = {
      label: (cv as any)?.label || ck,
      scenarios: cleanScenarios,
    }
  }
  return out
}

const newProfileId = ref('')
const activeProfileTab = ref(route.query.profile !== undefined ? String(route.query.profile) : '')

function syncRouteQuery() {
  if (!configReady.value || route.name !== 'config') return
  const query: Record<string, string> = { tab: activeTab.value }
  if (query.tab === 'taxonomy' && activeCategoryTab.value) {
    query.category = activeCategoryTab.value
  } else if (query.tab === 'extraction' && activeProfileTab.value) {
    query.profile = activeProfileTab.value
  }
  const cur = route.query
  const same =
    String(cur.tab || '') === (query.tab || '') &&
    String(cur.category || '') === (query.category || '') &&
    String(cur.profile || '') === (query.profile || '')
  if (!same) {
    router.replace({ query })
  }
}

watch([activeTab, activeCategoryTab, activeProfileTab], () => {
  syncRouteQuery()
})

watch(
  () => route.query,
  (q) => {
    if (q.tab && String(q.tab) !== activeTab.value) {
      activeTab.value = String(q.tab)
    }
    if (q.category !== undefined && String(q.category) !== activeCategoryTab.value) {
      activeCategoryTab.value = String(q.category)
    }
    if (q.profile !== undefined && String(q.profile) !== activeProfileTab.value) {
      activeProfileTab.value = String(q.profile)
    }
  },
)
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
  if (prof.agent === 'icode') {
    // iCode resolves -m against its own model profiles; provider is not a CLI flag.
    prof.provider = ''
    prof.model = m.model
    return
  }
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

const AGENT_BIN_DEFAULTS: Record<string, string> = {
  acp: 'pi-acp',
  pi: 'pi',
  icode: 'icode',
}

function defaultAgentBin(agent: string) {
  return AGENT_BIN_DEFAULTS[agent || 'acp'] || AGENT_BIN_DEFAULTS.acp
}

function agentBinPlaceholder(agent: string) {
  if (agent === 'acp') return '必填，如 pi-acp 或 npx -y @agentclientprotocol/codex-acp'
  if (agent === 'icode') return '必填，如 /Users/me/Tools/icode（只填可执行文件，不要带 run 子命令）'
  return '必填，如 pi'
}

function onAgentChange(prof: any, next: string) {
  // 启动命令是必填项：切换 Agent 类型时，若为空或仍是上一个类型的默认值，则换成新类型的默认命令
  const known = Object.values(AGENT_BIN_DEFAULTS)
  const current = String(prof.agent_bin || '').trim()
  if (!current || known.includes(current)) {
    prof.agent_bin = defaultAgentBin(next)
  }
  if (next !== 'icode') {
    prof.agent_profile = ''
  } else if (!String(prof.agent_profile || '').trim()) {
    prof.agent_profile = 'Code'
  }
  prof.agent = next
}

function buildCleanProfile(p: any) {
  const out: Record<string, any> = {
    agent: p.agent || 'acp',
    agent_bin: p.agent_bin?.trim() || defaultAgentBin(p.agent || 'acp'),
    model: p.model || '',
    skills: Array.isArray(p.skills) ? p.skills : ['extract-project-knowledge', 'verify-source-evidence'],
    timeout_sec: p.timeout_sec ?? 1800,
    max_attempts: p.max_attempts ?? 3,
    prompt: p.prompt ?? '',
  }
  if (p.agent_profile?.trim()) out.agent_profile = p.agent_profile.trim()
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
    agent_bin: defaultAgentBin('acp'),
    agent_profile: '',
    provider: '',
    model: 'deepseek-flash',
    thinking: '',
    tools: '',
    system_prompt: '',
    prompt: '',
    skills: ['extract-project-knowledge', 'verify-source-evidence'],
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

function validateAndPreview(configId: 'workspace' | 'taxonomy', patch: unknown) {
  return saveDialog.value?.preview(configId, states[configId]?.config_revision, patch)
}

onMounted(() => {
  loadAllConfigs()
  loadSkills()
})
</script>
