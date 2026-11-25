<script setup lang="ts">
import { computed } from 'vue'
import type { ReadingSource } from '../../api/reading'

const props = defineProps<{ source: ReadingSource | null; frameIndex?: number; disabled?: boolean }>()
const emit = defineEmits<{ select: [index: number] }>()

const formatter = new Intl.NumberFormat('en-US', { useGrouping: false, maximumSignificantDigits: 8 })
const options = computed(() => {
  if (props.source?.kind !== 'dwi') return []
  const { volume_count: count, diffusion_b_values: values } = props.source.image
  const labels = values?.length === count ? values : []
  if (count <= 1 && labels[0] == null) return []
  const seen = new Set<number>(), duplicates = new Set<number>()
  for (const value of labels) {
    if (value == null) continue
    if (seen.has(value)) duplicates.add(value)
    seen.add(value)
  }
  return Array.from({ length: count }, (_, index) => {
    const value = labels[index]
    const label = value == null ? `第 ${index + 1} 组`
      : `b=${formatter.format(value)}${duplicates.has(value) ? ` · 第 ${index + 1} 组` : ''}`
    return { index, value, label }
  }).sort((a, b) => (a.value ?? Infinity) - (b.value ?? Infinity) || a.index - b.index)
})
const known = computed(() => options.value.some(option => option.value != null))
const buttons = computed(() => options.value.length <= 3 && options.value.every(option => option.value != null))
const label = computed(() => known.value ? 'DWI b 值' : 'DWI 影像组')
</script>

<template>
  <div v-if="options.length" class="dwi-frames" :title="known ? 'b 值单位 s/mm²' : undefined">
    <span v-if="options.length === 1">{{ options[0]!.label }} s/mm²</span>
    <template v-else-if="buttons">
      <span>{{ label }}</span>
      <ElButtonGroup role="group" :aria-label="label">
        <ElButton v-for="item in options" :key="item.index" size="small"
          :type="frameIndex === item.index ? 'primary' : 'default'" :aria-pressed="frameIndex === item.index"
          :disabled="disabled" @click="emit('select', item.index)">{{ item.label }}</ElButton>
      </ElButtonGroup>
    </template>
    <ElSelect v-else :model-value="frameIndex" size="small" :aria-label="label" :placeholder="label" :disabled="disabled"
      @change="emit('select', $event)">
      <ElOption v-for="item in options" :key="item.index" :label="item.label" :value="item.index" />
    </ElSelect>
  </div>
</template>

<style scoped>
.dwi-frames { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; flex: 0 0 auto; }
.dwi-frames > span { font-size: 11px; }
.dwi-frames .el-select { width: 144px; }
.dwi-frames .el-button { padding-inline: 8px; }
</style>
