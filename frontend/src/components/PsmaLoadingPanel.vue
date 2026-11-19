<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(defineProps<{
  bytes?: number
  stage?: 'metadata' | 'images' | 'slices'
}>(), { bytes: 0, stage: 'metadata' })
const stages = [
  { id: 'metadata', label: '检查信息', message: '正在读取本次检查的影像信息' },
  { id: 'images', label: '影像准备', message: '正在准备 MRI、PET 与前列腺轮廓' },
  { id: 'slices', label: '切片显示', message: '正在生成首屏切片' },
]
const current = computed(() => Math.max(0, stages.findIndex(stage => stage.id === props.stage)))
const prepared = computed(() => (props.bytes / 1048576).toLocaleString('zh-CN', { maximumFractionDigits: 1 }))
</script>

<template>
  <section class="loading-stage" aria-label="影像加载" aria-busy="true">
    <div class="loading-card">
      <div class="loading-heading">
        <span class="loading-spinner" aria-hidden="true" />
        <div><h4>正在准备影像</h4><p role="status">{{ stages[current].message }}</p></div>
      </div>
      <div class="loading-bar" role="progressbar" aria-label="影像准备进度"><span /></div>
      <div class="loading-detail"><span v-if="bytes > 0">已准备 {{ prepared }} MB</span><span v-else>正在连接影像数据</span></div>
      <ol class="loading-steps" aria-label="准备步骤">
        <li v-for="(step,index) in stages" :key="step.id" :class="{ complete:index < current, current:index === current }" :aria-current="index === current ? 'step' : undefined">
          <span aria-hidden="true">{{ index < current ? '✓' : index + 1 }}</span>{{ step.label }}
        </li>
      </ol>
    </div>
  </section>
</template>

<style scoped>
.loading-stage { display: grid; min-height: clamp(300px, 54dvh, 620px); padding: 30px 20px; place-items: center; background: #f4f7fb; border: 1px solid #e0e8f1; border-radius: 8px; }
.loading-card { width: min(100%, 560px); padding: 34px; border: 1px solid #d7e3f0; border-radius: 12px; background: #fff; box-shadow: 0 12px 36px #1b426110; }
.loading-heading { display: flex; align-items: center; gap: 18px; }
h4 { margin: 0; color: #183854; font-size: 21px; }
p { margin: 8px 0 0; color: #5c7187; font-size: 14px; }
.loading-spinner { flex: none; width: 38px; height: 38px; border: 4px solid #e1ecf7; border-top-color: #2467b2; border-radius: 50%; animation: spin 1s linear infinite; }
.loading-bar { height: 9px; overflow: hidden; margin-top: 28px; border-radius: 8px; background: #e6eef7; }
.loading-bar span { display: block; width: 40%; height: 100%; border-radius: inherit; background: #2467b2; animation: advance 1.6s ease-in-out infinite; }
.loading-detail { min-height: 20px; margin-top: 10px; color: #52708e; font-size: 13px; font-variant-numeric: tabular-nums; }
.loading-steps { display: flex; justify-content: space-between; gap: 12px; margin: 25px 0 0; padding: 22px 0 0; border-top: 1px solid #e8edf3; list-style: none; }
.loading-steps li { display: flex; align-items: center; gap: 8px; color: #7d8b9c; font-size: 13px; }
.loading-steps li span { display: grid; width: 23px; height: 23px; place-items: center; border: 1px solid #cbd6e2; border-radius: 50%; font-size: 12px; }
.loading-steps .current { color: #2467b2; font-weight: 600; }
.loading-steps .current span { border-color: #2467b2; background: #2467b2; color: #fff; }
.loading-steps .complete { color: #25867a; }
.loading-steps .complete span { border-color: #82b8b0; }
@keyframes spin { to { transform: rotate(360deg); } }
@keyframes advance { from { transform: translateX(-100%); } to { transform: translateX(350%); } }
@media (max-width: 600px) { .loading-card { padding: 25px 20px; } .loading-steps { gap: 8px; } .loading-steps li { gap: 5px; font-size: 12px; } }
@media (prefers-reduced-motion: reduce) { .loading-spinner, .loading-bar span { animation: none; } }
</style>
