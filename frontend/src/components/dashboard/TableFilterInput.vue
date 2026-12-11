<template>
  <div class="table-filter">
    <input
      :value="controls.query.value"
      type="search"
      :placeholder="placeholder"
      :aria-label="placeholder"
      title="Filter rows. Use column:text to match one column."
      @input="controls.query.value = ($event.target as HTMLInputElement).value"
    />
    <span class="table-filter-count" aria-live="polite">
      {{ controls.visibleRows.value.length }}<template v-if="controls.visibleRows.value.length !== controls.totalCount.value">/{{ controls.totalCount.value }}</template>
    </span>
  </div>
</template>

<script setup lang="ts">
import type { Ref } from 'vue'

withDefaults(
  defineProps<{
    controls: {
      query: Ref<string>
      visibleRows: Readonly<Ref<readonly unknown[]>>
      totalCount: Readonly<Ref<number>>
    }
    placeholder?: string
  }>(),
  { placeholder: 'Filter...' },
)
</script>

<style scoped>
.table-filter { display: flex; align-items: center; gap: 6px; padding: 2px 4px; }
.table-filter input {
  flex: 1;
  min-width: 0;
  padding: 2px 6px;
  font-size: 11px;
  border: 1px solid #333;
  border-radius: 3px;
  background: #1a1a1a;
  color: #e0e0e0;
}
.table-filter-count { font-size: 10px; color: #777; white-space: nowrap; }
</style>
