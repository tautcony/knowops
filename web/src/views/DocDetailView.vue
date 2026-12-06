<template>
  <div class="page-wrap doc-detail-page">
    <div class="doc-detail-header">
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
    </div>

    <n-alert v-if="conflictBanner" type="error" closable style="flex: 0 0 auto; margin-bottom: 10px" @close="conflictBanner = ''">
      {{ conflictBanner }}
      <n-button text type="primary" style="margin-left: 8px" @click="loadDoc">刷新最新版本</n-button>
    </n-alert>

    <n-split v-if="doc" direction="horizontal" :default-size="0.60" :min="0.4" :max="0.78" class="doc-split">
      <template #1>
        <div class="doc-main-wrap">
          <n-card size="small" class="doc-pane-card" content-style="height: 100%; display: flex; flex-direction: column; min-height: 0; padding: 12px 14px;">
            <n-space v-if="!editMode && (doc.extraction_md || doc.meta?.category === 'code')" justify="space-between" align="center" style="flex: 0 0 auto; margin-bottom: 10px">
              <n-radio-group v-model:value="viewTarget" size="small" @update:value="onViewTargetChange">
                <n-radio-button value="doc">基础正文 (doc.md)</n-radio-button>
                <n-radio-button v-if="doc.extraction_md" value="extraction">提炼全文 (extraction.md)</n-radio-button>
                <n-radio-button v-if="doc.meta?.category === 'code'" value="raw">原始源码 (git/raw)</n-radio-button>
              </n-radio-group>
              <n-tag v-if="doc.extraction_md" size="small" type="info">{{ extractionItems.length }} 条提炼知识</n-tag>
            </n-space>
            <div class="doc-main-scroll">
              <MonacoEditor v-if="editMode" v-model="draftContent" language="markdown" height="100%" />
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
            </div>
          </n-card>
        </div>
      </template>
      <template #2>
        <div class="doc-side-wrap">
          <n-card size="small" class="doc-pane-card" content-style="height: 100%; display: flex; flex-direction: column; min-height: 0; padding: 10px 14px;">
            <n-tabs type="line" size="small" class="doc-side-tabs">
              <n-tab-pane name="meta" :tab="`元数据 · 标签 (${tagDetails.effective_tags.length})`">
                <div class="side-summary-grid is-two-col">
                  <div class="side-kv">
                    <span class="side-kv__k">doc_id</span>
                    <span class="side-kv__v side-mono" @click="copyDocId" title="点击复制">{{ docId }}</span>
                  </div>
                  <div class="side-kv">
                    <span class="side-kv__k">分类 / 场景</span>
                    <span class="side-kv__v">{{ doc.meta?.category || '-' }} / {{ doc.meta?.scenario || '-' }}</span>
                  </div>
                  <div class="side-kv">
                    <span class="side-kv__k">来源</span>
                    <span class="side-kv__v side-mono">{{ doc.meta?.source?.source_id || '-' }}</span>
                  </div>
                  <div class="side-kv">
                    <span class="side-kv__k">更新时间</span>
                    <span class="side-kv__v">{{ doc.meta?.governance?.updated_at || doc.meta?.updated_at || '-' }}</span>
                  </div>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">治理属性</span>
                    <div class="side-head-actions">
                      <div class="side-lock-inline">
                        <FieldLabel label="人工锁" yaml-key="governance.lock_human_edits" />
                        <n-switch v-model:value="metaForm.lock_human_edits" size="small" />
                      </div>
                      <n-upload :custom-request="handleUpload" :show-file-list="false" style="width: auto">
                        <n-button size="tiny" secondary>上传新版本</n-button>
                      </n-upload>
                    </div>
                  </div>
                  <n-form label-placement="top" size="small" :show-feedback="false" class="side-compact-form">
                    <div class="side-form-grid">
                      <n-form-item class="is-span-2">
                        <template #label><FieldLabel label="标题" yaml-key="title" /></template>
                        <n-input v-model:value="metaForm.title" />
                      </n-form-item>
                      <n-form-item>
                        <template #label><FieldLabel label="状态" yaml-key="governance.status" /></template>
                        <n-select v-model:value="metaForm.status" :options="statusOptions" />
                      </n-form-item>
                      <n-form-item>
                        <template #label><FieldLabel label="负责人" yaml-key="governance.owner" /></template>
                        <n-input v-model:value="metaForm.owner" placeholder="负责人" />
                      </n-form-item>
                      <n-form-item class="is-span-2">
                        <template #label><FieldLabel label="人工备注" yaml-key="curated.notes" /></template>
                        <n-input v-model:value="metaForm.curated_notes" type="textarea" :rows="2" placeholder="请输入备注" />
                      </n-form-item>
                    </div>
                  </n-form>
                  <div class="side-actions" style="margin-top: 8px">
                    <n-button type="primary" size="small" :loading="saving" @click="saveMeta()">保存元数据</n-button>
                    <n-button
                      v-if="doc.meta?.governance?.update_state === 'needs_review' && ['reviewed', 'published'].includes(metaForm.status)"
                      size="small"
                      :loading="saving"
                      @click="saveMeta(true)"
                    >确认已复核</n-button>
                  </div>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">
                      标签 ({{ tagDetails.effective_tags.length }})
                      <n-tag v-if="hasTagChanges" size="tiny" type="warning" style="margin-left: 6px">未保存</n-tag>
                    </span>
                    <div class="side-head-actions">
                      <n-button v-if="tagDetails.llm_tags.length > 0" size="tiny" text type="primary" @click="adoptLlmTags">采纳 LLM</n-button>
                      <n-button size="tiny" text type="primary" :loading="saving" @click="loadDoc">刷新</n-button>
                    </div>
                  </div>
                  <div class="side-tag-wrap">
                    <n-tag
                      v-for="t in tagDetails.effective_tags"
                      :key="t"
                      size="small"
                      closable
                      :type="tagOriginType(t)"
                      :style="tagEdit.excluded_tags.includes(t) ? 'opacity: 0.45; text-decoration: line-through' : ''"
                      @close="excludeEffectiveTag(t)"
                    >{{ t }}</n-tag>
                    <span v-if="tagDetails.effective_tags.length === 0" class="side-empty">暂无标签</span>
                  </div>
                  <div class="side-legend">
                    <n-tag size="tiny" type="success" :bordered="false">人工</n-tag>
                    <n-tag size="tiny" type="warning" :bordered="false">LLM</n-tag>
                    <n-tag size="tiny" type="info" :bordered="false">AST</n-tag>
                    <n-tag size="tiny" :bordered="false">规则</n-tag>
                    <span class="side-muted">· 点 × 快速排除</span>
                  </div>

                  <n-collapse style="margin-top: 8px">
                    <n-collapse-item title="按来源查看与人工调整标签" name="tag-manage">
                      <div class="side-tag-groups" style="margin-bottom: 10px">
                        <div class="side-tag-row">
                          <span class="side-tag-row__k">规则</span>
                          <div class="side-tag-row__v">
                            <n-tag v-for="t in tagDetails.rule_tags" :key="t" size="tiny" :bordered="false">{{ t }}</n-tag>
                            <span v-if="tagDetails.rule_tags.length === 0" class="side-muted">-</span>
                          </div>
                        </div>
                        <div class="side-tag-row">
                          <span class="side-tag-row__k">AST</span>
                          <div class="side-tag-row__v">
                            <n-tag v-for="t in tagDetails.ast_tags" :key="t" size="tiny" type="info" :bordered="false">{{ t }}</n-tag>
                            <span v-if="tagDetails.ast_tags.length === 0" class="side-muted">-</span>
                          </div>
                        </div>
                        <div class="side-tag-row">
                          <span class="side-tag-row__k">LLM</span>
                          <div class="side-tag-row__v">
                            <n-tag v-for="t in tagDetails.llm_tags" :key="t" size="tiny" type="warning" :bordered="false">{{ t }}</n-tag>
                            <span v-if="tagDetails.llm_tags.length === 0" class="side-muted">-</span>
                          </div>
                        </div>
                        <div v-if="tagDetails.symbol_tags.length" class="side-tag-row">
                          <span class="side-tag-row__k">符号</span>
                          <div class="side-tag-row__v">
                            <n-tag v-for="t in visibleSymbolTags" :key="t" size="tiny" :bordered="false">{{ t }}</n-tag>
                            <n-button
                              v-if="tagDetails.symbol_tags.length > 8"
                              size="tiny"
                              text
                              type="primary"
                              @click="showAllSymbolTags = !showAllSymbolTags"
                            >
                              {{ showAllSymbolTags ? '收起' : `展开 (${tagDetails.symbol_tags.length})` }}
                            </n-button>
                          </div>
                        </div>
                      </div>
                      <n-form label-placement="top" size="small" :show-feedback="false" class="side-compact-form">
                        <div class="side-form-grid">
                          <n-form-item class="is-span-2">
                            <template #label><FieldLabel label="人工补充标签" yaml-key="curated.extra_tags" /></template>
                            <n-select
                              v-model:value="tagEdit.extra_tags"
                              multiple
                              filterable
                              tag
                              clearable
                              placeholder="选择或输入 <namespace>:<value> 回车"
                              :options="knownTagOptions"
                            />
                          </n-form-item>
                          <n-form-item class="is-span-2">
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
                          <n-form-item class="is-span-2">
                            <template #label><FieldLabel label="高级：编辑 LLM 标签" yaml-key="llm_tags" /></template>
                            <n-select
                              v-model:value="tagEdit.llm_tags"
                              multiple
                              filterable
                              tag
                              clearable
                              placeholder="选择或输入 <namespace>:<value> 回车"
                              :options="knownTagOptions"
                            />
                          </n-form-item>
                        </div>
                      </n-form>
                      <div class="side-actions" style="margin-top: 8px">
                        <n-button type="primary" size="small" :loading="saving" @click="saveTags">保存标签</n-button>
                        <n-button size="small" :disabled="!hasTagChanges" @click="resetTagEdit">重置</n-button>
                      </div>
                    </n-collapse-item>
                  </n-collapse>
                  <div v-if="hasTagChanges" class="side-actions" style="margin-top: 8px">
                    <n-button type="primary" size="small" :loading="saving" @click="saveTags">保存标签修改</n-button>
                    <n-button size="small" @click="resetTagEdit">重置</n-button>
                  </div>
                </div>
              </n-tab-pane>

              <n-tab-pane name="extract" :tab="`知识提炼 (${extractionItems.length})`">
                <div class="side-summary-grid">
                  <div class="side-kv">
                    <span class="side-kv__k">提炼状态</span>
                    <span class="side-kv__v"><n-tag size="tiny" type="info">{{ doc.llm_processing_state }}</n-tag></span>
                  </div>
                  <div class="side-kv">
                    <span class="side-kv__k">Profile</span>
                    <span class="side-kv__v side-mono">{{ doc.last_applied?.profile_id || '-' }}</span>
                  </div>
                  <div class="side-kv">
                    <span class="side-kv__k">采用时间</span>
                    <span class="side-kv__v">{{ doc.last_applied?.applied_at || '-' }}</span>
                  </div>
                </div>

                <div class="side-inline-controls" style="margin-top: 8px">
                  <n-select v-model:value="selectedProfile" size="small" placeholder="选择提炼 Profile (可选)" clearable :options="profileOptions" style="flex: 1; min-width: 140px" />
                  <n-button size="small" type="primary" @click="submitExtract('submit')">发起提炼</n-button>
                  <n-button size="small" @click="submitExtract('rerun')">重跑</n-button>
                  <n-button v-if="doc.pending_extraction_job" size="small" type="warning" @click="router.push({ name: 'quality', query: { doc: docId, job: doc.pending_extraction_job.job_id } })">
                    审核候选稿
                  </n-button>
                </div>

                <div v-if="extractionItems.length" class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">已提炼知识 ({{ extractionItems.length }})</span>
                    <div class="side-badge-row">
                      <n-tag size="tiny" type="success">Fact {{ kindCounts.fact }}</n-tag>
                      <n-tag size="tiny" type="warning">Conflict {{ kindCounts.conflict }}</n-tag>
                      <n-tag size="tiny" type="info">Question {{ kindCounts.open_question }}</n-tag>
                    </div>
                  </div>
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
                        <div class="side-collapse-head">
                          <n-tag size="tiny" :type="kindTagType(item.kind)">{{ item.kind }}</n-tag>
                          <span class="side-collapse-title">{{ item.title }}</span>
                        </div>
                      </template>
                      <div class="side-extract-body">{{ item.content }}</div>
                      <div v-if="(item.evidences || []).length" class="side-evidence-box">
                        <div class="side-evidence-box__title">原文证据 ({{ item.evidences.length }})</div>
                        <div v-for="(ev, eidx) in item.evidences" :key="eidx" class="side-evidence-line">
                          <n-tag size="tiny" type="default">{{ ev.input_id || 'primary' }} L{{ ev.start_line }}-L{{ ev.end_line }}</n-tag>
                          <span class="side-evidence-quote">{{ ev.quote }}</span>
                        </div>
                      </div>
                    </n-collapse-item>
                  </n-collapse>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">最近任务 ({{ (doc.recent_jobs || []).length }})</span>
                  </div>
                  <div v-if="(doc.recent_jobs || []).length === 0" class="side-empty">暂无提炼任务</div>
                  <div v-for="j in doc.recent_jobs || []" :key="j.job_id" class="side-job-row">
                    <span class="side-mono">{{ j.job_id }} ({{ j.profile_id }})</span>
                    <n-tag size="tiny">{{ j.status }}</n-tag>
                  </div>
                </div>
              </n-tab-pane>

              <n-tab-pane name="relations" :tab="`关联图谱 (${totalRelationsCount})`">
                <n-alert
                  v-if="doc.relations_status === 'projection_pending'"
                  type="warning"
                  :show-icon="true"
                  style="margin-bottom: 10px"
                >
                  图谱投影尚未就绪（projection_pending），当前不展示关联。请运行 <code>kb-cli index</code> 完成投影刷新。
                </n-alert>
                <div class="side-section" style="border-top: 0; margin-top: 0; padding-top: 0">
                  <div class="side-section__head">
                    <span class="side-section__title">Outgoing 关联 ({{ outgoingRelations.length }})</span>
                    <n-space size="small" align="center">
                      <span class="side-muted">显示已排除</span>
                      <n-switch :value="includeRejected" size="small" :loading="relationsLoading" @update:value="reloadRelationVisibility" />
                    </n-space>
                    <n-button size="tiny" secondary type="primary" @click="openInGraph()">在全局图谱中查看</n-button>
                  </div>
                  <div v-if="outgoingRelations.length === 0" class="side-empty">暂无文档级 Outgoing 关联</div>
                  <div v-for="r in visibleOutgoing" :key="`${r.target_doc_id}-${r.relation_type}`" class="rel-card">
                    <div class="rel-card__head">
                      <div class="rel-card__target">
                        <span class="rel-arrow">→</span>
                        <button type="button" class="rel-link" @click="router.push(`/docs/${r.target_doc_id}`)">
                          {{ docTitle(r.target_doc_id) }}
                        </button>
                      </div>
                      <div class="rel-card__ops">
                        <n-button
                          v-if="r.origin === 'codegraph' && (r.edge_ids?.length || 0) > 1"
                          size="tiny"
                          type="primary"
                          text
                          @click="openInGraph('code')"
                        >
                          在图谱中逐条管理 ({{ r.edge_ids.length }})
                        </n-button>
                        <n-button
                          v-else-if="r.effective_state !== 'rejected' && r.edge_id"
                          size="tiny"
                          type="error"
                          text
                          @click="removeRelation(r, 'out')"
                        >
                          删除
                        </n-button>
                      </div>
                    </div>
                    <div class="rel-card__badges">
                      <n-tag size="tiny" type="info">{{ r.relation_type }}</n-tag>
                      <n-tag v-if="r.effective_state === 'rejected'" size="tiny" type="error">已排除</n-tag>
                      <n-tag v-if="r.origin === 'codegraph'" size="tiny" type="success">CodeGraph</n-tag>
                      <n-tag v-else-if="r.origin === 'markdown'" size="tiny">正文链接</n-tag>
                      <span class="rel-id">{{ r.target_doc_id }}</span>
                    </div>
                    <div v-if="r.note" class="rel-card__note">{{ r.note }}</div>
                    <div v-if="r.effective_state === 'rejected' && r.reason" class="rel-card__note">排除原因：{{ r.reason }}</div>
                  </div>
                  <button
                    v-if="outgoingRelations.length > 6"
                    type="button"
                    class="side-more-btn"
                    @click="showAllOutgoing = !showAllOutgoing"
                  >
                    {{ showAllOutgoing ? '收起' : `展开全部 ${outgoingRelations.length} 条` }}
                  </button>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">Incoming 关联 ({{ incomingRelations.length }})</span>
                  </div>
                  <div v-if="incomingRelations.length === 0" class="side-empty">暂无文档级 Incoming 关联</div>
                  <div v-for="r in visibleIncoming" :key="`${r.source_doc_id}-${r.relation_type}`" class="rel-card">
                    <div class="rel-card__head">
                      <div class="rel-card__target">
                        <span class="rel-arrow">←</span>
                        <button type="button" class="rel-link" @click="router.push(`/docs/${r.source_doc_id}`)">
                          {{ docTitle(r.source_doc_id) }}
                        </button>
                      </div>
                      <div class="rel-card__ops">
                        <n-button
                          v-if="r.origin === 'codegraph' && (r.edge_ids?.length || 0) > 1"
                          size="tiny"
                          type="primary"
                          text
                          @click="openInGraph('code')"
                        >
                          在图谱中逐条管理 ({{ r.edge_ids.length }})
                        </n-button>
                        <n-button
                          v-else-if="r.effective_state !== 'rejected' && r.edge_id"
                          size="tiny"
                          type="error"
                          text
                          @click="removeRelation(r, 'in')"
                        >
                          删除
                        </n-button>
                      </div>
                    </div>
                    <div class="rel-card__badges">
                      <n-tag size="tiny" type="success">{{ r.relation_type }}</n-tag>
                      <n-tag v-if="r.effective_state === 'rejected'" size="tiny" type="error">已排除</n-tag>
                      <n-tag v-if="r.origin === 'codegraph'" size="tiny" type="info">CodeGraph</n-tag>
                      <n-tag v-else-if="r.origin === 'markdown'" size="tiny">正文链接</n-tag>
                      <span class="rel-id">{{ r.source_doc_id }}</span>
                    </div>
                    <div v-if="r.note" class="rel-card__note">{{ r.note }}</div>
                    <div v-if="r.effective_state === 'rejected' && r.reason" class="rel-card__note">排除原因：{{ r.reason }}</div>
                  </div>
                  <button
                    v-if="incomingRelations.length > 6"
                    type="button"
                    class="side-more-btn"
                    @click="showAllIncoming = !showAllIncoming"
                  >
                    {{ showAllIncoming ? '收起' : `展开全部 ${incomingRelations.length} 条` }}
                  </button>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">添加文档关联</span>
                  </div>
                  <div class="side-add-rel">
                    <n-select
                      v-model:value="newRelTarget"
                      filterable
                      clearable
                      placeholder="搜索并选择目标文档..."
                      size="small"
                      :options="docTargetOptions"
                    />
                    <div class="side-inline-controls">
                      <n-select v-model:value="newRelType" :options="relationTypeOptions" size="small" style="width: 130px; flex: 0 0 auto" />
                      <n-input v-model:value="newRelNote" placeholder="备注 (可选)" size="small" style="flex: 1; min-width: 110px" />
                      <n-button size="small" type="primary" :disabled="!newRelTarget" :loading="relSaving" @click="addRelation()">添加</n-button>
                    </div>
                  </div>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">补充推荐关联 ({{ relationSuggestions.length }})</span>
                    <n-button size="tiny" text type="primary" @click="loadRelationSuggestions" :loading="suggestionsLoading">刷新推荐</n-button>
                  </div>
                  <div v-if="relationSuggestions.length === 0" class="side-empty">暂无推荐关联候选</div>
                  <div v-for="s in relationSuggestions" :key="s.target_doc_id" class="rel-card">
                    <div class="rel-card__head">
                      <div class="rel-card__target">
                        <n-tag size="tiny" type="warning" style="flex: 0 0 auto">{{ s.suggested_type }}</n-tag>
                        <button type="button" class="rel-link" @click="router.push(`/docs/${s.target_doc_id}`)">
                          {{ s.title || s.target_doc_id }}
                        </button>
                      </div>
                      <n-button size="tiny" type="primary" secondary @click="adoptSuggestion(s)">采纳</n-button>
                    </div>
                    <div v-if="s.reason" class="rel-card__note">{{ s.reason }}</div>
                  </div>
                </div>

                <div v-if="doc.meta?.category === 'code' && docCodeGraph" class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">本文件 CodeGraph 关系</span>
                  </div>
                  <n-collapse
                    :key="`cg-${docId}-${docCodeGraph.symbols?.length || 0}-${docCodeGraph.outgoing_edges?.length || 0}-${docCodeGraph.incoming_edges?.length || 0}`"
                    :default-expanded-names="cgExpandedNames"
                  >
                    <n-collapse-item
                      v-if="(docCodeGraph.symbols || []).length > 0"
                      :title="`本文件符号 (${docCodeGraph.symbols.length})`"
                      name="symbols"
                    >
                      <div style="max-height: 240px; overflow-y: auto">
                        <div v-for="s in docCodeGraph.symbols" :key="s.symbol_id" class="rel-card">
                          <div class="rel-card__head">
                            <div class="rel-card__target">
                              <n-tag size="tiny" type="info">{{ s.kind }}</n-tag>
                              <code class="side-mono">{{ s.qualified_name || s.name }}</code>
                              <span class="side-muted">L{{ s.start_line }}-L{{ s.end_line }}</span>
                            </div>
                            <div class="rel-card__ops">
                              <n-button size="tiny" text type="primary" @click="quickQuery('callers', s.qualified_name || s.name)">Callers</n-button>
                              <n-button size="tiny" text type="primary" @click="quickQuery('callees', s.qualified_name || s.name)">Callees</n-button>
                            </div>
                          </div>
                        </div>
                      </div>
                    </n-collapse-item>
                    <n-collapse-item
                      v-if="(docCodeGraph.outgoing_edges || []).length > 0"
                      :title="`对外依赖 (${docCodeGraph.outgoing_edges.length})`"
                      name="outgoing"
                    >
                      <div style="max-height: 240px; overflow-y: auto">
                        <div v-for="(e, idx) in docCodeGraph.outgoing_edges" :key="idx" class="rel-card">
                          <div class="rel-card__head">
                            <div class="rel-card__target">
                              <n-tag size="tiny" :type="edgeStatusType(e.resolution_status)">{{ e.edge_type }}</n-tag>
                              <button
                                v-if="e.target_doc_id && e.target_doc_id !== docId"
                                type="button"
                                class="rel-link"
                                @click="router.push(`/docs/${e.target_doc_id}`)"
                              >
                                <code class="side-mono">{{ e.target_qname || e.target_name }}</code>
                              </button>
                              <code v-else class="side-mono">{{ e.target_name }}</code>
                            </div>
                            <span class="side-muted">L{{ e.line_no }}</span>
                          </div>
                        </div>
                      </div>
                    </n-collapse-item>
                    <n-collapse-item
                      v-if="(docCodeGraph.incoming_edges || []).length > 0"
                      :title="`被外部调用/引用 (${docCodeGraph.incoming_edges.length})`"
                      name="incoming"
                    >
                      <div style="max-height: 240px; overflow-y: auto">
                        <div v-for="(e, idx) in docCodeGraph.incoming_edges" :key="idx" class="rel-card">
                          <div class="rel-card__head">
                            <div class="rel-card__target">
                              <n-tag size="tiny" type="success">{{ e.edge_type }}</n-tag>
                              <button type="button" class="rel-link" @click="router.push(`/docs/${e.source_doc_id}`)">
                                <code class="side-mono">{{ e.source_qname || e.file_path }}</code>
                              </button>
                            </div>
                            <span class="side-muted">{{ e.file_path }}:{{ e.line_no }}</span>
                          </div>
                        </div>
                      </div>
                    </n-collapse-item>
                  </n-collapse>
                </div>

                <div class="side-section">
                  <div class="side-section__head">
                    <span class="side-section__title">CodeGraph 查询</span>
                  </div>
                  <div class="side-inline-controls" style="margin-bottom: 8px">
                    <n-select v-model:value="cgMode" :options="cgModeOptions" size="small" style="width: 108px; flex: 0 0 auto" />
                    <n-input v-model:value="cgQuery" placeholder="符号 / 表名 / 配置键..." size="small" style="flex: 1; min-width: 120px" @keyup.enter="queryCodeGraph" />
                    <n-button size="small" type="primary" :loading="cgLoading" @click="queryCodeGraph">查询</n-button>
                  </div>
                  <template v-if="cgResult">
                    <div v-if="(cgResult.symbols || []).length > 0" style="margin-bottom: 8px">
                      <div class="side-sub-label">符号 ({{ cgResult.symbols.length }})</div>
                      <div v-for="s in cgResult.symbols" :key="s.symbol_id" class="rel-card">
                        <div class="rel-card__head">
                          <div class="rel-card__target">
                            <n-tag size="tiny" type="info">{{ s.kind }}</n-tag>
                            <code class="side-mono">{{ s.qualified_name || s.name }}</code>
                            <span class="side-muted">L{{ s.start_line }}-L{{ s.end_line }}</span>
                          </div>
                          <div class="rel-card__ops">
                            <n-button size="tiny" text type="primary" @click="quickQuery('callers', s.qualified_name || s.name)">Callers</n-button>
                            <n-button size="tiny" text type="primary" @click="quickQuery('callees', s.qualified_name || s.name)">Callees</n-button>
                          </div>
                        </div>
                      </div>
                    </div>
                    <div v-if="(cgResult.edges || []).length > 0" style="margin-bottom: 8px">
                      <div class="side-sub-label">依赖边 ({{ cgResult.edges.length }})</div>
                      <div v-for="(e, idx) in cgResult.edges" :key="idx" class="rel-card">
                        <div class="rel-card__head">
                          <div class="rel-card__target">
                            <n-tag size="tiny" :type="e.resolution_status === 'resolved' ? 'success' : 'default'">{{ e.edge_type }}</n-tag>
                            <code class="side-mono">{{ e.target_name }}</code>
                          </div>
                          <span class="side-muted">{{ e.file_path }}:{{ e.line_no }}</span>
                        </div>
                      </div>
                    </div>
                    <n-collapse>
                      <n-collapse-item title="原始 JSON 结果" name="cg-json">
                        <n-code :code="JSON.stringify(cgResult, null, 2)" language="json" word-wrap />
                      </n-collapse-item>
                    </n-collapse>
                  </template>
                </div>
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
const showAllOutgoing = ref(false)
const showAllIncoming = ref(false)
const includeRejected = ref(false)
const relationsLoading = ref(false)
const relationRequestId = ref(0)
const outgoingRelations = computed<any[]>(() => doc.value?.relations?.outgoing || [])
const incomingRelations = computed<any[]>(() => doc.value?.relations?.incoming || [])
const totalRelationsCount = computed(() => outgoingRelations.value.length + incomingRelations.value.length)
const visibleOutgoing = computed(() => (showAllOutgoing.value ? outgoingRelations.value : outgoingRelations.value.slice(0, 6)))
const visibleIncoming = computed(() => (showAllIncoming.value ? incomingRelations.value : incomingRelations.value.slice(0, 6)))
const docTitleMap = computed(() => {
  const map = new Map<string, string>()
  for (const item of docTargetOptions.value) {
    const title = item.label.replace(/\s+\[[^\]]+\]$/, '')
    map.set(item.value, title)
  }
  return map
})

