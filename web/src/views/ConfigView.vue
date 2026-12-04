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
          <span>文件：<code>{{ states.sources?.file_path }}</code></span>
          <n-space>
            <n-button size="small" @click="addSourceEntry">新增数据源</n-button>
            <n-button size="small" type="primary" @click="validateAndPreview('sources', { sources: buildCleanSources() })">校验并预览 YAML Diff</n-button>
          </n-space>
        </n-space>
        <n-alert v-if="sourcesDraft.length === 0" type="info" style="margin-bottom: 12px">
          当前尚未配置任何数据源。请点击上方「新增数据源」开始配置。
        </n-alert>
        <n-tabs v-else v-model:value="activeSourceTab" type="card" animated>
          <n-tab-pane
            v-for="(src, idx) in sourcesDraft"
            :key="idx"
            :name="String(idx)"
            :tab="`${src.source_id || '(未命名)'} (${src.source_type || 'git'})`"
          >
            <n-card size="small">
              <template #header>
                <n-space justify="space-between" align="center">
                  <strong>#{{ idx + 1 }} {{ src.source_id || '(未命名)' }}</strong>
                  <n-button size="tiny" type="error" @click="deleteSourceEntry(idx)">删除</n-button>
                </n-space>
              </template>
              <n-form label-placement="left" label-width="150" size="small">
                <n-form-item>
                  <template #label><FieldLabel label="数据源 ID" yaml-key="source_id" /></template>
                  <n-input v-model:value="src.source_id" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="数据源类型" yaml-key="source_type" /></template>
                  <n-select
                    v-model:value="src.source_type"
                    :options="[
                      { label: 'git (Git 仓库)', value: 'git' },
                      { label: 'local_dir (本地目录)', value: 'local_dir' },
                      { label: 'upload (上传文件)', value: 'upload' },
                    ]"
                  />
                </n-form-item>
                <template v-if="src.source_type === 'git'">
                  <n-form-item>
                    <template #label><FieldLabel label="Git 仓库来源" yaml-key="url / path" /></template>
                    <n-radio-group
                      v-model:value="src._git_mode"
                      size="small"
                      @update:value="(val: 'remote' | 'local') => onGitModeChange(src, val)"
                    >
                      <n-radio-button value="remote">远程 Git URL</n-radio-button>
                      <n-radio-button value="local">本地 Git 仓库路径</n-radio-button>
                    </n-radio-group>
                  </n-form-item>
                  <template v-if="src._git_mode === 'local'">
                    <n-form-item>
                      <template #label><FieldLabel label="本地 Git 路径" yaml-key="path" /></template>
                      <n-input v-model:value="src.path" placeholder="如 /Users/you/repos/my-project（需包含 .git 目录）" />
                    </n-form-item>
                    <n-form-item>
                      <template #label><FieldLabel label="Branch / Ref" yaml-key="branch" /></template>
                      <n-input v-model:value="src.branch" placeholder="可选，留空默认使用当前 HEAD" />
                    </n-form-item>
                  </template>
                  <template v-else>
                    <n-form-item>
                      <template #label><FieldLabel label="Git URL" yaml-key="url" /></template>
                      <n-input v-model:value="src.url" placeholder="如 https://github.com/org/repo.git 或 git@..." />
                    </n-form-item>
                    <n-form-item>
                      <template #label><FieldLabel label="Branch" yaml-key="branch" /></template>
                      <n-input v-model:value="src.branch" placeholder="默认 main" />
                    </n-form-item>
                    <n-form-item>
                      <template #label><FieldLabel label="凭据引用" yaml-key="auth_env" /></template>
                      <n-input v-model:value="src.auth_env" placeholder="可选，如 KB_GIT_TOKEN" />
                    </n-form-item>
                  </template>
                </template>
                <n-form-item v-else>
                  <template #label>
                    <FieldLabel :label="src.source_type === 'upload' ? '上传目录' : '本地路径'" yaml-key="path" />
                  </template>
                  <n-input
                    v-model:value="src.path"
                    :placeholder="src.source_type === 'upload' ? `默认 kb/sources/files/${src.source_id || '<source_id>'}` : '如 /Users/you/docs'"
                  />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="遵循 .gitignore" yaml-key="respect_gitignore" /></template>
                  <n-switch v-model:value="src.respect_gitignore" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="排除规则" yaml-key="exclude" /></template>
                  <div style="width: 100%">
                    <n-dynamic-tags v-model:value="src.exclude" />
                    <div style="font-size: 12px; color: #9ca3af; margin-top: 4px">
                      支持 Glob 模式，如 <code>web/static/**</code>、<code>dist/**</code>、<code>**/__pycache__/**</code>
                    </div>
                  </div>
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="路径映射" yaml-key="path_mappings" /></template>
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
        </n-tabs>
      </n-tab-pane>

      <!-- Tab 2: Taxonomy -->
      <n-tab-pane name="taxonomy" tab="知识类型与解析 (rules/taxonomy.yaml)">
        <n-space justify="space-between" align="center" style="margin-bottom: 10px">
          <span>文件：<code>{{ states.taxonomy?.file_path }}</code></span>
          <n-space>
            <n-input v-model:value="newCategoryKey" size="small" placeholder="新一级分类 Key (如 domain_doc)" style="width: 220px" />
            <n-button size="small" @click="addCategory">新增一级分类</n-button>
            <n-button size="small" type="primary" @click="validateAndPreview('taxonomy', { categories: buildCleanTaxonomy() })">校验并预览 YAML Diff</n-button>
          </n-space>
        </n-space>
        <n-alert v-if="profileSelectOptions.length === 0" type="info" style="margin-bottom: 10px">
          尚未配置知识萃取 Profile，绑定下拉列表为空。
          <n-button text type="primary" @click="activeTab = 'extraction'">前往「Agent 知识萃取」新增 Profile</n-button>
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
                    <template #label><FieldLabel label="萃取 Profile" yaml-key="extraction_profile" /></template>
                    <n-select
                      v-model:value="scnVal.extraction_profile"
                      clearable
                      placeholder="绑定萃取 Profile（可选）"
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

      <!-- Tab 3: Extraction Profiles -->
      <n-tab-pane name="extraction" tab="Agent 知识萃取 (kb-cli.yaml)">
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
                <n-form-item>
                  <template #label><FieldLabel label="Agent 类型" yaml-key="agent" /></template>
                  <n-select
                    v-model:value="prof.agent"
                    :options="[{ label: 'acp (ACP JSON-RPC，默认)', value: 'acp' }, { label: 'pi (Pi CLI)', value: 'pi' }]"
                  />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Agent 启动命令" yaml-key="agent_bin" /></template>
                  <n-input
                    v-model:value="prof.agent_bin"
                    :placeholder="prof.agent === 'acp' ? '可选，如 pi-acp 或 npx -y @agentclientprotocol/codex-acp' : '可选，留空默认使用 KB_PI_BIN 或 pi'"
                  />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Provider" yaml-key="provider" /></template>
                  <n-input v-model:value="prof.provider" placeholder="可选，如 deepseek / openai（留空由 Model 自动匹配）" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="Model" yaml-key="model" /></template>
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

      <!-- Tab 4: Search / Web -->
      <n-tab-pane name="runtime" tab="检索与 Web (kb-cli.yaml)">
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
            <template #label><FieldLabel label="默认状态" yaml-key="search.default_status" /></template>
            <n-input v-model:value="runtimeDraft.search.default_status" />
          </n-form-item>
          <n-form-item>
            <template #label><FieldLabel label="包含待审核" yaml-key="search.include_needs_review" /></template>
            <n-switch v-model:value="runtimeDraft.search.include_needs_review" />
          </n-form-item>
        </n-form>
      </n-tab-pane>

      <!-- Tab 5: Extraction Skills -->
      <n-tab-pane name="skills" tab="萃取 Skills">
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
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NDynamicTags,
  NForm,
  NFormItem,
  NH2,
  NH4,
  NInput,
  NInputNumber,
  NList,
  NListItem,
  NModal,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from 'naive-ui'
import { ApiError, apiFetch } from '../api/client'
import FieldLabel from '../components/FieldLabel.vue'
import MonacoDiffEditor from '../components/MonacoDiffEditor.vue'
import MonacoEditor from '../components/MonacoEditor.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()
const loading = ref(false)
const saving = ref(false)
const configReady = ref(false)
const activeTab = ref(String(route.query.tab || 'sources'))
const states = reactive<Record<string, any>>({})
const conflictState = ref<any>(null)

const sourcesDraft = ref<any[]>([])
const activeSourceTab = ref(route.query.source !== undefined ? String(route.query.source) : '0')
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
    if (ck === 'code') {
      children.push({ label: '自动按后缀识别代码类型 (code/auto)', value: 'code/auto' })
    }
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
  const template = `---\nname: ${sid}\ndescription: 产品定制萃取规则说明\n---\n\n# ${sid}\n\n在此编写适用于当前产品/领域的知识萃取规范与输出要求。\n`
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
      if (!Array.isArray(normalized.exclude)) {
        normalized.exclude = []
      }
      normalized.respect_gitignore = normalized.respect_gitignore !== false
      normalized._git_mode = normalized.source_type === 'git' && normalized.path && !normalized.url ? 'local' : 'remote'
      return normalized
    })
    if (sourcesDraft.value.length === 0) {
      activeSourceTab.value = ''
    } else {
      const idx = Number(activeSourceTab.value)
      if (Number.isNaN(idx) || idx < 0 || idx >= sourcesDraft.value.length) {
        activeSourceTab.value = '0'
      }
    }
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
    configReady.value = true
    syncRouteQuery()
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
    source_type: 'git',
    _git_mode: 'local',
    path: '',
    url: '',
    branch: '',
    respect_gitignore: true,
    exclude: [],
    path_mappings: [{ glob: '**/*', doc_type: firstDefaultDocType() }],
  })
  activeSourceTab.value = String(sourcesDraft.value.length - 1)
}

