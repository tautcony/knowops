<template>
  <span class="field-label">
    <span>{{ label }}</span>
    <n-tooltip trigger="hover" placement="top">
      <template #trigger>
        <span class="field-info-icon" tabindex="0" :aria-label="yamlKey">
          <svg viewBox="0 0 16 16" width="13" height="13" fill="currentColor" aria-hidden="true">
            <path d="M8 1.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 0 0 0-13ZM0 8a8 8 0 1 1 16 0A8 8 0 0 1 0 8Zm8-2.25a.75.75 0 0 1 .75.75v4.5a.75.75 0 0 1-1.5 0V6.5A.75.75 0 0 1 8 5.75Zm0-2.5a.875.875 0 1 1 0 1.75.875.875 0 0 1 0-1.75Z" />
          </svg>
        </span>
      </template>
      <code>{{ yamlKey }}</code>
    </n-tooltip>
  </span>
</template>

<script setup lang="ts">
import { NTooltip } from 'naive-ui'

defineProps<{
  label: string
  yamlKey: string
}>()
</script>

<style scoped>
.field-label {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.field-info-icon {
  display: inline-flex;
  align-items: center;
  color: #9ca3af;
  cursor: help;
  transition: color 0.15s ease;
}

.field-info-icon:hover {
  color: #6b7280;
}
</style>