function docTitle(id: string): string {
  return docTitleMap.value.get(id) || id
}

function copyDocId() {
  void navigator.clipboard?.writeText(docId.value).then(() => {
    message.success('已复制 doc_id')
  })
}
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

function openInGraph(scope?: string): void {
  const query: Record<string, string> = { focus: `doc:${docId.value}` }
  if (scope) query.scope = scope
  router.push({ name: 'graph', query })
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
  relationRequestId.value += 1
  relationsLoading.value = false
  conflictBanner.value = ''
  rawSourceInfo.value = null
  docCodeGraph.value = null
  viewTarget.value = 'doc'
  try {
    const res = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}?include_rejected=${includeRejected.value}`)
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

async function reloadRelationVisibility(include: boolean) {
  const requestId = ++relationRequestId.value
  const currentDocId = docId.value
  const previous = includeRejected.value
  includeRejected.value = include
  relationsLoading.value = true
  try {
    const res = await apiFetch(`/api/docs/${encodeURIComponent(currentDocId)}?include_rejected=${include}`)
    if (requestId !== relationRequestId.value || currentDocId !== docId.value || doc.value?.doc_id !== currentDocId) return
    doc.value = { ...doc.value, relations: res.relations }
  } catch (e: any) {
    if (requestId === relationRequestId.value && currentDocId === docId.value) {
      includeRejected.value = previous
      message.error(e.message || '加载关联失败')
    }
  } finally {
    if (requestId === relationRequestId.value) relationsLoading.value = false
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
  if (draftContent.value === (doc.value?.content || '')) {
    editMode.value = false
    message.info('正文无变化')
    return
  }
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

// Relation writes only change metadata. Refresh the document without the full
// reload, which would also discard unsaved edits in the editor. When the body
// changed elsewhere while the editor holds unsaved edits, keep the page as it is:
// adopting the new revision would let a later save overwrite that change.
async function refreshAfterRelationChange(): Promise<boolean> {
  const res = await apiFetch(`/api/docs/${encodeURIComponent(docId.value)}?include_rejected=${includeRejected.value}`)
  const baseContent = doc.value?.content || ''
  const draftDirty = draftContent.value !== baseContent
  if (draftDirty && (res.content || '') !== baseContent) {
    conflictBanner.value = `正文已被其他会话修改（磁盘 Rev ${res.meta?.governance?.revision ?? '?'}），已保留未保存的正文；请先保存或放弃正文修改，再刷新页面。`
    return false
  }
  doc.value = res
  if (!draftDirty) {
    draftContent.value = res.content || ''
    // No unsaved body remains, so a banner about preserving it is out of date.
    conflictBanner.value = ''
  }
  loadRelationSuggestions()
  return true
}

// Relation writes are versioned by this document. A 409 means another session
// changed it first: say so and refresh, so that a retry carries the new revision.
async function handleRelationConflict(e: any, action: string): Promise<boolean> {
  if (!(e instanceof ApiError) || e.status !== 409) return false
  const stale = e.detail?.code === 'REVISION_MISMATCH'
  let refreshed = false
  if (stale) {
    try {
      refreshed = await refreshAfterRelationChange()
    } catch {
      refreshed = false
    }
  }
  message.error(
    stale
      ? `版本冲突：磁盘已是 Rev ${e.detail?.current_revision ?? '?'}，${action}未提交${refreshed ? '，已刷新，请重试' : ''}`
      : e.message || `${action}失败`,
  )
  return true
}

async function addRelation(targetId?: string, relType?: string, note?: string, action: 'add' | 'edit' = 'add') {
  const tid = targetId || newRelTarget.value
  const rtype = relType || newRelType.value
  const rnote = note !== undefined ? note : newRelNote.value.trim()
  if (!tid) return
  relSaving.value = true
  try {
    const existing = (doc.value?.relations?.outgoing || []).find((edge: any) => edge.target_doc_id === tid && edge.relation_type === rtype)
    const res = await apiFetch<{ revision?: number | null }>('/api/knowledge/edges', {
      method: 'POST',
      body: JSON.stringify({
        source_doc_id: docId.value,
        target_doc_id: tid,
        predicate: rtype,
        action: existing ? (action === 'add' ? 'edit' : action) : 'add',
        expected_revision: doc.value.meta.governance.revision,
        note: rnote || null,
        reason: existing ? 'Updated editorial relationship' : 'Added editorial relationship',
      }),
    })
    if (typeof res.revision === 'number') doc.value.meta.governance.revision = res.revision
    message.success('已添加文档关联')
    if (!targetId) {
      newRelTarget.value = null
      newRelNote.value = ''
    }
    await refreshAfterRelationChange()
  } catch (e: any) {
    if (await handleRelationConflict(e, '添加关联')) return
    message.error(e.message || '添加关联失败')
  } finally {
    relSaving.value = false
  }
}

async function adoptSuggestion(s: any) {
  await addRelation(s.target_doc_id, s.suggested_type, s.reason)
}

async function removeRelation(r: any, direction: 'out' | 'in' = 'out') {
  try {
    const expectedRevision = direction === 'in'
      ? r.source_revision
      : doc.value.meta.governance.revision
    const payload: Record<string, unknown> = {
      edge_id: r.edge_id,
      predicate: r.relation_type,
      action: 'delete',
      reason: 'Removed relationship',
    }
    if (typeof expectedRevision === 'number') {
      payload.expected_revision = expectedRevision
    }
    const res = await apiFetch<{ revision?: number | null }>('/api/knowledge/edges', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
    if (direction === 'out' && typeof res.revision === 'number') {
      doc.value.meta.governance.revision = res.revision
    }
    message.success('已删除关联')
    await refreshAfterRelationChange()
  } catch (e: any) {
    if (await handleRelationConflict(e, '删除关联')) return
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

<style scoped>
.doc-detail-page {
  display: flex;
  flex-direction: column;
  height: calc(100dvh - 88px);
  overflow: hidden;
}

.doc-detail-header {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
  margin-bottom: 10px;
}

.doc-split {
  flex: 1;
  min-height: 0;
}

.doc-main-wrap {
  height: 100%;
  min-height: 0;
  overflow: hidden;
  padding-right: 8px;
}

.doc-pane-card {
  height: 100%;
  overflow: hidden;
}

.doc-main-scroll {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
}

.doc-side-wrap {
  height: 100%;
  min-height: 0;
  overflow: hidden;
  padding-left: 8px;
}

.doc-side-tabs {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
}

.doc-side-tabs :deep(.n-tabs-nav) {
  flex: 0 0 auto;
}

.doc-side-tabs :deep(.n-tabs-tab) {
  font-size: 13px;
  padding: 6px 0;
}

.doc-side-tabs :deep(.n-tabs-pane-wrapper) {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}

.doc-side-tabs :deep(.n-tab-pane) {
  box-sizing: border-box;
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
}

.side-summary-grid {
  background: #f8faf9;
  border: 1px solid #e6ece8;
  border-radius: 8px;
  display: grid;
  gap: 6px;
  padding: 8px 10px;
}

.side-summary-grid.is-two-col {
  gap: 8px 12px;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.side-kv {
  display: flex;
  flex-direction: column;
  font-size: 12px;
  gap: 2px;
  min-width: 0;
}

.side-kv__k {
  color: #7b8780;
  font-size: 10.5px;
  line-height: 1.2;
}

.side-kv__v {
  color: #1f2d26;
  font-weight: 500;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.side-mono {
  cursor: pointer;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
}

.side-section {
  border-top: 1px solid #eef2ef;
  margin-top: 10px;
  padding-top: 10px;
}

.side-section__head {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
  margin-bottom: 8px;
}

.side-section__title {
  color: #2f3b34;
  font-size: 12px;
  font-weight: 650;
  white-space: nowrap;
}

.side-head-actions {
  align-items: center;
  display: flex;
  gap: 10px;
}

.side-lock-inline {
  align-items: center;
  color: #5b6760;
  display: flex;
  font-size: 11.5px;
  gap: 6px;
}

.side-form-grid {
  display: grid;
  gap: 8px 10px;
  grid-template-columns: repeat(2, minmax(0, 1fr));
}

.side-form-grid .is-span-2 {
  grid-column: span 2;
}

.side-compact-form :deep(.n-form-item-label) {
  font-size: 11.5px;
  min-height: 0;
  padding-bottom: 3px;
}

.side-actions {
  display: flex;
  gap: 8px;
}

.side-tag-wrap {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}

.side-legend {
  align-items: center;
  color: #6b7280;
  display: flex;
  flex-wrap: wrap;
  font-size: 11px;
  gap: 6px;
}

.side-muted {
  color: #8a958e;
  font-size: 11px;
}

.side-empty {
  color: #9ca3af;
  font-size: 12px;
  padding: 4px 0;
}

.side-tag-groups {
  display: grid;
  gap: 8px;
}

.side-tag-row {
  display: grid;
  gap: 4px;
}

.side-tag-row__k {
  color: #5b6760;
  font-size: 11px;
  font-weight: 600;
}

.side-tag-row__v {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.side-inline-controls {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.side-badge-row {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}

.side-collapse-head {
  align-items: center;
  display: flex;
  gap: 6px;
  min-width: 0;
}

.side-collapse-title {
  font-size: 12.5px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.side-extract-body {
  color: #2c3a32;
  font-size: 12.5px;
  line-height: 1.55;
  margin-bottom: 8px;
  white-space: pre-wrap;
}

.side-evidence-box {
  background: #f8faf9;
  border: 1px solid #e6ece8;
  border-radius: 6px;
  padding: 6px 8px;
}

.side-evidence-box__title {
  color: #5b6760;
  font-size: 11px;
  font-weight: 600;
  margin-bottom: 4px;
}

.side-evidence-line {
  font-size: 12px;
  line-height: 1.45;
  margin-bottom: 4px;
}

.side-evidence-quote {
  color: #444;
  margin-left: 6px;
  overflow-wrap: anywhere;
}

.side-job-row {
  align-items: center;
  border-bottom: 1px dashed #eef2ef;
  display: flex;
  font-size: 11.5px;
  justify-content: space-between;
  padding: 5px 0;
}

.side-add-rel {
  display: grid;
  gap: 6px;
}

.side-sub-label {
  color: #4b564f;
  font-size: 11px;
  font-weight: 600;
  margin-bottom: 4px;
}

.rel-card {
  background: #f8faf9;
  border: 1px solid #e6ece8;
  border-radius: 8px;
  margin-bottom: 6px;
  padding: 7px 9px;
}

.rel-card__head {
  align-items: center;
  display: flex;
  gap: 6px;
  justify-content: space-between;
}

.rel-card__target {
  align-items: center;
  display: flex;
  flex: 1;
  gap: 5px;
  min-width: 0;
}

.rel-arrow {
  color: #8a958e;
  flex: 0 0 auto;
  font-size: 12px;
}

.rel-link {
  background: transparent;
  border: 0;
  color: #1e6b43;
  cursor: pointer;
  font-size: 12.5px;
  font-weight: 600;
  min-width: 0;
  overflow: hidden;
  padding: 0;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rel-link:hover {
  text-decoration: underline;
}

.rel-card__ops {
  display: flex;
  flex: 0 0 auto;
  gap: 6px;
}

.rel-card__badges {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 4px 6px;
  margin-top: 4px;
}

.rel-id {
  color: #7c8880;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10.5px;
  overflow-wrap: anywhere;
}

.rel-card__note {
  color: #3f4a43;
  font-size: 11.5px;
  line-height: 1.45;
  margin-top: 4px;
  overflow-wrap: anywhere;
  white-space: normal;
}

.side-more-btn {
  background: transparent;
  border: 0;
  color: #258252;
  cursor: pointer;
  font-size: 11.5px;
  padding: 2px 4px;
}
</style>
