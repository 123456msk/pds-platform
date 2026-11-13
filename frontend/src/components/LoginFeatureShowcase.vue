<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Document, Monitor, Picture, Share } from '@element-plus/icons-vue'
import type { CarouselInstance } from 'element-plus'

const features = [
  { key: 'viewing', title: '多模态阅片', summary: 'MRI / PSMA PET / CT 同屏对照', icon: Monitor },
  { key: 'analysis', title: '智能辅助分析', summary: '病灶识别 · 分级评估 · 融合分析', icon: Share },
  { key: 'report', title: '诊断报告协同', summary: '结构化报告 · 团队协作 · 临床闭环', icon: Document },
]
const carousel = ref<CarouselInstance>()
const active = ref(0)
const motionPreference = window.matchMedia('(prefers-reduced-motion: reduce)')
const reducedMotion = ref(motionPreference.matches)
const hovered = ref(false)
const visible = ref(!document.hidden)
const autoplay = computed(() => !reducedMotion.value && !hovered.value && visible.value)

function select(index: number) { carousel.value?.setActiveItem(index) }
function visibilityChanged() { visible.value = !document.hidden }
function preferenceChanged(event: MediaQueryListEvent) { reducedMotion.value = event.matches }
onMounted(() => {
  document.addEventListener('visibilitychange', visibilityChanged)
  motionPreference.addEventListener('change', preferenceChanged)
})
onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', visibilityChanged)
  motionPreference.removeEventListener('change', preferenceChanged)
})
</script>

