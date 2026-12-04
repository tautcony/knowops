<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-space align="center">
        <n-button @click="router.push('/catalog')">返回文档</n-button>
        <n-h2 style="margin: 0">{{ doc?.meta?.title || docId }}</n-h2>
        <n-tag v-if="doc" size="small">Rev {{ doc.meta?.governance?.revision }}</n-tag>
        <n-tag v-if="doc" size="small" type="info">{{ doc.llm_processing_state }}</n-tag>
      </n-space>
      <n-space>
        <n-button v-if="!editMode" type="primary" @click="enterEditMode">编辑源码</n-button>
        <template v-else>
          <n-button @click="cancelEdit">取消</n-button>
          <n-button type="primary" :loading="saving" @click="saveDoc">保存正文</n-button>
        </template>
      </n-space>
    </n-space>

    <n-alert v-if="conflictBanner" type="error" closable style="margin-bottom: 12px" @close="conflictBanner = ''">
      {{ conflictBanner }}
      <n-button text type="primary" style="margin-left: 8px" @click="loadDoc">刷新最新版本</n-button>
    </n-alert>

    <n-split v-if="doc" direction="horizontal" :default-size="0.60" :min="0.4" :max="0.78" style="min-height: 580px">
      <template #1>
        <div style="height: 100%; padding-right: 8px">
          <n-card size="small" style="height: 100%; overflow: auto">
          <n-space v-if="!editMode && (doc.extraction_md || doc.meta?.category === 'code')" justify="space-between" align="center" style="margin-bottom: 10px">
            <n-radio-group v-model:value="viewTarget" size="small" @update:value="onViewTargetChange">
              <n-radio-button value="doc">基础正文 (doc.md)</n-radio-button>
              <n-radio-button v-if="doc.extraction_md" value="extraction">提炼全文 (extraction.md)</n-radio-button>
              <n-radio-button v-if="doc.meta?.category === 'code'" value="raw">原始源码 (git/raw)</n-radio-button>
            </n-radio-group>
            <n-tag v-if="doc.extraction_md" size="small" type="info">{{ extractionItems.length }} 条提炼知识</n-tag>
          </n-space>
          <MonacoEditor v-if="editMode" v-model="draftContent" language="markdown" height="540px" />
          <MarkdownPreview v-else-if="viewTarget === 'extraction' && doc.extraction_md" :content="doc.extraction_md" :doc-id="docId" />
          <div v-else-if="viewTarget === 'raw'">
            <n-alert v-if="rawSourceInfo" type="info" style="margin-bottom: 10px">
              <div><strong>来源</strong>：<code>{{ rawSourceInfo.origin || '-' }}</code></div>
              <div v-if="rawSourceInfo.raw_path"><strong>原始路径</strong>：<code>{{ rawSourceInfo.raw_path }}</code></div>
              <div v-if="rawSourceInfo.git">
                <strong>分支 / Commit</strong>：<code>{{ rawSourceInfo.git.branch || '-' }}</code> @ <code>{{ String(rawSourceInfo.git.commit_sha || '').slice(0, 12) }}</code>
              </div>
            </n-alert>
            <MonacoEditor
              v-if="rawSourceInfo"
              :model-value="rawSourceInfo.content || ''"
              :language="rawSourceLang"
              :read-only="true"
              height="540px"
            />
          </div>
            <MarkdownPreview v-else :content="doc.content" :doc-id="docId" />
          </n-card>
        </div>
      </template>
      <template #2>
        <div style="height: 100%; padding-left: 8px">
          <n-card size="small" style="height: 100%; overflow: auto">
            <n-tabs type="line" size="small">
              <n-tab-pane name="meta" tab="元数据">
              <n-form label-placement="left" label-width="100" size="small">
                <n-form-item>
                  <template #label><FieldLabel label="标题" yaml-key="title" /></template>
                  <n-input v-model:value="metaForm.title" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="状态" yaml-key="governance.status" /></template>
                  <n-select v-model:value="metaForm.status" :options="statusOptions" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="负责人" yaml-key="governance.owner" /></template>
                  <n-input v-model:value="metaForm.owner" placeholder="请输入负责人" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="人工锁" yaml-key="governance.lock_human_edits" /></template>
                  <n-switch v-model:value="metaForm.lock_human_edits" />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="人工备注" yaml-key="curated.notes" /></template>
                  <n-input v-model:value="metaForm.curated_notes" type="textarea" :rows="3" placeholder="请输入备注" />
                </n-form-item>
                <n-space>
                  <n-button type="primary" size="small" :loading="saving" @click="saveMeta()">保存元数据</n-button>
                  <n-button
                    v-if="doc.meta?.governance?.update_state === 'needs_review' && ['reviewed', 'published'].includes(metaForm.status)"
                    size="small"
                    :loading="saving"
                    @click="saveMeta(true)"
                  >确认已复核</n-button>
                </n-space>
              </n-form>
              <n-divider />
              <n-h4>上传新版本</n-h4>
              <n-upload :custom-request="handleUpload" :show-file-list="false">
                <n-button size="small">选择文件上传并更新</n-button>
              </n-upload>
            </n-tab-pane>

            <n-tab-pane name="tags" :tab="`标签 (${tagDetails.effective_tags.length})`">
              <n-space justify="space-between" align="center" style="margin-bottom: 8px">
                <n-space align="center" size="small">
                  <n-h4 style="margin: 0">生效标签 ({{ tagDetails.effective_tags.length }})</n-h4>
                  <n-tag v-if="hasTagChanges" size="tiny" type="warning">未保存</n-tag>
                </n-space>
                <n-button size="tiny" :loading="saving" @click="loadDoc">刷新</n-button>
              </n-space>
              <n-space size="small" style="margin-bottom: 8px">
                <n-tag
                  v-for="t in tagDetails.effective_tags"
                  :key="t"
                  size="small"
                  closable
                  :type="tagOriginType(t)"
                  :style="tagEdit.excluded_tags.includes(t) ? 'opacity: 0.45; text-decoration: line-through' : ''"
                  @close="excludeEffectiveTag(t)"
                >{{ t }}</n-tag>
                <span v-if="tagDetails.effective_tags.length === 0" style="font-size: 12px; color: #9ca3af">暂无标签</span>
              </n-space>
              <div style="display: flex; flex-wrap: wrap; align-items: center; gap: 10px; font-size: 11px; color: #6b7280; margin-bottom: 12px">
                <span>来源图例：</span>
                <span><n-tag size="tiny" type="success" :bordered="false">人工</n-tag></span>
                <span><n-tag size="tiny" type="warning" :bordered="false">LLM</n-tag></span>
                <span><n-tag size="tiny" type="info" :bordered="false">AST</n-tag></span>
                <span><n-tag size="tiny" :bordered="false">规则</n-tag></span>
                <span style="color: #9ca3af">· 点 × 可快速排除</span>
              </div>

              <n-descriptions
                bordered
                :column="1"
                size="small"
                label-placement="left"
                :label-style="{ width: '122px', whiteSpace: 'nowrap' }"
                style="margin-bottom: 12px"
              >
                <n-descriptions-item>
                  <template #label><FieldLabel label="规则标签" yaml-key="rule_tags" /></template>
                  <n-space size="small">
                    <n-tag v-for="t in tagDetails.rule_tags" :key="t" size="tiny" :bordered="false">{{ t }}</n-tag>
                    <span v-if="tagDetails.rule_tags.length === 0" style="font-size: 12px; color: #9ca3af">-</span>
                  </n-space>
                </n-descriptions-item>
                <n-descriptions-item>
                  <template #label><FieldLabel label="代码符号" yaml-key="ast_tags" /></template>
                  <n-space size="small">
                    <n-tag v-for="t in tagDetails.ast_tags" :key="t" size="tiny" type="info" :bordered="false">{{ t }}</n-tag>
                    <span v-if="tagDetails.ast_tags.length === 0" style="font-size: 12px; color: #9ca3af">-</span>
                  </n-space>
                </n-descriptions-item>
                <n-descriptions-item>
                  <template #label><FieldLabel label="LLM 提炼" yaml-key="llm_tags" /></template>
                  <n-space size="small" align="center">
                    <n-tag v-for="t in tagDetails.llm_tags" :key="t" size="tiny" type="warning" :bordered="false">{{ t }}</n-tag>
                    <span v-if="tagDetails.llm_tags.length === 0" style="font-size: 12px; color: #9ca3af">-</span>
                    <n-button
                      v-if="tagDetails.llm_tags.length > 0"
                      size="tiny"
                      text
                      type="primary"
                      @click="adoptLlmTags"
                    >全部采纳</n-button>
                  </n-space>
                </n-descriptions-item>
                <n-descriptions-item>
                  <template #label><FieldLabel label="符号级标签" yaml-key="symbol_tags" /></template>
                  <n-space size="small" align="center">
                    <n-tag v-for="t in visibleSymbolTags" :key="t" size="tiny" :bordered="false">{{ t }}</n-tag>
                    <n-button
                      v-if="tagDetails.symbol_tags.length > 8"
                      size="tiny"
                      text
                      type="primary"
                      @click="showAllSymbolTags = !showAllSymbolTags"
                    >
                      {{ showAllSymbolTags ? '收起' : `展开全部 (${tagDetails.symbol_tags.length})` }}
                    </n-button>
                    <span v-if="tagDetails.symbol_tags.length === 0" style="font-size: 12px; color: #9ca3af">-</span>
                  </n-space>
                </n-descriptions-item>
              </n-descriptions>

              <n-divider style="margin: 12px 0" />
              <n-form label-placement="left" label-width="120" size="small">
                <n-form-item>
                  <template #label><FieldLabel label="人工补充标签" yaml-key="curated.extra_tags" /></template>
                  <n-select
                    v-model:value="tagEdit.extra_tags"
                    multiple
                    filterable
                    tag
                    clearable
                    placeholder="选择已有标签或输入 <namespace>:<value> 回车"
                    :options="knownTagOptions"
                  />
                </n-form-item>
                <n-form-item>
                  <template #label><FieldLabel label="人工排除标签" yaml-key="curated.excluded_tags" /></template>
                  <n-select
                    v-model:value="tagEdit.excluded_tags"
                    multiple
                    filterable
                    tag
                    clearable
                    placeholder="选择或输入要排除的标签"
                    :options="excludeCandidateOptions"
                  />
                </n-form-item>
                <n-collapse style="margin-bottom: 12px">
                  <n-collapse-item name="llm_edit">
                    <template #header><FieldLabel label="高级：编辑 LLM 标签" yaml-key="llm_tags" /></template>
                    <n-select
                      v-model:value="tagEdit.llm_tags"
                      multiple
                      filterable
                      tag
                      clearable
                      placeholder="选择或输入 <namespace>:<value> 回车"
                      :options="knownTagOptions"
                    />
                  </n-collapse-item>
                </n-collapse>
                <n-space>
                  <n-button type="primary" size="small" :loading="saving" @click="saveTags">保存标签</n-button>
                  <n-button size="small" :disabled="!hasTagChanges" @click="resetTagEdit">重置</n-button>
                </n-space>
              </n-form>
            </n-tab-pane>

            <n-tab-pane name="extract" tab="知识提炼">
              <n-descriptions bordered :column="1" size="small" style="margin-bottom: 12px">
                <n-descriptions-item label="提炼状态">{{ doc.llm_processing_state }}</n-descriptions-item>
                <n-descriptions-item label="上次采用 Profile">{{ doc.last_applied?.profile_id || '-' }}</n-descriptions-item>
                <n-descriptions-item label="上次采用时间">{{ doc.last_applied?.applied_at || '-' }}</n-descriptions-item>
              </n-descriptions>
              <n-space vertical>
                <n-select v-model:value="selectedProfile" placeholder="选择提炼 Profile (可选)" clearable :options="profileOptions" />
                <n-space>
                  <n-button size="small" type="primary" @click="submitExtract('submit')">发起提炼</n-button>
                  <n-button size="small" @click="submitExtract('rerun')">重跑提炼</n-button>
                  <n-button v-if="doc.pending_extraction_job" size="small" type="warning" @click="router.push({ name: 'quality', query: { doc: docId, job: doc.pending_extraction_job.job_id } })">
                    审核候选稿
                  </n-button>
                </n-space>
              </n-space>

              <template v-if="extractionItems.length">
                <n-divider />
                <n-space justify="space-between" align="center" style="margin-bottom: 8px">
                  <n-h4 style="margin: 0">已提炼知识 ({{ extractionItems.length }})</n-h4>
                  <n-space size="small">
                    <n-tag v-if="doc.llm_processing_state === 'stale'" size="tiny" type="warning">对应旧正文 (stale)</n-tag>
                    <n-tag size="tiny" type="success">Fact: {{ kindCounts.fact }}</n-tag>
                    <n-tag size="tiny" type="warning">Conflict: {{ kindCounts.conflict }}</n-tag>
                    <n-tag size="tiny" type="info">Question: {{ kindCounts.open_question }}</n-tag>
                  </n-space>
                </n-space>
                <n-alert
                  v-if="doc.llm_processing_state === 'stale'"
                  type="warning"
                  size="small"
                  :bordered="false"
                  style="margin-bottom: 8px"
                >
                  当前知识卡片对应旧正文（已过期），建议重跑提炼以同步最新内容。
                </n-alert>
                <n-collapse>
                  <n-collapse-item v-for="(item, idx) in extractionItems" :key="idx" :name="idx">
                    <template #header>
                      <n-space align="center" size="small" :wrap="false" style="max-width: 340px">
                        <n-tag size="tiny" :type="kindTagType(item.kind)">{{ item.kind }}</n-tag>
                        <span style="font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap">{{ item.title }}</span>
                      </n-space>
                    </template>
                    <div style="font-size: 13px; line-height: 1.6; margin-bottom: 8px; white-space: pre-wrap">{{ item.content }}</div>
                    <div v-if="(item.evidences || []).length" style="background: #fafafa; border: 1px solid #eee; border-radius: 6px; padding: 6px 8px">
                      <div style="font-size: 11px; font-weight: 600; color: #666; margin-bottom: 4px">
                        原文证据 ({{ item.evidences.length }})
                      </div>
                      <div v-for="(ev, eidx) in item.evidences" :key="eidx" style="font-size: 12px; margin-bottom: 4px">
                        <n-tag size="tiny" type="default">{{ ev.input_id || 'primary' }} L{{ ev.start_line }}-L{{ ev.end_line }}</n-tag>
                        <span style="margin-left: 6px; color: #444">{{ ev.quote }}</span>
                      </div>
                    </div>
                  </n-collapse-item>
                </n-collapse>
              </template>

              <n-divider />
              <n-h4>最近任务</n-h4>
              <n-list size="small" bordered>
                <n-list-item v-for="j in doc.recent_jobs" :key="j.job_id">
                  <n-space justify="space-between">
                    <span>{{ j.job_id }} ({{ j.profile_id }})</span>
                    <n-tag size="small">{{ j.status }}</n-tag>
                  </n-space>
                </n-list-item>
              </n-list>
            </n-tab-pane>

            <n-tab-pane name="relations" tab="关联与图谱">
              <n-space justify="space-between" align="center" style="margin-bottom: 6px">
                <span style="font-size: 12px; color: #6b756f">文档级关联与 CodeGraph 派生关系的集中视图。</span>
                <n-button size="tiny" secondary type="primary" @click="openInGraph">在全局图谱中查看</n-button>
              </n-space>
              <n-h4>Outgoing 关联 ({{ (doc.relations?.outgoing || []).length }})</n-h4>
              <n-collapse
                v-if="(doc.relations?.outgoing || []).length > 10"
                :key="`rel-out-${docId}-${(doc.relations?.outgoing || []).length}`"
                style="margin-bottom: 12px"
              >
                <n-collapse-item :title="`展开 Outgoing 关联 (${(doc.relations?.outgoing || []).length})`" name="out">
                  <div style="max-height: 240px; overflow-y: auto">
                    <n-list size="small" bordered>
                      <n-list-item v-for="r in doc.relations?.outgoing || []" :key="`${r.target_doc_id}-${r.relation_type}-${r.status || 'confirmed'}`">
                        <n-space justify="space-between" align="center">
                          <span>
                            <n-tag size="tiny" type="info" style="margin-right: 4px">{{ r.relation_type }}</n-tag>
                            <n-tag v-if="r.status === 'draft'" size="tiny" type="warning" style="margin-right: 6px">draft</n-tag>
                            <n-tag v-else-if="r.status === 'codegraph'" size="tiny" type="success" style="margin-right: 6px">CodeGraph</n-tag>
                            <n-button text type="primary" @click="router.push(`/docs/${r.target_doc_id}`)">
                              {{ r.target_doc_id }}
                            </n-button>
                            <span v-if="r.note" style="font-size: 12px; color: #6b7280; margin-left: 6px">{{ r.note }}</span>
                          </span>
                          <n-space v-if="!r.readonly && r.status !== 'codegraph'" size="small">
                            <n-button v-if="r.status === 'draft'" size="tiny" type="primary" text @click="confirmRelation(r)">确认</n-button>
                            <n-button size="tiny" type="error" text @click="removeRelation(r.target_doc_id, r.relation_type)">删除</n-button>
                          </n-space>
                        </n-space>
                      </n-list-item>
                    </n-list>
                  </div>
                </n-collapse-item>
              </n-collapse>
              <div v-else-if="(doc.relations?.outgoing || []).length > 0" style="max-height: 240px; overflow-y: auto; margin-bottom: 12px">
                <n-list size="small" bordered>
                  <n-list-item v-for="r in doc.relations?.outgoing || []" :key="`${r.target_doc_id}-${r.relation_type}-${r.status || 'confirmed'}`">
                    <n-space justify="space-between" align="center">
                      <span>
                        <n-tag size="tiny" type="info" style="margin-right: 4px">{{ r.relation_type }}</n-tag>
                        <n-tag v-if="r.status === 'draft'" size="tiny" type="warning" style="margin-right: 6px">draft</n-tag>
                        <n-tag v-else-if="r.status === 'codegraph'" size="tiny" type="success" style="margin-right: 6px">CodeGraph</n-tag>
                        <n-button text type="primary" @click="router.push(`/docs/${r.target_doc_id}`)">
                          {{ r.target_doc_id }}
                        </n-button>
                        <span v-if="r.note" style="font-size: 12px; color: #6b7280; margin-left: 6px">{{ r.note }}</span>
                      </span>
                      <n-space v-if="!r.readonly && r.status !== 'codegraph'" size="small">
                        <n-button v-if="r.status === 'draft'" size="tiny" type="primary" text @click="confirmRelation(r)">确认</n-button>
                        <n-button size="tiny" type="error" text @click="removeRelation(r.target_doc_id, r.relation_type)">删除</n-button>
                      </n-space>
                    </n-space>
                  </n-list-item>
                </n-list>
              </div>
              <div v-else style="font-size: 12px; color: #9ca3af; margin-bottom: 12px">暂无文档级 Outgoing 关联</div>

              <n-h4>Incoming 关联 ({{ (doc.relations?.incoming || []).length }})</n-h4>
              <n-collapse
                v-if="(doc.relations?.incoming || []).length > 10"
                :key="`rel-in-${docId}-${(doc.relations?.incoming || []).length}`"
                style="margin-bottom: 12px"
              >
                <n-collapse-item :title="`展开 Incoming 关联 (${(doc.relations?.incoming || []).length})`" name="in">
                  <div style="max-height: 240px; overflow-y: auto">
                    <n-list size="small" bordered>
                      <n-list-item v-for="r in doc.relations?.incoming || []" :key="`${r.source_doc_id}-${r.relation_type}-${r.status || 'confirmed'}`">
                        <n-space align="center">
                          <n-tag size="tiny" type="success">{{ r.relation_type }}</n-tag>
                          <n-tag v-if="r.status === 'draft'" size="tiny" type="warning">draft</n-tag>
                          <n-tag v-else-if="r.status === 'codegraph'" size="tiny" type="info">CodeGraph</n-tag>
                          <n-button text type="primary" @click="router.push(`/docs/${r.source_doc_id}`)">
                            {{ r.source_doc_id }}
                          </n-button>
                          <span v-if="r.note" style="font-size: 12px; color: #6b7280">{{ r.note }}</span>
                        </n-space>
                      </n-list-item>
                    </n-list>
                  </div>
                </n-collapse-item>
              </n-collapse>
              <div v-else-if="(doc.relations?.incoming || []).length > 0" style="max-height: 240px; overflow-y: auto; margin-bottom: 12px">
                <n-list size="small" bordered>
                  <n-list-item v-for="r in doc.relations?.incoming || []" :key="`${r.source_doc_id}-${r.relation_type}-${r.status || 'confirmed'}`">
                    <n-space align="center">
                      <n-tag size="tiny" type="success">{{ r.relation_type }}</n-tag>
                      <n-tag v-if="r.status === 'draft'" size="tiny" type="warning">draft</n-tag>
                      <n-tag v-else-if="r.status === 'codegraph'" size="tiny" type="info">CodeGraph</n-tag>
                      <n-button text type="primary" @click="router.push(`/docs/${r.source_doc_id}`)">
                        {{ r.source_doc_id }}
                      </n-button>
                      <span v-if="r.note" style="font-size: 12px; color: #6b7280">{{ r.note }}</span>
                    </n-space>
                  </n-list-item>
                </n-list>
              </div>
              <div v-else style="font-size: 12px; color: #9ca3af; margin-bottom: 12px">暂无文档级 Incoming 关联</div>

              <n-h4>添加文档关联</n-h4>
              <n-space vertical size="small" style="margin-bottom: 14px">
                <n-select
                  v-model:value="newRelTarget"
                  filterable
                  clearable
                  placeholder="搜索并选择目标文档..."
                  size="small"
                  :options="docTargetOptions"
                />
                <n-space align="center">
                  <n-select v-model:value="newRelType" :options="relationTypeOptions" size="small" style="width: 140px" />
                  <n-input v-model:value="newRelNote" placeholder="备注 (可选)" size="small" style="width: 160px" />
                  <n-button size="small" type="primary" :disabled="!newRelTarget" :loading="relSaving" @click="addRelation()">添加</n-button>
                </n-space>
              </n-space>

              <n-space justify="space-between" align="center" style="margin-bottom: 6px">
                <n-h4 style="margin: 0">补充推荐关联 (文档 ↔ 文档 / 语义候选)</n-h4>
                <n-button size="tiny" @click="loadRelationSuggestions" :loading="suggestionsLoading">刷新推荐</n-button>
              </n-space>
              <n-list v-if="relationSuggestions.length > 0" size="small" bordered style="margin-bottom: 14px">
                <n-list-item v-for="s in relationSuggestions" :key="s.target_doc_id">
                  <n-space justify="space-between" align="center">
                    <div>
                      <n-tag size="tiny" type="warning" style="margin-right: 4px">{{ s.suggested_type }}</n-tag>
                      <n-button text type="primary" size="tiny" @click="router.push(`/docs/${s.target_doc_id}`)">
                        {{ s.title || s.target_doc_id }}
                      </n-button>
                      <div style="font-size: 12px; color: #6b7280; margin-top: 2px">{{ s.reason }}</div>
                    </div>
                    <n-button size="tiny" type="primary" secondary @click="adoptSuggestion(s)">采纳</n-button>
                  </n-space>
                </n-list-item>
              </n-list>
              <div v-else style="font-size: 12px; color: #9ca3af; margin-bottom: 14px">暂无推荐关联候选</div>
              <template v-if="doc.meta?.category === 'code' && docCodeGraph">
                <n-h4>本文件 CodeGraph 关系</n-h4>
                <n-collapse
                  :key="`cg-${docId}-${docCodeGraph.symbols?.length || 0}-${docCodeGraph.outgoing_edges?.length || 0}-${docCodeGraph.incoming_edges?.length || 0}`"
                  :default-expanded-names="cgExpandedNames"
                  style="margin-bottom: 12px"
                >
                  <n-collapse-item
                    v-if="(docCodeGraph.symbols || []).length > 0"
                    :title="`本文件符号 (${docCodeGraph.symbols.length})`"
                    name="symbols"
                  >
                    <div style="max-height: 260px; overflow-y: auto">
                      <n-list size="small" bordered>
                        <n-list-item v-for="s in docCodeGraph.symbols" :key="s.symbol_id">
                          <n-space justify="space-between" align="center">
                            <div>
                              <n-tag size="tiny" type="info" style="margin-right: 4px">{{ s.kind }}</n-tag>
                              <code>{{ s.qualified_name || s.name }}</code>
                              <span style="font-size: 12px; color: #6b7280; margin-left: 6px">L{{ s.start_line }}-L{{ s.end_line }}</span>
                            </div>
                            <n-space size="small">
                              <n-button size="tiny" text type="primary" @click="quickQuery('callers', s.qualified_name || s.name)">Callers</n-button>
                              <n-button size="tiny" text type="primary" @click="quickQuery('callees', s.qualified_name || s.name)">Callees</n-button>
                            </n-space>
                          </n-space>
                        </n-list-item>
                      </n-list>
                    </div>
                  </n-collapse-item>
                  <n-collapse-item
                    v-if="(docCodeGraph.outgoing_edges || []).length > 0"
                    :title="`对外依赖 (${docCodeGraph.outgoing_edges.length})`"
                    name="outgoing"
                  >
                    <div style="max-height: 280px; overflow-y: auto">
                      <n-list size="small" bordered>
                        <n-list-item v-for="(e, idx) in docCodeGraph.outgoing_edges" :key="idx">
                          <n-space justify="space-between" align="center">
                            <span>
                              <n-tag size="tiny" :type="edgeStatusType(e.resolution_status)" style="margin-right: 4px">{{ e.edge_type }}</n-tag>
                              <n-button
                                v-if="e.target_doc_id && e.target_doc_id !== docId"
                                text
                                type="primary"
                                size="tiny"
                                @click="router.push(`/docs/${e.target_doc_id}`)"
                              >
                                <code>{{ e.target_qname || e.target_name }}</code>
                              </n-button>
                              <code v-else>{{ e.target_name }}</code>
                            </span>
                            <n-space size="small">
                              <n-tag size="tiny" :type="edgeStatusType(e.resolution_status)">{{ e.resolution_status }}</n-tag>
                              <span style="font-size: 12px; color: #6b7280">L{{ e.line_no }}</span>
                            </n-space>
                          </n-space>
                        </n-list-item>
                      </n-list>
                    </div>
                  </n-collapse-item>
                  <n-collapse-item
                    v-if="(docCodeGraph.incoming_edges || []).length > 0"
                    :title="`被外部调用/引用 (${docCodeGraph.incoming_edges.length})`"
                    name="incoming"
                  >
                    <div style="max-height: 280px; overflow-y: auto">
                      <n-list size="small" bordered>
                        <n-list-item v-for="(e, idx) in docCodeGraph.incoming_edges" :key="idx">
                          <n-space justify="space-between" align="center">
                            <span>
                              <n-tag size="tiny" type="success" style="margin-right: 4px">{{ e.edge_type }}</n-tag>
                              <n-button text type="primary" size="tiny" @click="router.push(`/docs/${e.source_doc_id}`)">
                                <code>{{ e.source_qname || e.file_path }}</code>
                              </n-button>
                            </span>
                            <span style="font-size: 12px; color: #6b7280">{{ e.file_path }}:{{ e.line_no }}</span>
                          </n-space>
                        </n-list-item>
                      </n-list>
                    </div>
                  </n-collapse-item>
                </n-collapse>
              </template>
              <n-h4>CodeGraph 查询</n-h4>
              <n-space style="margin-bottom: 10px" align="center">
                <n-select v-model:value="cgMode" :options="cgModeOptions" size="small" style="width: 120px" />
                <n-input v-model:value="cgQuery" placeholder="符号 / 表名 / 配置键..." size="small" style="width: 170px" @keyup.enter="queryCodeGraph" />
                <n-button size="small" type="primary" :loading="cgLoading" @click="queryCodeGraph">查询</n-button>
              </n-space>
              <template v-if="cgResult">
                <div v-if="(cgResult.symbols || []).length > 0" style="margin-bottom: 10px">
                  <div style="font-weight: 600; font-size: 12px; margin-bottom: 4px">符号 ({{ cgResult.symbols.length }})</div>
                  <n-list size="small" bordered>
                    <n-list-item v-for="s in cgResult.symbols" :key="s.symbol_id">
                      <n-space justify="space-between" align="center">
                        <div>
                          <n-tag size="tiny" type="info" style="margin-right: 4px">{{ s.kind }}</n-tag>
                          <code>{{ s.qualified_name || s.name }}</code>
                          <span style="font-size: 12px; color: #6b7280; margin-left: 6px">L{{ s.start_line }}-L{{ s.end_line }}</span>
                        </div>
                        <n-space size="small">
                          <n-button size="tiny" text type="primary" @click="quickQuery('callers', s.qualified_name || s.name)">Callers</n-button>
                          <n-button size="tiny" text type="primary" @click="quickQuery('callees', s.qualified_name || s.name)">Callees</n-button>
                        </n-space>
                      </n-space>
                    </n-list-item>
                  </n-list>
                </div>
                <div v-if="(cgResult.edges || []).length > 0" style="margin-bottom: 10px">
                  <div style="font-weight: 600; font-size: 12px; margin-bottom: 4px">依赖边 ({{ cgResult.edges.length }})</div>
                  <n-list size="small" bordered>
                    <n-list-item v-for="(e, idx) in cgResult.edges" :key="idx">
                      <n-space justify="space-between" align="center">
                        <span>
                          <n-tag size="tiny" :type="e.resolution_status === 'resolved' ? 'success' : 'default'" style="margin-right: 4px">{{ e.edge_type }}</n-tag>
                          <code>{{ e.target_name }}</code>
                        </span>
                        <span style="font-size: 12px; color: #6b7280">{{ e.file_path }}:{{ e.line_no }}</span>
                      </n-space>
                    </n-list-item>
                  </n-list>
                </div>
                <n-collapse>
                  <n-collapse-item title="原始 JSON 结果" name="cg-json">
                    <n-code :code="JSON.stringify(cgResult, null, 2)" language="json" word-wrap />
                  </n-collapse-item>
                </n-collapse>
              </template>
            </n-tab-pane>
          </n-tabs>
          </n-card>
        </div>
      </template>
    </n-split>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NCode,
  NCollapse,
  NCollapseItem,
  NDescriptions,
  NDescriptionsItem,
  NDivider,
  NForm,
  NFormItem,
  NH2,
  NH4,
  NInput,
  NList,
  NListItem,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSplit,
  NSwitch,
  NTabPane,
  NTabs,
  NTag,
  NUpload,
  type UploadCustomRequestOptions,
  useMessage,
} from 'naive-ui'
import { ApiError, apiFetch } from '../api/client'
import FieldLabel from '../components/FieldLabel.vue'
import MarkdownPreview from '../components/MarkdownPreview.vue'
import MonacoEditor from '../components/MonacoEditor.vue'

