<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { triggerHaptic } from '@/api'
import { NBadge } from 'naive-ui'
import {
  SpeedometerOutline, BarChartOutline, ReceiptOutline, KeyOutline,
  CartOutline, GiftOutline, PeopleOutline, SettingsOutline,
  GridOutline, ChevronForwardOutline, CloseOutline,
} from '@vicons/ionicons5'

const props = defineProps<{ pendingSlipsCount: number }>()
const route = useRoute()
const router = useRouter()
const showMore = ref(false)

// 5 uncrowded bottom tabs; the rest live in the More sheet so labels
// never clip and Config is always one tap away.
const mainItems = computed(() => [
  { path: '/overview', label: 'Overview', icon: SpeedometerOutline },
  { path: '/insights', label: 'Insights', icon: BarChartOutline },
  { path: '/slips', label: 'Slips', icon: ReceiptOutline, badge: props.pendingSlipsCount },
  { path: '/keys', label: 'Keys', icon: KeyOutline },
])
const moreItems = [
  { path: '/purchases', label: 'Sales', desc: 'Purchases history', icon: CartOutline },
  { path: '/redeems', label: 'Redeem', desc: 'Voucher codes', icon: GiftOutline },
  { path: '/customers', label: 'Users', desc: 'Customer wallets', icon: PeopleOutline },
  { path: '/settings', label: 'Config', desc: 'Settings · servers · plans', icon: SettingsOutline, highlight: true },
]
const moreActive = computed(() => moreItems.some((i) => route.path.startsWith(i.path)))
watch(() => route.path, () => { showMore.value = false })
function navigate(path: string) { triggerHaptic('light'); showMore.value = false; router.push(path) }
function toggleMore() { triggerHaptic('light'); showMore.value = !showMore.value }
</script>

<template>
  <div>
    <Transition name="sheet-fade"><div v-if="showMore" class="more-backdrop" @click="showMore = false" /></Transition>
    <Transition name="sheet-slide">
      <div v-if="showMore" class="more-sheet" role="menu" aria-label="More pages">
        <div class="sheet-handle" />
        <div class="sheet-head">
          <span class="sheet-title">More</span>
          <button class="sheet-close" aria-label="Close" @click="showMore = false"><CloseOutline class="sheet-close-icon" /></button>
        </div>
        <button v-for="item in moreItems" :key="item.path" class="more-item"
          :class="{ active: route.path.startsWith(item.path), highlight: item.highlight }" @click="navigate(item.path)">
          <span class="more-icon-wrap"><component :is="item.icon" class="more-icon" /></span>
          <span class="more-text"><span class="more-label">{{ item.label }}</span><span class="more-desc">{{ item.desc }}</span></span>
          <ChevronForwardOutline class="more-chevron" />
        </button>
      </div>
    </Transition>
    <nav class="mobile-nav">
      <button v-for="item in mainItems" :key="item.path" class="mobile-nav-item"
        :class="{ active: route.path.startsWith(item.path) }" @click="navigate(item.path)">
        <div class="icon-wrap">
          <component :is="item.icon" class="mobile-icon" />
          <NBadge v-if="item.badge && item.badge > 0" :value="item.badge" type="warning" class="badge-dot" :dot="true" />
        </div>
        <span class="item-label">{{ item.label }}</span>
      </button>
      <button class="mobile-nav-item" :class="{ active: moreActive || showMore }" @click="toggleMore">
        <div class="icon-wrap"><GridOutline class="mobile-icon" /></div>
        <span class="item-label">More</span>
      </button>
    </nav>
  </div>
</template>

