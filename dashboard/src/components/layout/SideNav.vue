<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { triggerHaptic } from '@/api'

// Owner design overview-mobile-menu.html: sidebar on desktop,
// slide-in drawer (264px) on mobile <=760px. Real routes + real
// pending-slips badge; sync card reflects the real live-sync mode.
const props = defineProps<{
  pendingSlipsCount?: number
  liveMode?: 'stream' | 'poll' | 'off'
  open?: boolean
  collapsed?: boolean
}>()
const emit = defineEmits(['toggle', 'navigate', 'refresh', 'logout'])
const route = useRoute()
const router = useRouter()
const items = [
  { path: '/overview', ic: '◉', label: 'Overview', desc: 'Dashboard & KPIs' },
  { path: '/insights', ic: '▦', label: 'Insights', desc: 'Sales, stock & tools' },
  { path: '/slips', ic: '▤', label: 'Slips Queue', desc: 'Verify payment receipts', badge: true },
  { path: '/purchases', ic: '🛒', label: 'Purchases', desc: 'Live sales history' },
  { path: '/keys', ic: '🔑', label: 'Access Keys', desc: 'Manage & extend Outline keys' },
  { path: '/redeems', ic: '🎁', label: 'Redeem Codes', desc: 'Generate voucher codes' },
  { path: '/customers', ic: '👥', label: 'Customers', desc: 'Wallets & balances' },
  { path: '/settings', ic: '⚙️', label: 'Settings', desc: 'Servers, Plans & Rules' },
]
function go(p: string) {
  triggerHaptic('light')
  emit('navigate')
  if (route.path !== p) router.push(p)
}
</script>

<template>
  <aside class="side" :class="{ open: props.open, collapsed: props.collapsed }">
    <div class="label">MANAGEMENT</div>
    <a
      v-for="i in items"
      :key="i.path"
      href="#"
      class="nav-item"
      :class="{ act: route.path.startsWith(i.path) }"
      @click.prevent="go(i.path)"
    >
      <span class="ic">{{ i.ic }}</span>
      <span class="txt">
        <b>{{ i.label }}<span v-if="i.badge && props.pendingSlipsCount" class="badge">{{ props.pendingSlipsCount }}</span></b>
        <small>{{ i.desc }}</small>
      </span>
    </a>
    <div class="sync" :class="{ off: props.liveMode === 'off' }">
      <b>{{ props.liveMode === 'off' ? '☁ Sync Offline' : '☁ Sync Online' }}</b>
      <small>{{ props.liveMode === 'stream' ? 'All nodes synced' : props.liveMode === 'poll' ? 'Checking every 30s' : 'Live sync offline' }}</small>
    </div>
    <button class="collapse" @click="emit('toggle')">‹ Collapse Menu</button>
    <div class="drawer-actions">
      <button @click="emit('refresh')">↻ Refresh</button>
      <button @click="emit('logout')">⎋ Logout</button>
    </div>
  </aside>
</template>

<style scoped>
.side{padding:18px 14px;border-right:1px solid rgba(255,255,255,.09);background:rgba(255,255,255,.03);backdrop-filter:blur(14px);display:flex;flex-direction:column;gap:6px;min-width:0;position:relative;z-index:1}
.label{font-size:10px;letter-spacing:.18em;color:#8b93b8;font-weight:800;margin:2px 8px 8px}
.nav-item{display:flex;gap:11px;align-items:center;padding:11px 12px;border-radius:14px;color:#c9d1f2;text-decoration:none;border:1px solid transparent;transition:transform .18s cubic-bezier(.34,1.6,.64,1);cursor:pointer;-webkit-tap-highlight-color:transparent}
.nav-item:active{transform:scale(.97)}
.ic{font-size:17px;width:22px;text-align:center;flex:none}
.nav-item b{display:block;font-size:13.5px;color:#eef0ff}
.nav-item small{font-size:11px;color:#8b93b8}
.nav-item.act{background:linear-gradient(135deg,rgba(139,92,246,.32),rgba(6,182,212,.28));border-color:rgba(139,92,246,.55)}
.nav-item.act small{color:#34d399}
.badge{margin-left:7px;background:#fbbf24;color:#1a1205;border-radius:99px;padding:0 6px;font-size:11px;font-weight:800}
.sync{margin-top:auto;background:linear-gradient(135deg,rgba(52,211,153,.16),rgba(6,182,212,.12));border:1px solid rgba(52,211,153,.4);border-radius:16px;padding:13px}
.sync b{color:#34d399;font-size:13px}
.sync small{display:block;color:#a7b4d8;font-size:11px;margin-top:2px}
.sync.off{background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.14)}
.sync.off b{color:#aab3d6}
.drawer-actions{display:none;gap:8px;margin-top:10px}
.drawer-actions button{flex:1;padding:10px;border-radius:12px;cursor:pointer;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:#c9d1f2;font-weight:700}
.collapse{margin-top:10px;width:100%;padding:10px;border-radius:12px;cursor:pointer;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:#c9d1f2;font-weight:700}
/* Collapsed desktop sidebar (76px): icons only */
.side.collapsed .nav-item b,
.side.collapsed .nav-item small,
.side.collapsed .label,
.side.collapsed .sync,
.side.collapsed .collapse{display:none}
@media (max-width:760px){
  .side{position:fixed;top:0;left:0;bottom:0;width:264px;padding:calc(18px + env(safe-area-inset-top,0px)) 14px calc(18px + env(safe-area-inset-bottom,0px)) calc(14px + env(safe-area-inset-left,0px));z-index:60;transform:translateX(-105%);transition:transform .32s cubic-bezier(.22,1,.36,1);background:rgba(10,10,28,.92);backdrop-filter:blur(18px);box-shadow:24px 0 60px rgba(0,0,0,.55);overflow-y:auto}
  .side.open{transform:none}
  /* Drawer always shows labels, even if desktop was collapsed */
  .side.collapsed .nav-item b,
  .side.collapsed .nav-item small,
  .side.collapsed .label,
  .side.collapsed .sync{display:block}
  .side.collapsed .collapse{display:none}
  .drawer-actions{display:flex}
}
@media (prefers-reduced-motion:reduce){
  .side{transition:none}
}
</style>
