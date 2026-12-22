<script setup lang="ts">
import { useRoute, useRouter } from 'vue-router'
import { triggerHaptic } from '@/api'
const props = defineProps<{ pendingSlipsCount?: number }>()
const route = useRoute(); const router = useRouter()
const items = [
  { path:'/overview', label:'Overview' },
  { path:'/insights', label:'Insights' },
  { path:'/slips', label:'Slips Queue', badge:true },
  { path:'/purchases', label:'Purchases' },
  { path:'/keys', label:'Access Keys' },
  { path:'/redeems', label:'Redeem Codes' },
  { path:'/customers', label:'Customers' },
  { path:'/settings', label:'Settings' },
]
function go(p:string){ triggerHaptic('light'); if(route.path!==p) router.push(p) }
</script>
<template>
  <nav class="nav" aria-label="Main">
    <button v-for="i in items" :key="i.path" :class="{act:route.path.startsWith(i.path)}" @click="go(i.path)">
      {{ i.label }}<span v-if="i.badge && props.pendingSlipsCount" class="badge">{{ props.pendingSlipsCount }}</span>
    </button>
  </nav>
</template>
<style scoped>
.nav{display:flex;gap:7px;overflow:auto;margin:10px 14px 12px;padding-bottom:4px;position:relative;z-index:1;scrollbar-width:none}
.nav::-webkit-scrollbar{display:none}
.nav button{white-space:nowrap;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.06);color:#dbe2ff;border-radius:99px;padding:9px 14px;font-weight:700;cursor:pointer;transition:transform .18s cubic-bezier(.34,1.6,.64,1);font-family:system-ui,sans-serif}
.nav button:active{transform:scale(.92)}
.nav button.act{background:linear-gradient(135deg,#8b5cf6,#06b6d4);color:#fff;border:none}
.badge{margin-left:6px;background:#fbbf24;color:#1a1205;border-radius:99px;padding:0 6px;font-size:11px;font-weight:800}
</style>