const route = useRoute()
const router = useRouter()
const message = useMessage()

const docId = computed(() => String(route.params.docId))
const doc = ref<any>(null)
const viewTarget = ref<'doc' | 'extraction' | 'raw'>('doc')
const rawSourceInfo = ref<any>(null)
const editMode = ref(false)
const draftContent = ref('')
const saving = ref(false)
const conflictBanner = ref('')
const selectedProfile = ref<string | null>(null)
const profileOptions = ref<Array<{ label: string; value: string }>>([])
const cgMode = ref('symbol')
const cgModeOptions = [
  { label: 'symbol', value: 'symbol' },
  { label: 'callers', value: 'callers' },
  { label: 'callees', value: 'callees' },
  { label: 'refs', value: 'refs' },
  { label: 'tables', value: 'tables' },
  { label: 'config', value: 'config' },
]
const cgQuery = ref('')
const cgResult = ref<any>(null)
const docCodeGraph = ref<any>(null)
const cgLoading = ref(false)
const newRelTarget = ref<string | null>(null)
const newRelType = ref('references')
const newRelNote = ref('')
const relSaving = ref(false)
const docTargetOptions = ref<Array<{ label: string; value: string }>>([])
const relationSuggestions = ref<any[]>([])
const suggestionsLoading = ref(false)
const relationTypeOptions = [
  'references',
  'implements',
  'depends_on',
  'uses_config',
  'reads_table',
  'writes_table',
  'tests',
  'causes',
  'resolves',
  'supersedes',
].map((v) => ({ label: v, value: v }))