<style scoped>
.mobile-nav{position:fixed;bottom:0;left:0;right:0;height:60px;background:rgba(10,15,28,.92);backdrop-filter:blur(20px) saturate(1.4);-webkit-backdrop-filter:blur(20px) saturate(1.4);border-top:1px solid rgba(167,139,250,.18);display:flex;align-items:stretch;z-index:1000;padding-bottom:env(safe-area-inset-bottom,0px)}
.mobile-nav-item{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;background:transparent;border:none;color:var(--text-4);gap:3px;padding:6px 2px;min-width:0;cursor:pointer;transition:color .15s ease;position:relative}
.mobile-nav-item.active{color:var(--accent)}
.mobile-nav-item.active::before{content:'';position:absolute;top:0;width:28px;height:3px;border-radius:0 0 4px 4px;background:linear-gradient(90deg,#a78bfa,#10b981)}
.icon-wrap{position:relative;display:flex}
.mobile-icon{width:21px;height:21px;transition:transform .15s ease}
.mobile-nav-item.active .mobile-icon{transform:translateY(-1px) scale(1.06)}
.badge-dot{position:absolute;top:-2px;right:-6px}
.item-label{font-size:11px;font-weight:650;white-space:nowrap}
.more-backdrop{position:fixed;inset:0;background:rgba(2,6,16,.62);backdrop-filter:blur(3px);z-index:1001}
.more-sheet{position:fixed;left:10px;right:10px;bottom:calc(70px + env(safe-area-inset-bottom,0px));z-index:1002;padding:10px 12px 14px;border-radius:22px;background:radial-gradient(320px 160px at 10% -30%,rgba(167,139,250,.35),transparent 65%),radial-gradient(320px 180px at 95% 120%,rgba(16,185,129,.32),transparent 65%),linear-gradient(150deg,rgba(30,27,75,.94),rgba(10,17,32,.97) 55%,rgba(6,60,45,.92));border:1px solid rgba(167,139,250,.28);box-shadow:0 24px 60px rgba(0,0,0,.55),inset 0 1px 0 rgba(255,255,255,.09);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px)}
.sheet-handle{width:40px;height:4px;border-radius:4px;background:rgba(255,255,255,.25);margin:2px auto 10px}
.sheet-head{display:flex;align-items:center;justify-content:space-between;padding:0 4px 8px}
.sheet-title{font-size:15px;font-weight:800;color:var(--text-1)}
.sheet-close{width:30px;height:30px;border-radius:10px;border:1px solid rgba(255,255,255,.12);background:rgba(255,255,255,.06);color:var(--text-2);display:flex;align-items:center;justify-content:center;cursor:pointer}
.sheet-close-icon{width:16px;height:16px}
.more-item{width:100%;display:flex;align-items:center;gap:13px;text-align:left;padding:13px 12px;margin-top:8px;border-radius:16px;cursor:pointer;background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.08);color:var(--text-1);transition:transform .12s ease,border-color .12s ease}
.more-item:active{transform:scale(.985)}
.more-item.active{border-color:rgba(16,185,129,.55);background:rgba(16,185,129,.1)}
.more-item.highlight{border-color:rgba(167,139,250,.45)}
.more-icon-wrap{width:42px;height:42px;flex:none;border-radius:13px;display:flex;align-items:center;justify-content:center;color:#6ee7b7;background:linear-gradient(145deg,rgba(124,58,237,.35),rgba(16,185,129,.25));border:1px solid rgba(167,139,250,.3)}
.more-icon{width:21px;height:21px}
.more-text{flex:1;min-width:0;display:flex;flex-direction:column;gap:1px}
.more-label{font-size:15px;font-weight:750}
.more-desc{font-size:12px;color:var(--text-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.more-chevron{width:17px;height:17px;color:var(--text-4);flex:none}
.sheet-fade-enter-active,.sheet-fade-leave-active{transition:opacity .18s ease}
.sheet-fade-enter-from,.sheet-fade-leave-to{opacity:0}
.sheet-slide-enter-active{transition:opacity .22s ease,transform .22s cubic-bezier(.22,1,.36,1)}
.sheet-slide-leave-active{transition:opacity .16s ease,transform .16s ease}
.sheet-slide-enter-from,.sheet-slide-leave-to{opacity:0;transform:translateY(16px) scale(.98)}
@media (prefers-reduced-motion:reduce){.sheet-slide-enter-from,.sheet-slide-leave-to{transform:none}}
</style>