function deleteSourceEntry(idx: number) {
  sourcesDraft.value.splice(idx, 1)
  if (sourcesDraft.value.length === 0) {
    activeSourceTab.value = ''
    return
  }
  const current = Number(activeSourceTab.value)
  if (Number.isNaN(current) || current >= sourcesDraft.value.length) {
    activeSourceTab.value = String(sourcesDraft.value.length - 1)
  } else if (current > idx) {
    activeSourceTab.value = String(current - 1)
  }
}

function onGitModeChange(src: any, mode: 'remote' | 'local') {
  if (mode === 'local') {
    src.url = ''
    src.auth_env = ''
  } else {
    src.path = ''
  }
}

function buildCleanSources() {
  return sourcesDraft.value.map((raw: any) => {
    const clean = { ...raw }
    const gitMode = clean._git_mode
    delete clean._git_mode
    if (clean.source_type === 'git') {
      if (gitMode === 'local') {
        if (!clean.url) delete clean.url
        if (!clean.auth_env) delete clean.auth_env
        if (!clean.branch) delete clean.branch
      } else {
        if (!clean.path) delete clean.path
      }
    } else {
      delete clean.url
      delete clean.branch
      delete clean.auth_env
      if (clean.source_type === 'upload' && !clean.path && clean.source_id) {
        clean.path = `kb/sources/files/${clean.source_id}`
      }
    }
    if (clean.respect_gitignore !== false) {
      delete clean.respect_gitignore
    }
    if (!Array.isArray(clean.exclude) || clean.exclude.length === 0) {
      delete clean.exclude
    } else {
      clean.exclude = clean.exclude.map((s: string) => String(s).trim()).filter(Boolean)
      if (clean.exclude.length === 0) delete clean.exclude
    }
    return clean
  })
}

