<script setup lang="ts">
import { ref, watch, computed, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { triggerHaptic } from '@/api'
import { useSidebar } from '@/composables/useSidebar'
import { NTag, NTooltip } from 'naive-ui'
import {
  MenuOutline,
  RefreshOutline,
  TimeOutline,
  ShieldCheckmarkOutline,
  LogOutOutline,
  KeyOutline,
  CloseOutline,
  SpeedometerOutline,
  BarChartOutline,
  ReceiptOutline,
  CartOutline,
  GiftOutline,
  PeopleOutline,
  SettingsOutline,
  ChevronForwardOutline,
} from '@vicons/ionicons5'

const props = defineProps<{
  pendingSlipsCount?: number
  refreshing?: boolean
  /** Push-channel health: 'stream' = SSE live, 'poll' = fallback polling, 'off' = down. */
  liveMode?: 'stream' | 'poll' | 'off'
}>()
const emit = defineEmits(['refresh', 'logout'])
const { isCollapsed, toggle: toggleSidebar } = useSidebar()

const yangonTime = ref('')
let timer: any = null

function updateClock() {
  const now = new Date()
  yangonTime.value = new Intl.DateTimeFormat('en-GB', {
    timeZone: 'Asia/Yangon',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: true,
  }).format(now)
}

function handleRefresh() {
  triggerHaptic('light')
  emit('refresh')
}

function handleLogout() {
  triggerHaptic('light')
  emit('logout')
}

function handleToggleSidebar() {
  triggerHaptic('light')
  toggleSidebar()
}

// Mobile hamburger menu: every page in one clean list, so the bottom
// bar can stay at 4 tabs (Overview / Insights / Keys / Config).
const route = useRoute()
const routeLabel = computed(() => ({'/overview':'Overview','/insights':'Insights','/slips':'Slips Queue','/purchases':'Purchases','/keys':'Access Keys','/redeems':'Redeem Codes','/customers':'Customers','/settings':'Settings'} as any)[route.path] || 'Overview')
const router = useRouter()
const showMenu = ref(false)
const menuItems = [
  { path: '/overview', label: 'Overview', desc: 'Servers & status', icon: SpeedometerOutline },
  { path: '/insights', label: 'Insights', desc: 'Revenue, tools & broadcast', icon: BarChartOutline },
  { path: '/slips', label: 'Slips', desc: 'Payment verification', icon: ReceiptOutline, badge: true },
  { path: '/keys', label: 'Keys', desc: 'Outline access keys', icon: KeyOutline },
  { path: '/purchases', label: 'Sales', desc: 'Purchases history', icon: CartOutline },
  { path: '/redeems', label: 'Redeem', desc: 'Voucher codes', icon: GiftOutline },
  { path: '/customers', label: 'Users', desc: 'Customer wallets', icon: PeopleOutline },
  { path: '/settings', label: 'Config', desc: 'Settings · servers · plans', icon: SettingsOutline },
]
watch(() => route.path, () => { showMenu.value = false })
function goTo(path: string) {
  triggerHaptic('light')
  showMenu.value = false
  if (route.path !== path) router.push(path)
}

onMounted(() => {
  updateClock()
  timer = setInterval(updateClock, 1000)
})

onUnmounted(() => {
  if (timer) clearInterval(timer)
})
</script>

<template>
  <header class="app-header">
    <div class="header-left">
      <!-- Sidebar Toggle: DESKTOP ONLY (Hidden on mobile) -->
      <NTooltip trigger="hover">
        <template #trigger>
          <button class="sidebar-toggle-btn desktop-only" @click="handleToggleSidebar">
            <MenuOutline class="toggle-icon" />
          </button>
        </template>
        {{ isCollapsed ? 'Expand Sidebar' : 'Collapse Sidebar' }}
      </NTooltip>

      

      <div class="brand">
        <div class="logo">H&amp;E</div>
        <div class="brand-text">
          <div class="title-row">
            <span class="app-title">Control Center</span>
            
          </div>
          <span class="app-subtitle">H &amp; E Premium VPN · {{ routeLabel }}</span>
        </div>
      </div>
    </div>

    <div class="header-actions">
      <!-- Live Indicator: reflects the actual push-channel state -->
      <NTooltip trigger="hover">
        <template #trigger>
          <div class="status-pill" :class="`mode-${liveMode || 'off'}`">
            <span class="pulse-dot"></span>
            <span class="status-label desktop-only">● Sync Online</span>
            <span class="status-label mobile-only">● Sync Online</span>
          </div>
        </template>
        {{
          liveMode === 'stream'
            ? 'Live push connected — updates arrive instantly'
            : liveMode === 'poll'
              ? 'Push unavailable — checking for changes every 30s'
              : 'Live sync offline'
        }}
      </NTooltip>

      <!-- Yangon Clock: Large Screen only -->
      <div class="clock-badge">
        <TimeOutline class="clock-icon" />
        <span class="time-text">{{ yangonTime }}</span>
        <span class="tz-label">MMT</span>
      </div>

      <!-- Admin Tag: Desktop only -->
      <NTag type="success" size="small" round :bordered="false" class="admin-badge desktop-only">
        <template #icon>
          <ShieldCheckmarkOutline />
        </template>
        Admin
      </NTag>

      <!-- Refresh Button -->
      <NTooltip trigger="hover">
        <template #trigger>
          <button
            class="action-icon-btn"
            :disabled="refreshing"
            :aria-busy="refreshing"
            @click="handleRefresh"
          >
            <span v-if="refreshing" class="btn-spinner" />
            <RefreshOutline v-else class="btn-icon" />
          </button>
        </template>
        Quick Refresh
      </NTooltip>

      <!-- Logout / Switch PIN -->
      <NTooltip trigger="hover">
        <template #trigger>
          <button class="action-icon-btn danger" @click="handleLogout">
            <LogOutOutline class="btn-icon" />
          </button>
        </template>
        Lock / Change PIN
      </NTooltip>
    </div>
    <Teleport to="body">
      <Transition name="menu-fade">
        <div v-if="showMenu" class="menu-backdrop" @click="showMenu = false" />
      </Transition>
      <Transition name="menu-slide">
        <aside v-if="showMenu" class="menu-drawer" aria-label="All pages">
          <div class="menu-head">
            <span class="menu-title">Control Center</span>
            <button class="menu-close" aria-label="Close menu" @click="showMenu = false">
              <CloseOutline class="menu-close-icon" />
            </button>
          </div>
          <button
            v-for="item in menuItems"
            :key="item.path"
            class="menu-item"
            :class="{ active: route.path.startsWith(item.path) }"
            @click="goTo(item.path)"
          >
            <span class="menu-icon-wrap"><component :is="item.icon" class="menu-icon" /></span>
            <span class="menu-text">
              <span class="menu-label">{{ item.label }}</span>
              <span class="menu-desc">{{ item.desc }}</span>
            </span>
            <span v-if="item.badge && props.pendingSlipsCount" class="menu-count">{{ props.pendingSlipsCount }}</span>
            <ChevronForwardOutline class="menu-chevron" />
          </button>
        </aside>
      </Transition>
    </Teleport>
  </header>
</template>

<style scoped>
.app-header {
  height: 60px;
  background: rgba(13, 19, 34, 0.92);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border-bottom: 1px solid rgba(255, 255, 255, 0.08);
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 16px;
  position: sticky;
  top: 0;
  z-index: 100;
}

@media (max-width: 767px) {
  .app-header {
    height: 52px;
    padding: 0 12px;
    /* Solid background: the translucent + blurred header lets scrolling
       cards bleed through, which reads as a hazy navbar on mobile. */
    background: #0d1322;
    backdrop-filter: none;
    -webkit-backdrop-filter: none;
  }
}

.header-left {
  display: flex;
  align-items: center;
  gap: 10px;
}

/* Sidebar Toggle: Desktop only */
.sidebar-toggle-btn {
  width: 34px;
  height: 34px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text-3);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: all 0.2s ease;
}

