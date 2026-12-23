<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'
import { triggerHaptic } from '@/api'
import { RefreshOutline, LogOutOutline } from '@vicons/ionicons5'
// Owner H&E logo: transparent PNG (white bg removed), embedded
// as base64 (binary push fails UTF-8). No circle, no background.
import { heLogo } from '@/logo'

// Owner design overview-mobile-menu.html top bar: ☰ icon-btn, conic
// H&E logo, Control Center + v2.1, sub, right pills (live, clock,
// Admin), refresh / logout icon buttons. Pills show real state only.
const props = defineProps<{
  pendingSlipsCount?: number
  expiringTodayCount?: number | null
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
      <div class="title">Control Center <span class="ver">v2.1</span><span v-if="props.expiringTodayCount !== null && props.expiringTodayCount !== undefined" class="exp-today-badge" title="Expiration Today">⏰ Today {{ props.expiringTodayCount }}</span></div>
      <div class="sub">H &amp; E Premium VPN</div>
    </div>
    <button class="sync-btn" aria-label="Sync" :disabled="refreshing" :aria-busy="refreshing" @click="handleRefresh">
      <span v-if="refreshing" class="btn-spinner" />
      <RefreshOutline v-else class="btn-icon" />
      <span>Sync</span>
    </button>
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
.top{grid-column:1/-1;display:flex;align-items:center;gap:12px;padding:env(safe-area-inset-top,0px) calc(18px + env(safe-area-inset-right,0px)) 0 calc(18px + env(safe-area-inset-left,0px));height:calc(62px + env(safe-area-inset-top,0px));background:rgba(255,255,255,.04);border-bottom:1px solid rgba(255,255,255,.1);backdrop-filter:blur(14px);position:relative;z-index:2;min-width:0}
.icon-btn{width:38px;height:38px;flex:none;border-radius:11px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.06);color:#dbe2ff;cursor:pointer;font-size:16px;display:grid;place-items:center;transition:transform .18s cubic-bezier(.34,1.6,.64,1);-webkit-tap-highlight-color:transparent}
.icon-btn:active{transform:scale(.9)}
.icon-btn:disabled{opacity:.7;cursor:default}
.btn-icon{width:16px;height:16px}
.btn-spinner{width:15px;height:15px;border:2px solid rgba(148,163,184,.25);border-top-color:currentColor;border-radius:50%;animation:loader-rotate .7s linear infinite}
@keyframes loader-rotate{to{transform:rotate(360deg)}}
.logo{height:36px;width:auto;flex:none;object-fit:contain;background:transparent}
.brand-text{min-width:0}
.title{font-size:17px;font-weight:900;display:flex;align-items:center;gap:8px;color:#eef0ff;white-space:nowrap}
.ver{font-size:10px;font-weight:800;color:#34d399;border:1px solid rgba(52,211,153,.5);border-radius:99px;padding:2px 8px}
.exp-today-badge{flex:none;font-size:10px;font-weight:900;color:#fff;background:#ef4444;border:1px solid #f87171;border-radius:99px;padding:2px 8px;box-shadow:0 0 10px rgba(239,68,68,.5);white-space:nowrap}
.sub{font-size:11px;color:#c4b5fd;white-space:nowrap}
.sync-btn{margin-left:auto;flex:none;display:flex;align-items:center;gap:6px;height:34px;padding:0 14px;border:none;border-radius:99px;background:linear-gradient(135deg,#34d399,#10b981);color:#04150d;font-size:12.5px;font-weight:900;cursor:pointer;box-shadow:0 4px 16px rgba(52,211,153,.35);transition:transform .18s cubic-bezier(.34,1.6,.64,1);-webkit-tap-highlight-color:transparent}
.sync-btn:active{transform:scale(.92)}
.sync-btn:disabled{opacity:.7}
.top-right{margin-left:0;display:flex;align-items:center;gap:9px;flex:none}
.pill{background:rgba(52,211,153,.15);color:#34d399;padding:6px 12px;border-radius:99px;font-size:11px;font-weight:800;white-space:nowrap}
.pill.gray{background:rgba(255,255,255,.07);color:#aab3d6}
@media (max-width:760px){
  .top{padding:env(safe-area-inset-top,0px) calc(12px + env(safe-area-inset-right,0px)) 0 calc(12px + env(safe-area-inset-left,0px));gap:10px}
  /* Mobile topbar: hamburger + logo + title only. Sync/Admin/clock
     pills, v2.1 and sub hidden (refresh/logout live in the drawer). */
  .sub,.ver,.top-right{display:none}
  .brand-text{flex:1;min-width:0;overflow:hidden}
  .title{font-size:15px;gap:6px;overflow:hidden}
  .exp-today-badge{font-size:9px;padding:2px 6px}
  .sync-btn{height:32px;padding:0 11px;font-size:12px}
}
</style>