function addPathMapping(src: any) {
  if (!Array.isArray(src.path_mappings)) {
    src.path_mappings = []
  }
  src.path_mappings.push({ glob: '**/*.md', doc_type: firstDefaultDocType() })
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
  if (!configReady.value) return
  const query: Record<string, string> = { tab: activeTab.value || 'sources' }
  if (query.tab === 'sources' && activeSourceTab.value !== '') {
    query.source = activeSourceTab.value
  } else if (query.tab === 'taxonomy' && activeCategoryTab.value) {
    query.category = activeCategoryTab.value
  } else if (query.tab === 'extraction' && activeProfileTab.value) {
    query.profile = activeProfileTab.value
  }
  const cur = route.query
  const same =
    String(cur.tab || '') === (query.tab || '') &&
    String(cur.source || '') === (query.source || '') &&
    String(cur.category || '') === (query.category || '') &&
    String(cur.profile || '') === (query.profile || '')
  if (!same) {
    router.replace({ query })
  }
}

watch([activeTab, activeSourceTab, activeCategoryTab, activeProfileTab], () => {
  syncRouteQuery()
})

watch(
  () => route.query,
  (q) => {
    if (q.tab && String(q.tab) !== activeTab.value) {
      activeTab.value = String(q.tab)
    }
    if (q.source !== undefined && String(q.source) !== activeSourceTab.value) {
      activeSourceTab.value = String(q.source)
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

onMounted(() => {
  loadAllConfigs()
  loadSkills()
})
</script>