.sidebar-toggle-btn:hover {
  background: rgba(255, 255, 255, 0.08);
  color: var(--text-1);
  border-color: rgba(255, 255, 255, 0.15);
}

.toggle-icon {
  width: 18px;
  height: 18px;
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
}

.logo-badge {
  width: 32px;
  height: 32px;
  background: linear-gradient(135deg, rgba(16, 185, 129, 0.25) 0%, rgba(6, 182, 212, 0.15) 100%);
  border: 1px solid rgba(16, 185, 129, 0.35);
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}

.brand-key-icon {
  width: 17px;
  height: 17px;
  color: var(--accent);
}

.brand-text {
  display: flex;
  flex-direction: column;
}

.title-row {
  display: flex;
  align-items: center;
  gap: 6px;
}

.app-title {
  font-size: 14.5px;
  font-weight: 700;
  color: var(--text-1);
  letter-spacing: -0.2px;
  white-space: nowrap;
}

.version-tag {
  font-size: 11px;
  font-weight: 700;
  color: var(--accent);
  background: rgba(16, 185, 129, 0.12);
  border: 1px solid rgba(16, 185, 129, 0.25);
  padding: 1px 4px;
  border-radius: 4px;
}

.app-subtitle {
  font-size: 11.5px;
  color: var(--text-4);
  font-weight: 500;
  white-space: nowrap;
}