function openInGraph(): void {
  router.push({ name: 'graph', query: { focus: `doc:${docId.value}` } })
}

function edgeStatusType(status: string): 'success' | 'info' | 'default' {  if (status === 'resolved') return 'success'
  if (status === 'external') return 'info'
  return 'default'
}

const cgExpandedNames = computed(() => {
  if (!docCodeGraph.value) return []
  const names: string[] = []
  if ((docCodeGraph.value.symbols || []).length > 0 && docCodeGraph.value.symbols.length <= 10) names.push('symbols')
  if ((docCodeGraph.value.outgoing_edges || []).length > 0 && docCodeGraph.value.outgoing_edges.length <= 10) names.push('outgoing')
  if ((docCodeGraph.value.incoming_edges || []).length > 0 && docCodeGraph.value.incoming_edges.length <= 10) names.push('incoming')
  return names
})

const rawSourceLang = computed(() => {
  const fpath = String(rawSourceInfo.value?.git?.file_path || rawSourceInfo.value?.raw_path || doc.value?.meta?.title || '').toLowerCase()
  const ext = fpath.includes('.') ? fpath.slice(fpath.lastIndexOf('.')) : ''
  const map: Record<string, string> = {
    '.py': 'python',
    '.java': 'java',
    '.ts': 'typescript',
    '.tsx': 'typescript',
    '.mts': 'typescript',
    '.cts': 'typescript',
    '.js': 'javascript',
    '.jsx': 'javascript',
    '.mjs': 'javascript',
    '.cjs': 'javascript',
    '.vue': 'html',
    '.sql': 'sql',
    '.pkg': 'sql',
    '.prc': 'sql',
    '.sh': 'shell',
    '.bash': 'shell',
    '.go': 'go',
    '.rs': 'rust',
    '.c': 'c',
    '.h': 'c',
    '.cpp': 'cpp',
    '.cc': 'cpp',
    '.hpp': 'cpp',
    '.json': 'json',
    '.yaml': 'yaml',
    '.yml': 'yaml',
    '.xml': 'xml',
    '.html': 'html',
    '.css': 'css',
    '.md': 'markdown',
  }
  return map[ext] || 'plaintext'
})

