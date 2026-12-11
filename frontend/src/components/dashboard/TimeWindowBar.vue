<template>
  <div class="time-window-bar" role="group" :aria-label="ariaLabel">
    <button
      v-for="preset in presets"
      :key="preset.id"
      type="button"
      class="time-window-btn"
      :class="{ active: modelValue === preset.id }"
      :aria-pressed="modelValue === preset.id"
      :title="preset.title"
      @click="emit('update:modelValue', preset.id)"
    >
      {{ preset.label }}
    </button>
    <span v-if="modelValue === null" class="time-window-custom" title="Zoomed or panned">Custom</span>
  </div>
</template>

<script setup lang="ts">
import { TIME_WINDOWS, type TimeWindowId, type TimeWindowPreset } from '@/lib/dashboard/timeWindows'

withDefaults(
  defineProps<{
    /**
     * The active preset; ``null`` once the user zooms or pans to a custom
     * range; ``undefined`` before any window was chosen (nothing highlighted).
     */
    modelValue?: TimeWindowId | null
    presets?: readonly TimeWindowPreset[]
    ariaLabel?: string
  }>(),
  { modelValue: undefined, presets: () => TIME_WINDOWS, ariaLabel: 'Time window' },
)

const emit = defineEmits<{ 'update:modelValue': [value: TimeWindowId] }>()
</script>

<style scoped>
.time-window-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 2px;
  align-items: center;
  padding: 2px 4px;
}
.time-window-btn {
  padding: 1px 6px;
  font-size: 11px;
  line-height: 16px;
  border: 1px solid transparent;
  border-radius: 3px;
  background: transparent;
  color: #9aa0a6;
  cursor: pointer;
}
.time-window-btn:hover { color: #e0e0e0; border-color: #444; }
.time-window-btn.active { color: #fff; background: #2d4a6b; border-color: #3d6a9b; }
.time-window-btn:focus-visible { outline: 1px solid #64b5f6; }
.time-window-custom { margin-left: 4px; font-size: 11px; color: #ffb74d; }
</style>
