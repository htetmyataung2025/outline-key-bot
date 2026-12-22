<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { triggerHaptic } from '@/api'
const props = defineProps<{ pendingSlipsCount?: number; collapsed?: boolean }>()
const emit = defineEmits(['toggle'])
const route = useRoute(); const router = useRouter()
const items = [
  { path:'/overview', ic:'◉', label:'Overview', desc:'Dashboard & KPIs' },
  { path:'/insights', ic:'▦', label:'Insights', desc:'Sales, stock & tools' },
  { path:'/slips', ic:'▤', label:'Slips Queue', desc:'Verify payment receipts', badge:true },
  { path:'/purchases', ic:'🛒', label:'Purchases', desc:'Live sales history' },
  { path:'/keys', ic:'🔑', label:'Access Keys', desc:'Manage & extend Outline keys' },
  { path:'/redeems', ic:'🎁', label:'Redeem Codes', desc:'Generate voucher codes' },
  { path:'/customers', ic:'👥', label:'Customers', desc:'Wallets & balances' },
  { path:'/settings', ic:'⚙️', label:'Settings', desc:'Servers, Plans & Rules' },
]
function go(p:string){ triggerHaptic('light'); if(route.path!==p) router.push(p) }
</script>
<template>
  <aside class="side">
    <div class="label">MANAGEMENT</div>
    <a v-for="i in items" :key="i.path" href="#" class="nav-item" :class="{act:route.path.startsWith(i.path)}" @click.prevent="go(i.path)">
      <span class="ic">{{ i.ic }}</span>
      <span class="txt"><b>{{ i.label }}<span v-if="i.badge && props.pendingSlipsCount" class="badge">{{ props.pendingSlipsCount }}</span></b><small>{{ i.desc }}</small></span>
    </a>
    <div class="sync"><b>☁ Sync Online</b><small>All nodes synced</small></div>
    <button class="collapse" @click="emit('toggle')">‹ Collapse Menu</button>
  </aside>
</template>
<style scoped>
.side{padding:18px 14px;border-right:1px solid rgba(255,255,255,.09);background:rgba(255,255,255,.03);backdrop-filter:blur(14px);display:flex;flex-direction:column;gap:6px;min-width:0}
.label{font-size:10px;letter-spacing:.18em;color:#8b93b8;font-weight:800;margin:2px 8px 8px}
.nav-item{display:flex;gap:11px;align-items:center;padding:11px 12px;border-radius:14px;color:#c9d1f2;text-decoration:none;border:1px solid transparent;transition:transform .18s cubic-bezier(.34,1.6,.64,1);cursor:pointer}
.nav-item:active{transform:scale(.97)}
.ic{font-size:17px;width:22px;text-align:center;flex:none}
.nav-item b{display:block;font-size:13.5px;color:#eef0ff}
.nav-item small{font-size:11px;color:#8b93b8}
.nav-item.act{background:linear-gradient(135deg,rgba(139,92,246,.32),rgba(6,182,212,.28));border-color:rgba(139,92,246,.55)}
.nav-item.act small{color:#34d399}
.badge{margin-left:7px;background:#fbbf24;color:#1a1205;border-radius:99px;padding:0 6px;font-size:11px;font-weight:800}
.sync{margin-top:auto;background:linear-gradient(135deg,rgba(52,211,153,.16),rgba(6,182,212,.12));border:1px solid rgba(52,211,153,.4);border-radius:16px;padding:13px}
.sync b{color:#34d399;font-size:13px}.sync small{display:block;color:#a7b4d8;font-size:11px;margin-top:2px}
.collapse{margin-top:10px;width:100%;padding:10px;border-radius:12px;cursor:pointer;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:#c9d1f2;font-weight:700}
@media(max-width:760px){
  .side{flex-direction:row;overflow-x:auto;border-right:none;border-bottom:1px solid rgba(255,255,255,.09);padding:10px;scrollbar-width:none}
  .side::-webkit-scrollbar{display:none}
  .label,.sync,.collapse{display:none}
  .nav-item{white-space:nowrap;padding:9px 13px;border:1px solid rgba(255,255,255,.13);border-radius:99px}
  .nav-item small{display:none}.nav-item b{font-size:13px}
  .ic{width:auto;font-size:14px}
}
</style>
