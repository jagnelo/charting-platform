<template>
  <select
    v-if="available"
    class="session-hours-toggle"
    data-testid="session-hours-toggle"
    aria-label="Session hours"
    title="Session hours"
    :value="modelValue"
    @change="$emit('update:modelValue', ($event.target as HTMLSelectElement).value as IntradaySessionMode)"
  >
    <option value="regular">Regular hours</option>
    <option value="extended">Extended hours</option>
  </select>
</template>

<script setup lang="ts">
import type { IntradaySessionMode } from '@/lib/sessions'
defineProps<{ modelValue: IntradaySessionMode; available: boolean }>()
defineEmits<{ 'update:modelValue': [mode: IntradaySessionMode] }>()
</script>

<style scoped>
.session-hours-toggle {
  height: 18px;
  background: rgba(20, 20, 20, 0.85);
  border: 1px solid #2a2a2a;
  border-radius: 3px;
  color: #888;
  font-family: monospace;
  font-size: 10px;
  padding: 0 2px;
  cursor: pointer;
  outline: none;
}
.session-hours-toggle:hover { color: #ccc; border-color: #555; }
.session-hours-toggle:focus-visible { border-color: #64b5f6; }
</style>