<template>
  <section class="showcase" aria-label="平台功能介绍" aria-roledescription="轮播" @mouseenter="hovered = true" @mouseleave="hovered = false">
    <div class="showcase-stage">
      <ElCarousel ref="carousel" class="showcase-carousel" height="var(--showcase-stage)" :interval="4500" :autoplay="autoplay" indicator-position="none" arrow="never" @change="active = $event">
        <ElCarouselItem name="viewing" :aria-hidden="active !== 0">
          <div class="showcase-slide" role="group" aria-label="1 / 3 多模态阅片">
            <svg viewBox="0 0 250 200" aria-hidden="true">
              <defs>
                <radialGradient id="pdsHotspot" cx="50%" cy="50%" r="50%">
                  <stop offset="0%" stop-color="#e8944a" stop-opacity=".92" />
                  <stop offset="55%" stop-color="#eaa463" stop-opacity=".46" />
                  <stop offset="100%" stop-color="#eaa463" stop-opacity="0" />
                </radialGradient>
              </defs>
              <rect x="9" y="14" width="232" height="172" rx="13" fill="#ffffff" stroke="#d5e3f1" stroke-width="1.2" />
              <rect x="24" y="27" width="40" height="9" rx="4.5" fill="#d8e6f4" />
              <rect x="70" y="27" width="32" height="9" rx="4.5" fill="#e9f1fa" />
              <rect x="108" y="27" width="32" height="9" rx="4.5" fill="#e9f1fa" />
              <circle cx="216" cy="31.5" r="3" fill="#d7e5f2" />
              <circle cx="205" cy="31.5" r="3" fill="#e6eff8" />
              <rect x="24" y="46" width="88" height="100" rx="8" fill="#f6fafd" stroke="#d6e5f2" />
              <ellipse cx="68" cy="96" rx="30" ry="34" fill="#eaf3fb" stroke="#b7d3e7" stroke-width="1.1" />
              <ellipse cx="68" cy="96" rx="16" ry="23" fill="none" stroke="#9dc1dc" stroke-width="1.3" />
              <path d="M68 66v60M44 96h48" stroke="#cfe0ee" stroke-dasharray="4 5" />
              <circle cx="63" cy="105" r="3.2" fill="#8fbcd8" stroke="#5f9dc4" stroke-width="1" />
              <rect x="122" y="46" width="88" height="100" rx="8" fill="#fdf8f3" stroke="#edded0" />
              <ellipse cx="166" cy="96" rx="30" ry="34" fill="#fdf2e7" stroke="#e2c5a6" stroke-width="1.1" />
              <ellipse cx="166" cy="96" rx="16" ry="23" fill="none" stroke="#d9b48f" stroke-width="1.3" />
              <circle cx="173" cy="86" r="15" fill="url(#pdsHotspot)" />
              <circle cx="173" cy="86" r="5.5" fill="#ef9d52" stroke="#c9843c" stroke-width="1" />
              <path d="M166 66v60M142 96h48" stroke="#efdfcd" stroke-dasharray="4 5" />
              <rect x="24" y="158" width="186" height="10" rx="5" fill="#eef4fb" />
              <rect x="24" y="158" width="112" height="10" rx="5" fill="#d3e4f3" />
              <circle cx="136" cy="163" r="7" fill="#ffffff" stroke="#9dc1dc" stroke-width="1.3" />
            </svg>
          </div>
        </ElCarouselItem>
        <ElCarouselItem name="analysis" :aria-hidden="active !== 1">
          <div class="showcase-slide" role="group" aria-label="2 / 3 智能辅助分析">
            <svg viewBox="0 0 250 200" aria-hidden="true">
              <rect x="9" y="14" width="232" height="172" rx="13" fill="#ffffff" stroke="#d5e3f1" stroke-width="1.2" />
              <rect x="24" y="27" width="72" height="9" rx="4.5" fill="#d8e6f4" />
              <rect x="196" y="25" width="30" height="13" rx="6.5" fill="#e6f1fb" />
              <circle cx="203" cy="31.5" r="2.6" fill="#3f8fc4" />
              <rect x="24" y="46" width="148" height="100" rx="8" fill="#f6fafd" stroke="#d6e5f2" />
              <ellipse cx="98" cy="96" rx="44" ry="36" fill="#eaf3fb" stroke="#b7d3e7" stroke-width="1.1" />
              <ellipse cx="98" cy="96" rx="23" ry="19" fill="none" stroke="#9dc1dc" stroke-width="1.2" />
              <path d="M98 60v72M54 96h88" stroke="#cfe0ee" stroke-dasharray="4 5" />
              <circle cx="112" cy="87" r="14" fill="url(#pdsHotspot)" />
              <circle cx="112" cy="87" r="5" fill="#ef9d52" stroke="#c9843c" stroke-width="1" />
              <path d="M88 79V63h16M136 79V63h-16M88 95v16h16M136 95v16h-16" fill="none" stroke="#3f8fc4" stroke-width="1.6" stroke-linecap="round" />
              <rect x="182" y="46" width="44" height="100" rx="8" fill="#f8fbfe" stroke="#dde8f3" />
              <rect x="191" y="56" width="26" height="5" rx="2.5" fill="#cfe0f0" />
              <rect x="191" y="67" width="26" height="24" rx="4" fill="#eaf3fb" stroke="#c9ddec" />
              <circle cx="204" cy="79" r="4.6" fill="#f0a968" stroke="#cd8b4d" />
              <rect x="191" y="99" width="26" height="4" rx="2" fill="#e4edf6" />
              <rect x="191" y="108" width="17" height="4" rx="2" fill="#e4edf6" />
              <rect x="191" y="117" width="21" height="4" rx="2" fill="#e4edf6" />
              <rect x="191" y="126" width="13" height="4" rx="2" fill="#e4edf6" />
              <rect x="24" y="158" width="58" height="12" rx="6" fill="#eef4fb" />
              <rect x="88" y="158" width="44" height="12" rx="6" fill="#f2f7fc" />
              <rect x="138" y="158" width="44" height="12" rx="6" fill="#f2f7fc" />
            </svg>
          </div>
        </ElCarouselItem>
        <ElCarouselItem name="report" :aria-hidden="active !== 2">
          <div class="showcase-slide" role="group" aria-label="3 / 3 诊断报告协同">
            <div class="report-illustration" aria-hidden="true"><div class="report-paper paper-back" /><div class="report-paper paper-front"><ElIcon><Document /></ElIcon><span class="paper-line title-line" /><span class="paper-line" /><span class="paper-line short-line" /><div class="paper-evidence"><ElIcon><Picture /></ElIcon><div><i /><i /><i /></div></div><span class="paper-line" /></div></div>
          </div>
        </ElCarouselItem>
      </ElCarousel>
    </div>
    <div class="showcase-tabs" aria-label="切换功能介绍">
      <button v-for="(feature, index) in features" :key="feature.key" type="button" :class="['showcase-tab', { active: active === index }]" :aria-pressed="active === index" @click="select(index)">
        <ElIcon><component :is="feature.icon" /></ElIcon>
        <span class="tab-copy"><strong>{{ feature.title }}</strong><small>{{ feature.summary }}</small></span>
      </button>
    </div>
  </section>
</template>