.header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}

.status-pill {
  display: flex;
  align-items: center;
  gap: 6px;
  background: rgba(16, 185, 129, 0.08);
  border: 1px solid rgba(16, 185, 129, 0.25);
  padding: 3px 8px;
  border-radius: 16px;
  transition: border-color 0.2s ease, background 0.2s ease;
}

/* Push stream down → poll fallback. Poll keeps the base green (still
   healthy — it just checks every 30s instead of streaming); the POLL/LIVE
   label and the tooltip carry the distinction. Offline is gray below. */
.status-pill.mode-off {
  background: rgba(148, 163, 184, 0.08);
  border-color: rgba(148, 163, 184, 0.25);
}

.status-pill.mode-off .pulse-dot {
  color: var(--text-3);
  background-color: var(--text-3);
  box-shadow: none;
  animation: none;
}

.status-pill.mode-off .status-label {
  color: var(--text-3);
}

.pulse-dot {
  width: 6px;
  height: 6px;
  background-color: var(--accent);
  border-radius: 50%;
  box-shadow: 0 0 6px var(--accent);
  animation: pulse 2s infinite;
}

@keyframes pulse {
  0% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0.7); }
  70% { transform: scale(1); box-shadow: 0 0 0 4px rgba(16, 185, 129, 0); }
  100% { transform: scale(0.95); box-shadow: 0 0 0 0 rgba(16, 185, 129, 0); }
}

.status-label {
  font-size: 11.5px;
  font-weight: 700;
  color: var(--accent);
  letter-spacing: 0.4px;
}

.clock-badge {
  display: none;
  align-items: center;
  gap: 6px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid rgba(255, 255, 255, 0.08);
  padding: 4px 8px;
  border-radius: 7px;
  font-size: 11.5px;
  color: var(--text-2);
  font-family: 'JetBrains Mono', monospace;
}

@media (min-width: 960px) {
  .clock-badge {
    display: flex;
  }
}

.clock-icon {
  width: 12px;
  height: 12px;
  color: var(--text-3);
}

.tz-label {
  font-size: 11px;
  color: var(--text-4);
  font-weight: 600;
}

.action-icon-btn {
  width: 32px;
  height: 32px;
  border-radius: 8px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  background: rgba(255, 255, 255, 0.03);
  color: var(--text-3);
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: all 0.2s ease;
}

.action-icon-btn:hover {
  background: rgba(255, 255, 255, 0.08);
  color: var(--text-1);
  border-color: rgba(255, 255, 255, 0.15);
}

.action-icon-btn.danger:hover {
  background: rgba(239, 68, 68, 0.15);
  color: var(--danger-soft);
  border-color: rgba(239, 68, 68, 0.3);
}

.action-icon-btn:disabled {
  opacity: 0.7;
  cursor: default;
}

.btn-icon {
  width: 15px;
  height: 15px;
}

.btn-spinner {
  width: 15px;
  height: 15px;
  border: 2px solid rgba(148, 163, 184, 0.25);
  border-top-color: currentColor;
  border-radius: 50%;
  animation: loader-rotate 0.7s linear infinite;
  flex-shrink: 0;
}

@keyframes loader-rotate {
  to { transform: rotate(360deg); }
}

