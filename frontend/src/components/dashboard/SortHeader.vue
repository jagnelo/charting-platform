<template>
  <button
    type="button"
    class="sort-header"
    :class="{ sorted: direction !== 'none' }"
    :aria-sort="direction"
    :title="`Sort by ${label}`"
    @click="controls.toggleSort(columnKey)"
  >
    <span>{{ label }}</span>
    <span class="sort-indicator" aria-hidden="true">{{ indicator }}</span>
  </button>
</template>

<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{
  controls: {
    toggleSort: (key: string) => void
    ariaSort: (key: string) => 'ascending' | 'descending' | 'none'
  }
  columnKey: string
  label: string
}>()

const direction = computed(() => props.controls.ariaSort(props.columnKey))
const indicator = computed(() =>
  direction.value === 'ascending' ? '▲' : direction.value === 'descending' ? '▼' : '↕',
)
</script>

<style scoped>
.sort-header {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: #888;
  font: inherit;
  font-size: 11px;
  text-align: inherit;
  cursor: pointer;
  white-space: nowrap;
}
.sort-header:hover, .sort-header.sorted { color: #e0e0e0; }
.sort-header:focus-visible { outline: 1px solid #64b5f6; }
.sort-indicator { font-size: 9px; opacity: 0.6; }
.sort-header.sorted .sort-indicator { opacity: 1; color: #64b5f6; }
</style>