<style scoped>
.showcase { --showcase-stage: 296px; display: grid; grid-template-columns: minmax(0, 300px) minmax(0, 1fr); align-items: center; gap: clamp(22px, 2.6vw, 44px); width: 100%; max-width: 100%; margin-top: clamp(22px, 3.4vh, 44px); }
.showcase-stage { position: relative; min-width: 0; isolation: isolate; }
.showcase-stage::before { content: ''; position: absolute; z-index: -1; inset: -10% -12%; border-radius: 50%; background: radial-gradient(closest-side, #ffffffb0, #ffffff00 74%); }
.showcase-carousel { position: relative; overflow: hidden; }
.showcase-slide { display: grid; place-items: center; height: 100%; padding: 2px 0; box-sizing: border-box; }
.showcase-slide > svg { display: block; width: 100%; max-width: 310px; height: auto; filter: drop-shadow(0 14px 24px #35597f10); }
.showcase-tabs { min-width: 0; max-width: 400px; display: flex; flex-direction: column; gap: 8px; }
.showcase-tab { position: relative; display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: start; gap: 12px; width: 100%; padding: 14px 16px; border: 1px solid transparent; border-radius: 12px; background: transparent; text-align: left; color: #47596f; cursor: pointer; font: inherit; transition: background .22s ease, border-color .22s ease, box-shadow .22s ease, color .22s ease; }
.showcase-tab::before { content: ''; position: absolute; left: -1px; top: 50%; width: 3px; height: 26px; border-radius: 2px; background: linear-gradient(#0a7bd6, #00a89f); transform: translateY(-50%) scaleY(0); transform-origin: center; transition: transform .24s ease; }
.showcase-tab:hover { background: #f3f9ff9c; color: #263c57; }
.showcase-tab.active { color: #0f233b; background: #ffffffb4; border-color: #e4eef9; box-shadow: 0 12px 26px -22px #26466f80; }
.showcase-tab.active::before { transform: translateY(-50%) scaleY(1); }
.showcase-tab > .el-icon { margin-top: 2px; font-size: 20px; color: #79a4c6; transition: color .22s ease; }
.showcase-tab.active > .el-icon { color: #0a72c2; }
.tab-copy { min-width: 0; display: block; }
.tab-copy strong { display: block; font-size: 15px; font-weight: 600; letter-spacing: .2px; line-height: 1.5; }
.tab-copy small { display: block; margin-top: 4px; font-size: 12px; line-height: 1.6; color: #6b7d94; }
.showcase-tab.active .tab-copy small { color: #61758e; }
.report-illustration { position: relative; width: 200px; height: 206px; margin-left: -6px; }
.report-paper { position: absolute; width: 158px; height: 196px; border: 1px solid #cadbeb; border-radius: 7px; background: #ffffffed; box-shadow: 0 10px 26px #48729d0e; }
.paper-back { left: 6px; top: 12px; transform: rotate(-9deg); background: #f2f7fc; }
.paper-front { top: 4px; left: 22px; padding: 18px 16px; transform: rotate(3deg); }
.paper-front > .el-icon { font-size: 25px; color: #3e8cbb; margin-bottom: 12px; }
.paper-line { height: 5px; display: block; border-radius: 2px; background: #dce7f0; margin-bottom: 8px; }
.title-line { width: 72%; height: 7px; background: #aecde3; }
.short-line { width: 57%; }
.paper-evidence { display: flex; align-items: center; gap: 10px; margin: 10px 0; }
.paper-evidence > .el-icon { width: 52px; height: 42px; font-size: 30px; color: #a3bfd5; }
.paper-evidence > div { flex: 1; }
.paper-evidence i { display: block; height: 4px; background: #e0e9f1; margin-bottom: 7px; border-radius: 2px; }
@media (min-width: 1700px) { .showcase { --showcase-stage: 340px; grid-template-columns: minmax(0, 344px) minmax(0, 1fr); gap: 48px; } .showcase-slide > svg { max-width: 356px; } .showcase-tabs { max-width: 430px; } .showcase-tab { padding: 16px 18px; gap: 13px; } .showcase-tab > .el-icon { font-size: 22px; } .tab-copy strong { font-size: 16px; } .tab-copy small { font-size: 12.5px; margin-top: 5px; } }
@media (max-width: 1600px) { .showcase { --showcase-stage: 268px; grid-template-columns: minmax(0, 272px) minmax(0, 1fr); } .showcase-slide > svg { max-width: 282px; } .tab-copy strong { font-size: 14.5px; } .tab-copy small { font-size: 11.5px; } }
@media (max-width: 1300px) { .showcase { --showcase-stage: 232px; grid-template-columns: minmax(0, 226px) minmax(0, 1fr); gap: 20px; } .showcase-tabs { max-width: none; } .showcase-tab { gap: 10px; padding: 12px 13px; } .tab-copy strong { font-size: 14px; } .tab-copy small { font-size: 11px; } .report-illustration { transform: scale(.86); } }
@media (max-width: 1050px) { .showcase { --showcase-stage: 210px; grid-template-columns: minmax(0, 196px) minmax(0, 1fr); gap: 16px; } .showcase-tab { padding: 11px 11px 11px 12px; border-radius: 10px; } .tab-copy small { font-size: 10.5px; } .report-illustration { transform: scale(.78); } }
@media (max-width: 900px) { .showcase { --showcase-stage: 206px; grid-template-columns: minmax(0, 194px) minmax(0, 1fr); } }
@media (max-width: 760px) { .tab-copy small { display: none; } .showcase { --showcase-stage: 184px; grid-template-columns: minmax(0, 172px) minmax(0, 1fr); gap: 14px; } .showcase-tab { padding: 10px; } .showcase-tab > .el-icon { font-size: 18px; } }
@media (max-width: 640px) { .showcase { display: none; } }
@media (max-height: 800px) and (min-width: 1051px) { .showcase { --showcase-stage: 210px; margin-top: 20px; } .showcase-slide > svg { max-width: 224px; } .showcase-tab { padding-top: 10px; padding-bottom: 10px; } }
@media (prefers-reduced-motion: reduce) { .showcase-tab, .showcase-tab::before, .showcase-tab > .el-icon { transition: none; } :deep(.el-carousel__item) { transition: none; } }
</style>