const extractionItems = computed<any[]>(() => doc.value?.extraction?.items || [])
const kindCounts = computed(() => {
  const counts = { fact: 0, conflict: 0, open_question: 0 }
  for (const it of extractionItems.value) {
    if (it.kind === 'fact') counts.fact += 1
    else if (it.kind === 'conflict') counts.conflict += 1
    else if (it.kind === 'open_question') counts.open_question += 1
  }
  return counts
})

function kindTagType(kind: string): 'success' | 'warning' | 'info' {
  if (kind === 'fact') return 'success'
  if (kind === 'conflict') return 'warning'
  return 'info'
}

const metaForm = reactive({
  title: '',
  status: 'draft',
  owner: '',
  lock_human_edits: false,
  curated_notes: '',
})

type TagDetails = {
  rule_tags: string[]
  ast_tags: string[]
  llm_tags: string[]
  extra_tags: string[]
  excluded_tags: string[]
  effective_tags: string[]
  symbol_tags: string[]
}

function emptyTagDetails(): TagDetails {
  return {
    rule_tags: [],
    ast_tags: [],
    llm_tags: [],
    extra_tags: [],
    excluded_tags: [],
    effective_tags: [],
    symbol_tags: [],
  }
}

const tagDetails = ref<TagDetails>(emptyTagDetails())
const tagEdit = reactive<{ extra_tags: string[]; excluded_tags: string[]; llm_tags: string[] }>({
  extra_tags: [],
  excluded_tags: [],
  llm_tags: [],
})