/* Mobile hamburger + drawer */
.menu-btn {
  width: 38px; height: 38px; border-radius: 10px; flex: none;
  border: 1px solid rgba(255, 255, 255, 0.1);
  background: rgba(255, 255, 255, 0.04);
  color: var(--text-1);
  display: none; align-items: center; justify-content: center;
  cursor: pointer; position: relative;
  -webkit-tap-highlight-color: transparent;
}
.menu-badge {
  position: absolute; top: 7px; right: 7px;
  width: 8px; height: 8px; border-radius: 50%;
  background: var(--warn);
}
@media (max-width: 767px) {
  .menu-btn { display: flex; }
}
.menu-backdrop {
  position: fixed; inset: 0; z-index: 1100;
  background: rgba(2, 6, 16, 0.62);
}
.menu-drawer {
  position: fixed; top: 0; left: 0; bottom: 0; z-index: 1101;
  width: min(300px, 84vw);
  padding: calc(14px + env(safe-area-inset-top, 0px)) 14px calc(18px + env(safe-area-inset-bottom, 0px));
  overflow-y: auto;
  background: #0d1322;
  border-right: 1px solid rgba(167, 139, 250, 0.22);
  box-shadow: 24px 0 60px rgba(0, 0, 0, 0.5);
}
.menu-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 2px 2px 14px;
}
.menu-title { font-size: 16px; font-weight: 800; color: var(--text-1); }
.menu-close {
  width: 34px; height: 34px; border-radius: 10px;
  border: 1px solid rgba(255, 255, 255, 0.1);
  background: rgba(255, 255, 255, 0.04); color: var(--text-2);
  display: flex; align-items: center; justify-content: center; cursor: pointer;
}
.menu-close-icon { width: 17px; height: 17px; }
.menu-item {
  width: 100%; display: flex; align-items: center; gap: 13px;
  text-align: left; padding: 13px 12px; margin-top: 8px;
  border-radius: 15px; cursor: pointer;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.07);
  color: var(--text-1);
  -webkit-tap-highlight-color: transparent;
}
.menu-item.active {
  border-color: rgba(16, 185, 129, 0.55);
  background: rgba(16, 185, 129, 0.1);
}
.menu-icon-wrap {
  width: 42px; height: 42px; flex: none; border-radius: 13px;
  display: flex; align-items: center; justify-content: center;
  color: #6ee7b7;
  background: linear-gradient(145deg, rgba(124, 58, 237, 0.32), rgba(16, 185, 129, 0.22));
  border: 1px solid rgba(167, 139, 250, 0.28);
}
.menu-icon { width: 21px; height: 21px; }
.menu-text { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.menu-label { font-size: 15px; font-weight: 750; }
.menu-desc {
  font-size: 12px; color: var(--text-3);
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.menu-count {
  min-width: 22px; height: 22px; padding: 0 6px; border-radius: 99px;
  display: flex; align-items: center; justify-content: center;
  background: var(--warn); color: #1a1205;
  font-size: 12px; font-weight: 800;
}
.menu-chevron { width: 16px; height: 16px; color: var(--text-4); flex: none; }
.menu-fade-enter-active, .menu-fade-leave-active { transition: opacity 0.18s ease; }
.menu-fade-enter-from, .menu-fade-leave-to { opacity: 0; }
.menu-slide-enter-active { transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1); }
.menu-slide-leave-active { transition: transform 0.18s ease; }
.menu-slide-enter-from, .menu-slide-leave-to { transform: translateX(-100%); }
@media (prefers-reduced-motion: reduce) {
  .menu-slide-enter-from, .menu-slide-leave-to { transform: none; }
}

/* Visibility helpers */
.desktop-only {
  display: flex;
}

.mobile-only {
  display: none;
}

@media (max-width: 767px) {
  .desktop-only {
    display: none !important;
  }
  .mobile-only {
    display: inline !important;
  }
}

.app-header{height:auto;background:transparent;border:none;backdrop-filter:none;padding:18px 18px 0;position:relative;z-index:2}
@media(max-width:767px){.app-header{height:auto;background:transparent;padding:18px 18px 0}}
.logo{width:40px;height:40px;border-radius:50%;background:conic-gradient(#8b5cf6,#06b6d4,#db2777,#8b5cf6);display:grid;place-items:center;font-weight:900;color:#fff;font-size:13px;flex:none}
.app-title{font-size:19px;color:#eef0ff}
.app-subtitle{font-size:11px;color:#c4b5fd}
.status-pill{margin-left:auto;background:rgba(52,211,153,.15);color:#34d399;padding:6px 12px;border-radius:99px;font-size:11px;font-weight:800;border:none}
.status-label{color:#34d399;font-size:11px}
.pulse-dot{display:none}
.clock-badge,.admin-badge,.sidebar-toggle-btn{display:none!important}
.action-icon-btn{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.14);color:#dbe2ff;border-radius:99px}
</style>
