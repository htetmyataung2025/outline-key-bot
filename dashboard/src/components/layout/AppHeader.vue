<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { triggerHaptic } from '@/api'
import { RefreshOutline, LogOutOutline } from '@vicons/ionicons5'

// Owner design overview-mobile-menu.html top bar: ☰ icon-btn, conic
// H&E logo, Control Center + v2.1, sub, right pills (live, clock,
// Admin), refresh / logout icon buttons. Pills show real state only.
const props = defineProps<{
  pendingSlipsCount?: number
  refreshing?: boolean
  liveMode?: 'stream' | 'poll' | 'off'
}>()
const emit = defineEmits(['refresh', 'logout', 'toggle'])

const yangonTime = ref('')
let timer: any = null
function tick() {
  yangonTime.value =
    new Date().toLocaleTimeString('en-GB', { timeZone: 'Asia/Yangon' }) + ' MMT'
}
onMounted(() => { tick(); timer = setInterval(tick, 1000) })
onUnmounted(() => { if (timer) clearInterval(timer) })

function handleRefresh() { triggerHaptic('light'); emit('refresh') }
function handleLogout() { triggerHaptic('light'); emit('logout') }
function handleToggle() { triggerHaptic('light'); emit('toggle') }
</script>

<template>
  <header class="top">
    <button class="icon-btn" aria-label="Menu" @click="handleToggle">☰</button>
    <div class="logo">H&amp;E</div>
    <div class="brand-text">
      <div class="title">Control Center <span class="ver">v2.1</span></div>
      <div class="sub">H &amp; E Premium VPN</div>
    </div>
    <div class="top-right">
      <span v-if="props.liveMode === 'off'" class="pill gray">● OFF</span>
      <span v-else class="pill">● Sync Online</span>
      <span class="pill gray clock">{{ yangonTime }}</span>
      <span class="pill">Admin</span>
      <button class="icon-btn" aria-label="Refresh" :disabled="refreshing" :aria-busy="refreshing" @click="handleRefresh">
        <span v-if="refreshing" class="btn-spinner" />
        <RefreshOutline v-else class="btn-icon" />
      </button>
      <button class="icon-btn" aria-label="Logout" @click="handleLogout">
        <LogOutOutline class="btn-icon" />
      </button>
    </div>
  </header>
</template>

<style scoped>
.top{grid-column:1/-1;display:flex;align-items:center;gap:12px;padding:0 18px;height:62px;background:rgba(255,255,255,.04);border-bottom:1px solid rgba(255,255,255,.1);backdrop-filter:blur(14px);position:relative;z-index:2;min-width:0}
.icon-btn{width:38px;height:38px;flex:none;border-radius:11px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.06);color:#dbe2ff;cursor:pointer;font-size:16px;display:grid;place-items:center;transition:transform .18s cubic-bezier(.34,1.6,.64,1);-webkit-tap-highlight-color:transparent}
.icon-btn:active{transform:scale(.9)}
.icon-btn:disabled{opacity:.7;cursor:default}
.btn-icon{width:16px;height:16px}
.btn-spinner{width:15px;height:15px;border:2px solid rgba(148,163,184,.25);border-top-color:currentColor;border-radius:50%;animation:loader-rotate .7s linear infinite}
@keyframes loader-rotate{to{transform:rotate(360deg)}}
.logo{width:40px;height:40px;border-radius:50%;flex:none;display:grid;place-items:center;font-weight:900;font-size:13px;color:#fff;background:conic-gradient(#8b5cf6,#06b6d4,#db2777,#8b5cf6)}
.brand-text{min-width:0}
.title{font-size:17px;font-weight:900;display:flex;align-items:center;gap:8px;color:#eef0ff;white-space:nowrap}
.ver{font-size:10px;font-weight:800;color:#34d399;border:1px solid rgba(52,211,153,.5);border-radius:99px;padding:2px 8px}
.sub{font-size:11px;color:#c4b5fd;white-space:nowrap}
.top-right{margin-left:auto;display:flex;align-items:center;gap:9px;flex:none}
.pill{background:rgba(52,211,153,.15);color:#34d399;padding:6px 12px;border-radius:99px;font-size:11px;font-weight:800;white-space:nowrap}
.pill.gray{background:rgba(255,255,255,.07);color:#aab3d6}
@media (max-width:760px){
  .top{padding:0 12px;gap:10px}
  /* Mobile topbar: hamburger + logo + title only. Sync/Admin/clock
     pills, v2.1 and sub hidden (refresh/logout live in the drawer). */
  .sub,.ver,.top-right{display:none}
  .brand-text{flex:1;min-width:0;overflow:hidden}
  .title{font-size:17px;overflow:hidden;text-overflow:ellipsis}
}
</style>