const ORIGIN_PRECEDENCE: Record<string, number> = { curated: 4, llm: 3, ast: 2, rule: 1 }

const tagOriginMap = computed<Record<string, string>>(() => {
  const map: Record<string, string> = {}
  const sources: Array<[string, string[]]> = [
    ['rule', tagDetails.value.rule_tags],
    ['ast', tagDetails.value.ast_tags],
    ['llm', tagDetails.value.llm_tags],
    ['curated', tagDetails.value.extra_tags],
  ]
  for (const [origin, tags] of sources) {
    for (const tag of tags || []) {
      const current = map[tag]
      if (!current || ORIGIN_PRECEDENCE[origin] > ORIGIN_PRECEDENCE[current]) map[tag] = origin
    }
  }
  return map
})

function tagOriginType(tag: string): 'default' | 'info' | 'warning' | 'success' {
  const origin = tagOriginMap.value[tag]
  if (origin === 'curated') return 'success'
  if (origin === 'llm') return 'warning'
  if (origin === 'ast') return 'info'
  return 'default'
}

function resetTagEdit() {
  tagEdit.extra_tags = [...tagDetails.value.extra_tags]
  tagEdit.excluded_tags = [...tagDetails.value.excluded_tags]
  tagEdit.llm_tags = [...tagDetails.value.llm_tags]
}

