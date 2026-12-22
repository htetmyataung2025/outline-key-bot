<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { triggerHaptic } from '@/api'
import { RefreshOutline, LogOutOutline } from '@vicons/ionicons5'
// Real H&E logo embedded as base64 (binary push fails UTF-8)
const heLogo = 'data:image/jpeg;base64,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'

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
    <img class="logo" :src="heLogo" alt="H&E" />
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
.logo{width:40px;height:40px;border-radius:50%;flex:none;object-fit:contain;background:#fff;border:1px solid rgba(255,255,255,.14)}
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