function adoptLlmTags() {
  const merged = new Set([...tagEdit.extra_tags, ...tagEdit.llm_tags])
  tagEdit.extra_tags = Array.from(merged)
  message.info('已复制到人工补充标签，记得保存')
}

const showAllSymbolTags = ref(false)
const workspaceKnownTags = ref<Array<{ label: string; value: string }>>([])

const visibleSymbolTags = computed(() =>
  showAllSymbolTags.value ? tagDetails.value.symbol_tags : tagDetails.value.symbol_tags.slice(0, 8),
)

const knownTagOptions = computed(() => {
  const seen = new Set<string>()
  const opts: Array<{ label: string; value: string }> = []
  for (const item of workspaceKnownTags.value) {
    if (seen.has(item.value)) continue
    seen.add(item.value)
    opts.push(item)
  }
  const localTags = [
    ...tagDetails.value.effective_tags,
    ...tagDetails.value.rule_tags,
    ...tagDetails.value.ast_tags,
    ...tagDetails.value.llm_tags,
    ...tagEdit.extra_tags,
    ...tagEdit.excluded_tags,
    ...tagEdit.llm_tags,
  ]
  for (const tag of localTags) {
    if (!seen.has(tag)) {
      seen.add(tag)
      opts.push({ label: tag, value: tag })
    }
  }
  return opts
})

const excludeCandidateOptions = computed(() => {
  const seen = new Set<string>()
  const opts: Array<{ label: string; value: string }> = []
  for (const tag of [...tagDetails.value.effective_tags, ...tagDetails.value.rule_tags, ...tagDetails.value.ast_tags, ...tagDetails.value.llm_tags]) {
    if (seen.has(tag)) continue
    seen.add(tag)
    opts.push({ label: tag, value: tag })
  }
  for (const item of knownTagOptions.value) {
    if (!seen.has(item.value)) {
      seen.add(item.value)
      opts.push(item)
    }
  }
  return opts
})

const hasTagChanges = computed(() => {
  const same = (a: string[], b: string[]) => a.length === b.length && a.every((v, i) => v === b[i])
  return (
    !same(tagEdit.extra_tags, tagDetails.value.extra_tags) ||
    !same(tagEdit.excluded_tags, tagDetails.value.excluded_tags) ||
    !same(tagEdit.llm_tags, tagDetails.value.llm_tags)
  )
})

function excludeEffectiveTag(tag: string) {
  if (!tagEdit.excluded_tags.includes(tag)) {
    tagEdit.excluded_tags = [...tagEdit.excluded_tags, tag]
    message.info(`已将 ${tag} 加入排除列表，请点击“保存标签”生效`)
  }
}

async function loadKnownTags() {
  try {
    const res = await apiFetch('/api/tags/facets')
    const opts: Array<{ label: string; value: string }> = []
    for (const items of Object.values(res.namespaces || {}) as Array<Array<{ tag: string; label?: string }>>) {
      for (const item of items) {
        opts.push({
          label: item.label && item.label !== item.tag ? `${item.tag} (${item.label})` : item.tag,
          value: item.tag,
        })
      }
    }
    workspaceKnownTags.value = opts
  } catch {
    workspaceKnownTags.value = []
  }
}

function applyConflict(e: any, action: string): boolean {
  if (e instanceof ApiError && e.status === 409) {
    const rev = e.detail?.current_revision
    conflictBanner.value = rev
      ? `版本冲突：磁盘已是 Rev ${rev}，当前${action}未提交，草稿已保留。`
      : `版本冲突：文档已被其他会话修改，当前${action}未提交。`
    return true
  }
  return false
}

const statusOptions = [
  { label: 'draft', value: 'draft' },
  { label: 'reviewed', value: 'reviewed' },
  { label: 'published', value: 'published' },
  { label: 'deprecated', value: 'deprecated' },
]

async function loadDoc() {
  conflictBanner.value = ''
  rawSourceInfo.value = null
  docCodeGraph.value = null
  viewTarget.value = 'doc'
  try {
    const res = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`)
    doc.value = res
    draftContent.value = res.content || ''
    metaForm.title = res.meta?.title || ''
    metaForm.status = res.meta?.governance?.status || 'draft'
    metaForm.owner = res.meta?.governance?.owner || ''
    metaForm.lock_human_edits = Boolean(res.meta?.governance?.lock_human_edits)
    metaForm.curated_notes = res.meta?.curated?.notes || ''
    tagDetails.value = { ...emptyTagDetails(), ...(res.tag_details || {}) }
    resetTagEdit()
    loadRelationSuggestions()
    loadDocTargetOptions()
    if (res.meta?.category === 'code') {
      apiFetch(`/api/docs/${encodeURIComponent(docId.value)}/codegraph`)
        .then((cg) => {
          docCodeGraph.value = cg
        })
        .catch(() => {
          docCodeGraph.value = null
        })
      const defaultQ = res.meta?.source?.git?.file_path || res.meta?.title || ''
      if (defaultQ) {
        cgQuery.value = defaultQ
        cgMode.value = 'symbol'
        await queryCodeGraph()
      }
    }
  } catch (e: any) {
    message.error(e.message || '加载文档失败')
  }
}

async function onViewTargetChange(val: 'doc' | 'extraction' | 'raw') {
  if (val === 'raw' && !rawSourceInfo.value) {
    try {
      rawSourceInfo.value = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}/raw`)
    } catch (e: any) {
      message.error(e.message || '加载原始源码失败')
    }
  }
}

async function loadProfiles() {
  try {
    const res = await apiFetch('/api/extraction/profiles')
    profileOptions.value = Object.keys(res.profiles || {}).map((k) => ({ label: k, value: k }))
  } catch {
    profileOptions.value = []
  }
}

function enterEditMode() {
  draftContent.value = doc.value?.content || ''
  editMode.value = true
}

function cancelEdit() {
  editMode.value = false
  draftContent.value = doc.value?.content || ''
}

async function saveDoc() {
  saving.value = true
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`, {
      method: 'PUT',
      body: JSON.stringify({
        expected_revision: doc.value.meta.governance.revision,
        content: draftContent.value,
      }),
    })
    message.success('文档已保存')
    editMode.value = false
    await loadDoc()
  } catch (e: any) {
    if (applyConflict(e, '正文草稿')) return
    message.error(e.message || '保存失败')
  } finally {
    saving.value = false
  }
}

async function saveMeta(confirmReview = false) {
  saving.value = true
  conflictBanner.value = ''
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`, {
      method: 'PUT',
      body: JSON.stringify({
        expected_revision: doc.value.meta.governance.revision,
        title: metaForm.title,
        status: confirmReview || metaForm.status !== doc.value.meta.governance.status ? metaForm.status : undefined,
        owner: metaForm.owner,
        lock_human_edits: metaForm.lock_human_edits,
        curated_notes: metaForm.curated_notes,
      }),
    })
    message.success('元数据已更新')
    await loadDoc()
  } catch (e: any) {
    if (applyConflict(e, '元数据')) return
    message.error(e.message || '更新元数据失败')
  } finally {
    saving.value = false
  }
}

async function saveTags() {
  saving.value = true
  conflictBanner.value = ''
  try {
    const res = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}`, {
      method: 'PUT',
      body: JSON.stringify({
        expected_revision: doc.value.meta.governance.revision,
        extra_tags: tagEdit.extra_tags,
        excluded_tags: tagEdit.excluded_tags,
        llm_tags: tagEdit.llm_tags,
      }),
    })
    tagDetails.value = { ...emptyTagDetails(), ...(res.tag_details || {}) }
    resetTagEdit()
    if (res.revision) doc.value.meta.governance.revision = res.revision
    message.success('标签已保存')
  } catch (e: any) {
    if (applyConflict(e, '标签修改')) return
    message.error(e.message || '保存标签失败')
  } finally {
    saving.value = false
  }
}

async function handleUpload({ file }: UploadCustomRequestOptions) {
  if (!file.file) return
  const fd = new FormData()
  fd.append('file', file.file)
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}/upload`, { method: 'POST', body: fd })
    message.success('新版本上传并治理完成')
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '上传失败')
  }
}

async function submitExtract(mode: 'submit' | 'rerun') {
  try {
    const res = await apiFetch('/api/extraction/jobs', {
      method: 'POST',
      headers: { 'Idempotency-Key': `doc-${docId.value}-${mode}-${Date.now()}` },
      body: JSON.stringify({
        docs: [{ doc_id: docId.value, expected_revision: doc.value.meta.governance.revision }],
        profile_id: selectedProfile.value,
        mode,
      }),
    })
    const item = (res.results || [])[0]
    message.info(`结果: ${item?.outcome || 'ok'}`)
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '提交失败')
  }
}

async function queryCodeGraph() {
  if (!cgQuery.value.trim()) return
  cgLoading.value = true
  try {
    cgResult.value = await apiFetch(
      `/api/codegraph?q=${encodeURIComponent(cgQuery.value.trim())}&mode=${encodeURIComponent(cgMode.value)}`,
    )
  } catch (e: any) {
    message.error(e.message || 'CodeGraph 查询失败')
  } finally {
    cgLoading.value = false
  }
}

async function loadDocTargetOptions() {
  try {
    const res = await apiFetch('/api/catalog?page=1&page_size=200')
    docTargetOptions.value = (res.docs || [])
      .filter((d: any) => d.doc_id !== docId.value)
      .map((d: any) => ({
        label: `${d.title || d.doc_id} [${d.category}/${d.scenario}]`,
        value: d.doc_id,
      }))
  } catch {
    docTargetOptions.value = []
  }
}

async function loadRelationSuggestions() {
  suggestionsLoading.value = true
  try {
    const res = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}/relations/suggestions`)
    relationSuggestions.value = res.suggestions || []
  } catch {
    relationSuggestions.value = []
  } finally {
    suggestionsLoading.value = false
  }
}

async function addRelation(targetId?: string, relType?: string, note?: string) {
  const tid = targetId || newRelTarget.value
  const rtype = relType || newRelType.value
  const rnote = note !== undefined ? note : newRelNote.value.trim()
  if (!tid) return
  relSaving.value = true
  try {
    await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}/relations`, {
      method: 'POST',
      body: JSON.stringify({
        target_doc_id: tid,
        relation_type: rtype,
        note: rnote || null,
      }),
    })
    message.success('已添加文档关联')
    if (!targetId) {
      newRelTarget.value = null
      newRelNote.value = ''
    }
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '添加关联失败')
  } finally {
    relSaving.value = false
  }
}

async function adoptSuggestion(s: any) {
  await addRelation(s.target_doc_id, s.suggested_type, s.reason)
}

async function confirmRelation(r: any) {
  await addRelation(r.target_doc_id, r.relation_type, r.note || undefined)
}

async function removeRelation(targetDocId: string, relationType: string) {
  try {
    await apiFetch(
      `/api/docs/${encodeURIComponent(docId.value)}/relations?target_doc_id=${encodeURIComponent(targetDocId)}&relation_type=${encodeURIComponent(relationType)}`,
      { method: 'DELETE' },
    )
    message.success('已删除关联')
    await loadDoc()
  } catch (e: any) {
    message.error(e.message || '删除关联失败')
  }
}

function quickQuery(mode: string, q: string) {
  cgMode.value = mode
  cgQuery.value = q
  queryCodeGraph()
}

watch(docId, loadDoc)
onMounted(() => {
  loadDoc()
  loadProfiles()
  loadKnownTags()
})
</script>
