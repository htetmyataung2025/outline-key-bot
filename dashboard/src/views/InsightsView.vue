<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { fetchOverview, triggerHaptic, sendBroadcast, fetchBroadcastStatus, continueBroadcast, cancelBroadcast, fetchCustomers, fetchKeys, fetchProfit, checkServerAlert, downloadBackup, fetchSettings, updateSettings } from '@/api'
import { NSpin, useMessage } from 'naive-ui'
import {
  ServerOutline,
  PeopleOutline,
  PulseOutline,
  RefreshOutline,
  ChatbubbleEllipsesOutline,
  TimeOutline,
  PhonePortraitOutline,
  TrophyOutline,
  BarChartOutline,
  WarningOutline,
} from '@vicons/ionicons5'

const message = useMessage()

const loading = ref(true)
const overviewData = ref<any>(null)
const lastRefreshedAt = ref('')

const bcText = ref(''); const bcBusy = ref(false); const toolMsg = ref('')
const profit = ref<any>(null); const maint = ref(false); const qrPreview = ref('')
async function loadTools(){ try{ profit.value = await fetchProfit(); const s = await fetchSettings(); maint.value = !!s.maintenance_mode; qrPreview.value = s.payment_qr || '' }catch(e){} }
const bcMode=ref<'all'|'single'>('all'); const bcUsers=ref<any[]>([]); const bcSearch=ref(''); const bcUser=ref<any>(null)
async function loadBcUsers(){ if(bcUsers.value.length) return; try{ const r=await fetchCustomers(); bcUsers.value=r.customers||[] }catch(e){} }
const bcFiltered=computed(()=>{ const q=bcSearch.value.trim().toLowerCase(); const list=q?bcUsers.value.filter((u:any)=>String(u.full_name||'').toLowerCase().includes(q)||String(u.username||'').toLowerCase().includes(q)||String(u.chat_id).includes(q)):bcUsers.value; return list.slice(0,30) })
const bcPhoto=ref(''); const bcPhotoName=ref('')
function onBcPhoto(e:any){ const f=e.target.files?.[0]; e.target.value=''; if(!f) return; const img=new Image(); const url=URL.createObjectURL(f); img.onload=()=>{ const max=1280; const scale=Math.min(1,max/Math.max(img.width,img.height)); const c=document.createElement('canvas'); c.width=Math.round(img.width*scale); c.height=Math.round(img.height*scale); c.getContext('2d')?.drawImage(img,0,0,c.width,c.height); bcPhoto.value=c.toDataURL('image/jpeg',0.85); bcPhotoName.value=f.name; URL.revokeObjectURL(url) }; img.onerror=()=>{ toolMsg.value='ပုံ ဖတ်မရပါ'; URL.revokeObjectURL(url) }; img.src=url }
function bcError(e:any):string{ const d=e?.response?.data; if(d?.error) return '❌ '+d.error; if(e?.code==='ECONNABORTED'||/timeout/i.test(e?.message||'')) return '❌ အချိန်ကြာလွန်းလို့ timeout ဖြစ်သွားပါတယ် — Broadcast က နောက်ကွယ်မှာ ဆက်ပို့နေနိုင်ပါတယ်၊ ထပ်မပို့ခင် ခဏစောင့်ပါ'; if(e?.response?.status) return `❌ Server error ${e.response.status}${e.message?': '+e.message:''}`; return '❌ '+(e?.message||'Failed') }
const bcStatus=ref<any>(null); const bcDriving=ref(false); let bcPoll:any=null
const bcPct=computed(()=>Math.min(100,Math.max(0,Number(bcStatus.value?.percent)||0)))
function fmtDur(sec:any){ if(sec==null||isNaN(sec)) return '—'; sec=Math.max(0,Math.round(sec)); const m=Math.floor(sec/60),x=sec%60; return m?`${m} မိနစ် ${x} စက္ကန့်`:`${x} စက္ကန့်` }
function bcSummary(r:any){ return r.status==='cancelled'?`🛑 Broadcast ရပ်လိုက်ပြီ — ပို့ပြီး ${r.cursor}/${r.recipients} (Telegram ရောက် ${r.sent} · App ${r.app_sent})`:`✅ Broadcast ပြီးပြီ — Telegram ရောက် ${r.sent}/${r.recipients} · App ${r.app_sent} · ပိတ်ထား ${r.blocked} · မအောင်မြင် ${r.failed}` }
async function pollBcStatus(){ try{ const r=await fetchBroadcastStatus(); if(r.status!=='idle') bcStatus.value=r; return r }catch(e){ return null } }
function startBcPoll(){ stopBcPoll(); bcPoll=setInterval(pollBcStatus,2000) }
function stopBcPoll(){ if(bcPoll){ clearInterval(bcPoll); bcPoll=null } }
async function driveBroadcast(first?:any){ if(bcDriving.value) return; bcDriving.value=true; bcBusy.value=true; startBcPoll(); try{ let r=first||await pollBcStatus(); if(r) bcStatus.value=r; while(r?.status==='running'){ r=await continueBroadcast(); bcStatus.value=r } if(r&&(r.status==='done'||r.status==='cancelled')) toolMsg.value=bcSummary(r) }catch(e:any){ toolMsg.value=bcError(e); await pollBcStatus() } stopBcPoll(); bcDriving.value=false; bcBusy.value=false }
async function resumeBroadcast(){ const r=await pollBcStatus(); if(r?.status==='running') driveBroadcast(r); else if(r&&(r.status==='done'||r.status==='cancelled')&&r.finished_at&&(Date.now()/1000-r.finished_at)<600) toolMsg.value=bcSummary(r) }
async function doCancelBroadcast(){ if(!confirm('Broadcast ကို ရပ်လိုက်မှာ သေချာလား? ပို့ပြီးသားသူတွေကတော့ ရပြီးသားပါ။')) return; try{ bcStatus.value=await cancelBroadcast(); toolMsg.value=bcSummary(bcStatus.value) }catch(e:any){ toolMsg.value=bcError(e) } }
async function doBroadcast(){ if(!bcText.value.trim()&&!bcPhoto.value){ toolMsg.value='စာ သို့မဟုတ် ပုံ တစ်ခုခု ထည့်ပါ'; return } const single=bcMode.value==='single'; if(single&&!bcUser.value){ toolMsg.value='User အရင်ရွေးပါ'; return } const who=single?(bcUser.value.full_name||bcUser.value.username||bcUser.value.chat_id):'Customer အားလုံး'; if(!confirm(who+' ကို '+(bcPhoto.value?'ပုံနှင့်အတူ ':'')+'ပို့မှာ သေချာလား?')) return; bcBusy.value=true; try{ if(single){ const r=await sendBroadcast({text:bcText.value,chat_id:String(bcUser.value.chat_id),...(bcPhoto.value?{image_base64:bcPhoto.value}:{})}); if(!r.success) throw new Error(r.error||'Telegram ပို့မရပါ'); toolMsg.value='✅ ပို့ပြီးပြီ — '+who; bcBusy.value=false } else { startBcPoll(); const r=await sendBroadcast({text:bcText.value,...(bcPhoto.value?{image_base64:bcPhoto.value}:{})}); bcStatus.value=r; bcBusy.value=false; await driveBroadcast(r) } bcText.value=''; bcPhoto.value=''; bcPhotoName.value='' }catch(e:any){ stopBcPoll(); bcBusy.value=false; toolMsg.value=bcError(e); if(e?.response?.status===409){ bcStatus.value=e.response.data; driveBroadcast(e.response.data) } } }
async function toggleMaint(){ const next=!maint.value; try{ const r=await updateSettings({maintenance_mode: next}); const saved=!!r?.settings?.maintenance_mode; if(saved!==next) throw new Error('setting မသိမ်းရပါ'); maint.value=saved; toolMsg.value=saved?'🔧 Maintenance ON — Customer ဝယ်လို့မရတော့ဘူး (Admin ရတယ်)':'Maintenance OFF — ပြန်ဝယ်လို့ရပြီ' }catch(e:any){ toolMsg.value='❌ Maintenance ပြောင်းမရပါ: '+(e?.response?.data?.error||e?.message||'Failed') } }
async function doAlertCheck(){ const r=await checkServerAlert(); toolMsg.value=r.down?.length?('Down: '+r.down.join(', ')):'Server အားလုံး OK' }
async function onQr(e:any){ const f=e.target.files?.[0]; if(!f) return; const r=new FileReader(); r.onload=async()=>{ qrPreview.value=String(r.result); await updateSettings({payment_qr: qrPreview.value}); toolMsg.value='QR ပြောင်းပြီးပြီ' }; r.readAsDataURL(f) }
const costName=ref(''); const costAmt=ref('')
async function addCost(){ const s=await fetchSettings(); const costs=[...(s.vps_costs||[]),{name:costName.value,amount_ks:Number(costAmt.value)||0}]; await updateSettings({vps_costs:costs}); costName.value='';costAmt.value=''; loadTools() }

// ---- Insights helpers (presentation only; data from overviewData.insights) ----
function isExpiringToday(v:any):boolean{ if(!v) return false; const s=String(v).trim(); const iso=s.match(/(\d{4})[./-](\d{1,2})[./-](\d{1,2})/); const m=iso?null:s.match(/(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})/); let dt:Date|null=null; if(iso) dt=new Date(+iso[1],+iso[2]-1,+iso[3]); else if(m){let y=+m[3]; if(y<100)y+=2000; dt=new Date(y,+m[2]-1,+m[1])} if(!dt) return false; const t=new Date(); t.setHours(0,0,0,0); return dt.getTime()===t.getTime() }
const insights = computed<any>(() => overviewData.value?.insights || {})

const dailyRevenue = computed<any[]>(() => insights.value.daily_revenue || [])
const maxDailyKs = computed(() =>
  Math.max(1, ...dailyRevenue.value.map((d: any) => Number(d.ks) || 0)),
)
const totalDailyKs = computed(() =>
  dailyRevenue.value.reduce((acc: number, d: any) => acc + (Number(d.ks) || 0), 0),
)
const peakDaily = computed<any>(() =>
  dailyRevenue.value.reduce(
    (best: any, d: any) => ((Number(d.ks) || 0) > (Number(best?.ks) || 0) ? d : best),
    null,
  ),
)

const appVersionRows = computed(() => {
  const counts = insights.value.app_versions?.counts || {}
  const rows = Object.entries(counts).map(([version, count]) => ({
    version,
    count: Number(count) || 0,
  }))
  const total = rows.reduce((acc, r) => acc + r.count, 0)
  return rows
    .sort((a, b) => b.count - a.count)
    .map((r) => ({ ...r, pct: total ? Math.round((r.count / total) * 100) : 0 }))
})
const totalAppUsers = computed(() =>
  appVersionRows.value.reduce((acc, r) => acc + r.count, 0),
)
const maxAppCount = computed(() =>
  Math.max(1, ...appVersionRows.value.map((r) => r.count)),
)

const maxTopKs = computed(() =>
  Math.max(1, ...(insights.value.top_customers || []).map((c: any) => Number(c.total_ks) || 0)),
)

function stockRemainingPct(s: any): number {
  const cap = Number(s?.cap_gb) || 0
  if (!cap) return 0
  return Math.max(0, Math.min(100, Math.round(((Number(s.remaining_gb) || 0) / cap) * 100)))
}

function barHeightPct(ks: any): number {
  const v = Number(ks) || 0
  if (!v) return 3
  return Math.max(6, Math.round((v / maxDailyKs.value) * 100))
}

function shortDay(date: string): string {
  return String(date || '').slice(8, 10).replace(/^0/, '')
}

const topDataKeys=ref<any[]>([])
async function loadTopData(){try{const r=await fetchKeys({page_size:1000});topDataKeys.value=(r.items||[]).filter((k:any)=>k.bytes_used!=null).sort((a:any,b:any)=>Number(b.bytes_used)-Number(a.bytes_used)).slice(0,5)}catch{topDataKeys.value=[]}}
function fmtBytes(b:any){const gb=(Number(b)||0)/1000**3;return gb>=1000?`${(gb/1000).toFixed(2)} TB`:`${gb.toFixed(1)} GB`}
function fmtDataGb(gb:any){const v=Number(gb)||0;return v>=1000?`${(v/1000).toFixed(2)} TB`:`${v.toLocaleString()} GB`}
const maxTopBytes=computed(()=>Math.max(1,...topDataKeys.value.map((k:any)=>Number(k.bytes_used)||0)))
function fmtKs(v: any): string {
  return (Number(v) || 0).toLocaleString()
}

async function loadData(opts?: { force?: boolean; isRetry?: boolean; silent?: boolean }) {
  const force = opts?.force ?? false
  const isRetry = opts?.isRetry ?? false
  const silent = opts?.silent ?? false
  // Silent mode = background refresh on a pushed change: never wipe the
  // page into a spinner, just swap the data in when it arrives.
  if (!silent) loading.value = true
  try {
    overviewData.value = await fetchOverview(force)
    const now = new Date()
    lastRefreshedAt.value = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  } catch (err: any) {
    // A cold cache triggers a live server probe that can occasionally be slow.
    // Retry once quietly, and never wipe already-loaded data on a failed refresh.
    if (!isRetry && !overviewData.value) {
      loading.value = false
      await new Promise((resolve) => setTimeout(resolve, 1200))
      return loadData({ isRetry: true, silent })
    }
    message.error(err?.response?.data?.error || 'Failed to load insights data')
  } finally {
    if (!silent) loading.value = false
  }
}

function handleManualRefresh() {
  if (loading.value) return
  triggerHaptic('light')
  loadTools()
  loadData({ force: true })
}

onMounted(() => {
  loadTools()
  loadTopData()
  loadData()
  resumeBroadcast()
})
onUnmounted(stopBcPoll)

defineExpose({
  loadData,
})
</script>

<template>
  <div class="insights-container">
    <!-- Gradient hero -->
    <div class="hero">
      <div class="hero-text">
        <div class="hero-eyebrow">
          <BarChartOutline class="hero-eyebrow-icon" />
          <span>INSIGHTS</span>
          <span class="hero-live"><span class="ins-live-dot"></span>LIVE</span>
        </div>
        <h1 class="hero-title">Insights <span class="hero-amp">&amp;</span> Tools</h1>
        <p class="hero-sub">Sales · Stock · App usage — plus broadcast, maintenance &amp; profit tools</p>
      </div>
      <div class="hero-actions">
        <span v-if="lastRefreshedAt" class="hero-updated font-mono">Updated { lastRefreshedAt }</span>
        <button class="hero-refresh" :disabled="loading" @click="handleManualRefresh">
          <RefreshOutline class="hero-refresh-icon" :class="{ spinning: loading }" />
          <span>Refresh</span>
        </button>
      </div>
    </div>

    <NSpin :show="loading">
      <div class="insights-grid">
      <div class="panel-card insights-card" v-if="overviewData?.insights">
        <!-- Insights header -->
        <div class="ins-head">
          <div class="ins-head-left">
            <span class="ins-head-icon"><PulseOutline /></span>
            <div>
              <h3 class="ins-title">Insights</h3>
              <span class="ins-subtitle">Sales · Stock · App usage</span>
            </div>
          </div>
          <span class="ins-live"><span class="ins-live-dot"></span>LIVE</span>
        </div>

        <!-- Stat cards -->
        <div class="ins-stat-grid">
          <div class="ins-stat">
            <div class="ins-stat-top">
              <span class="ins-stat-label">Today New / Renew</span>
              <span class="ins-stat-icon emerald"><PeopleOutline /></span>
            </div>
            <div class="ins-stat-value font-mono">
              {{ insights.today_new || 0 }}<span class="ins-stat-sep">/</span><span class="ins-stat-dim">{{ insights.today_renew || 0 }}</span>
            </div>
            <span class="ins-stat-sub">new keys · renewals</span>
          </div>

          <div class="ins-stat" :class="{ 'ins-stat-alert': (insights.support_waiting || 0) > 0 }">
            <div class="ins-stat-top">
              <span class="ins-stat-label">Support Waiting</span>
              <span class="ins-stat-icon" :class="(insights.support_waiting || 0) > 0 ? 'amber' : 'muted'"><ChatbubbleEllipsesOutline /></span>
            </div>
            <div class="ins-stat-value font-mono" :class="{ 'text-amber': (insights.support_waiting || 0) > 0 }" v-countup="insights.support_waiting || 0"></div>
            <span class="ins-stat-sub">{{ (insights.support_waiting || 0) > 0 ? 'needs a reply' : 'all caught up' }}</span>
          </div>

          <div class="ins-stat" :class="{ 'ins-stat-alert': (insights.expiring_7d || []).length > 0 }">
            <div class="ins-stat-top">
              <span class="ins-stat-label">Expiring · 7 days</span>
              <span class="ins-stat-icon amber"><TimeOutline /></span>
            </div>
            <div class="ins-stat-value font-mono text-amber" v-countup="(insights.expiring_7d || []).length"></div>
            <span class="ins-stat-sub">keys ending soon</span>
          </div>

          <div class="ins-stat">
            <div class="ins-stat-top">
              <span class="ins-stat-label">App Users</span>
              <span class="ins-stat-icon blue"><PhonePortraitOutline /></span>
            </div>
            <div class="ins-stat-value font-mono" v-countup="totalAppUsers"></div>
            <span class="ins-stat-sub">{{ appVersionRows.length }} versions active</span>
          </div>
        </div>

        <!-- Stock remaining -->
        <div v-if="(insights.stock || []).length" class="ins-section">
          <div class="ins-section-head">
            <ServerOutline class="ins-section-icon" />
            <span>Stock Left · This Month</span>
          </div>
          <div v-for="s in insights.stock" :key="s.id" class="ins-stock">
            <div class="ins-stock-row">
              <span class="ins-stock-name">{{ s.name }}</span>
              <span class="ins-stock-val font-mono" :class="{ 'text-amber': stockRemainingPct(s) < 40, 'ins-red': stockRemainingPct(s) < 20 }">
                {{ fmtKs(s.remaining_gb) }}<span class="ins-unit"> GB left</span>
              </span>
            </div>
            <div class="ins-bar-track">
              <div
                class="ins-bar-fill"
                :class="{ amber: stockRemainingPct(s) < 40, red: stockRemainingPct(s) < 20 }"
                :style="{ width: stockRemainingPct(s) + '%' }"
              ></div>
            </div>
            <div class="ins-stock-meta font-mono">
              <span>{{ fmtKs(s.used_gb) }} GB sold</span>
              <span>{{ stockRemainingPct(s) }}% of {{ fmtKs(s.cap_gb) }} GB</span>
            </div>
          </div>
        </div>

        <!-- Bandwidth warnings -->
        <div v-if="(insights.bandwidth_warnings || []).length" class="ins-warnings">
          <div v-for="w in insights.bandwidth_warnings" :key="'bw' + w.id" class="ins-warning">
            <WarningOutline class="ins-warning-icon" />
            <span class="ins-warning-name">{{ w.name }} bandwidth</span>
            <span class="ins-warning-val font-mono">{{ fmtDataGb(w.total_transferred_gb) }}</span>
          </div>
        </div>

        <div v-if="topDataKeys.length" class="ins-section">
          <div class="ins-section-head"><BarChartOutline class="ins-section-icon" /><span>Top Data Keys</span></div>
          <div v-for="(k,i) in topDataKeys" :key="k.server+'_'+k.key_id" class="compare-row">
            <span class="compare-name">{{ i+1 }}. {{ k.label || k.name }}</span>
            <div class="compare-track"><div class="compare-fill" :style="{width:Math.max(3,Number(k.bytes_used)/maxTopBytes*100)+'%'}"></div></div>
            <span class="compare-val font-mono">{{ fmtBytes(k.bytes_used) }}</span>
          </div>
        </div>
        <!-- Daily revenue chart -->
        <div v-if="dailyRevenue.length" class="ins-section">
          <div class="ins-section-head ins-section-head-split">
            <span class="ins-section-title">
              <BarChartOutline class="ins-section-icon" />
              <span>Daily Revenue · 14d</span>
            </span>
            <span class="ins-section-total font-mono text-emerald">{{ fmtKs(totalDailyKs) }} Ks</span>
          </div>
          <div class="ins-chart">
            <div
              v-for="(d, i) in dailyRevenue"
              :key="d.date"
              class="ins-chart-col"
              :title="d.date + ' — ' + fmtKs(d.ks) + ' Ks'"
            >
              <span v-if="peakDaily && d.date === peakDaily.date && Number(d.ks) > 0" class="ins-chart-peak font-mono">
                {{ Math.round(Number(d.ks) / 1000) }}k
              </span>
              <div
                class="ins-chart-bar"
                :class="{ today: i === dailyRevenue.length - 1, zero: !Number(d.ks) }"
                :style="{ height: barHeightPct(d.ks) + '%' }"
              ></div>
              <span class="ins-chart-day font-mono" :class="{ today: i === dailyRevenue.length - 1 }">{{ shortDay(d.date) }}</span>
            </div>
          </div>
          <div class="ins-chart-foot">
            <span>Peak {{ peakDaily ? fmtKs(peakDaily.ks) + ' Ks' : '—' }}</span>
            <span>Today {{ fmtKs(dailyRevenue[dailyRevenue.length - 1]?.ks) }} Ks</span>
          </div>
        </div>

        <!-- App versions -->
        <div v-if="appVersionRows.length" class="ins-section">
          <div class="ins-section-head">
            <PhonePortraitOutline class="ins-section-icon" />
            <span>App Versions</span>
          </div>
          <div v-for="r in appVersionRows" :key="r.version" class="ins-version">
            <span class="ins-version-chip font-mono">v{{ r.version }}</span>
            <div class="ins-bar-track ins-version-track">
              <div class="ins-bar-fill blue" :style="{ width: Math.max(4, Math.round((r.count / maxAppCount) * 100)) + '%' }"></div>
            </div>
            <span class="ins-version-count font-mono">{{ r.count }}</span>
            <span class="ins-version-pct font-mono">{{ r.pct }}%</span>
          </div>
        </div>

        <!-- Top customers -->
        <div v-if="(insights.top_customers || []).length" class="ins-section">
          <div class="ins-section-head">
            <TrophyOutline class="ins-section-icon amber" />
            <span>Top Customers</span>
          </div>
          <div v-for="(c, i) in insights.top_customers" :key="c.chat_id" class="ins-rank-row">
            <span class="ins-rank font-mono" :class="'rank-' + (Number(i) + 1)">{{ Number(i) + 1 }}</span>
            <div class="ins-rank-main">
              <span class="ins-rank-id font-mono">{{ c.chat_id }}</span>
              <div class="ins-bar-track ins-rank-track">
                <div class="ins-bar-fill" :style="{ width: Math.max(4, Math.round(((Number(c.total_ks) || 0) / maxTopKs) * 100)) + '%' }"></div>
              </div>
            </div>
            <span class="ins-rank-val font-mono">{{ fmtKs(c.total_ks) }}<span class="ins-unit"> Ks</span></span>
          </div>
        </div>

        <!-- Expiring soon -->
        <div v-if="(insights.expiring_7d || []).length" class="ins-section">
          <div class="ins-section-head">
            <TimeOutline class="ins-section-icon amber" />
            <span>Expiring Soon</span>
            <span class="ins-section-count">{{ insights.expiring_7d.length }}</span>
          </div>
          <div v-for="(e, i) in insights.expiring_7d.slice(0, 10)" :key="i" class="ins-exp-row" :class="{ 'ins-exp-today': isExpiringToday(e.expire_date) }">
            <span class="ins-exp-dot"></span>
            <span class="ins-exp-name">{{ e.name || e.chat_id }}</span>
            <span class="ins-exp-date font-mono">{{ isExpiringToday(e.expire_date) ? 'Today · ' + e.expire_date : e.expire_date }}</span>
          </div>
          <div v-if="insights.expiring_7d.length > 10" class="ins-more">
            +{{ insights.expiring_7d.length - 10 }} more this week
          </div>
        </div>
      </div>

      <div v-else-if="!loading" class="panel-card ins-empty">
        <BarChartOutline class="ins-empty-icon" />
        <p>No insights data yet — hit Refresh to try again.</p>
      </div>

      <div class="panel-card tools-panel">
        <h3 class="panel-heading">🛠 Tools</h3>
        <div v-if="profit" class="profit-grid">
          <div><span>Revenue {{ profit.month }}</span><b>{{ profit.revenue_ks.toLocaleString() }} Ks</b></div>
          <div><span>VPS Cost</span><b>{{ profit.total_cost_ks.toLocaleString() }} Ks</b></div>
          <div><span>Profit</span><b class="emerald">{{ profit.profit_ks.toLocaleString() }} Ks</b></div>
        </div>
        <div class="tool-row bc-mode">
          <button class="tool-btn" :class="{primary: bcMode==='all'}" @click="bcMode='all'">👥 အားလုံး</button>
          <button class="tool-btn" :class="{primary: bcMode==='single'}" @click="bcMode='single'; loadBcUsers()">👤 တစ်ယောက်တည်း</button>
        </div>
        <div v-if="bcMode==='single'" class="bc-picker">
          <input v-model="bcSearch" class="tool-input" placeholder="🔍 နာမည် ရှာပါ...">
          <div v-if="bcUser" class="bc-selected">✅ {{ bcUser.full_name || bcUser.username || bcUser.chat_id }} <span>{{ bcUser.chat_id }}</span><button @click="bcUser=null">✕</button></div>
          <div v-else class="bc-list">
            <button v-for="u in bcFiltered" :key="u.chat_id" class="bc-user" @click="bcUser=u">
              <span>{{ u.full_name || u.username || 'User' }}</span><small>{{ u.chat_id }} · {{ u.keys_count }} keys</small>
            </button>
            <p v-if="!bcFiltered.length" class="bc-empty">User မတွေ့ပါ</p>
          </div>
        </div>
        <textarea v-model="bcText" class="tool-input" rows="3" placeholder="📢 Broadcast message..."></textarea>
        <div class="tool-row">
          <label class="tool-btn file-btn">🖼 ပုံတွဲရန်<input type="file" accept="image/*" hidden @change="onBcPhoto"></label>
          <button v-if="bcPhoto" class="tool-btn" @click="bcPhoto='';bcPhotoName=''">✕ ပုံဖြုတ်</button>
        </div>
        <div v-if="bcPhoto" class="bc-photo-preview"><img :src="bcPhoto" alt=""><small>{{ bcPhotoName }}</small></div>
        <div class="tool-row">
          <button class="tool-btn primary" :disabled="bcBusy" @click="doBroadcast">📢 Broadcast</button>
          <button class="tool-btn" :class="{danger: maint}" @click="toggleMaint">{{ maint ? '🔧 Maintenance ON' : 'Maintenance' }}</button>
        </div>
        <div class="tool-row">
          <button class="tool-btn" @click="downloadBackup">⬇ Backup</button>
          <button class="tool-btn" @click="doAlertCheck">⚠️ Server Check</button>
          <label class="tool-btn file-btn">QR ပြောင်း<input type="file" accept="image/*" hidden @change="onQr"></label>
        </div>
        <img v-if="qrPreview" :src="qrPreview" class="qr-preview">
        <div class="tool-row">
          <input v-model="costName" class="tool-input small" placeholder="VPS name">
          <input v-model="costAmt" class="tool-input small" placeholder="Ks / month" inputmode="numeric">
          <button class="tool-btn" @click="addCost">+ Cost</button>
        </div>
        <div v-if="bcStatus && bcStatus.status!=='idle'" class="bc-progress">
          <div class="bc-progress-head"><b>{{ bcStatus.status==='running' ? '📢 ပို့နေဆဲ…' : bcStatus.status==='cancelled' ? '🛑 ရပ်ထားသည်' : '✅ ပြီးပြီ' }}</b><span>{{ bcPct }}%</span></div>
          <div class="bc-bar"><i :style="{width: bcPct+'%'}"></i></div>
          <div class="bc-progress-meta">
            <span>ပို့ပြီး {{ bcStatus.cursor }}/{{ bcStatus.recipients }}</span>
            <span>ကျန် {{ bcStatus.remaining }}</span>
            <span v-if="bcStatus.status==='running'">⏳ ကျန်ချိန် ≈ {{ fmtDur(bcStatus.eta_s) }}</span>
            <span>ကြာချိန် {{ fmtDur(bcStatus.elapsed_s) }}</span>
          </div>
          <div class="bc-progress-meta"><span>Telegram ရောက် {{ bcStatus.sent }}</span><span>App {{ bcStatus.app_sent }}</span><span>ပိတ်ထား {{ bcStatus.blocked }}</span><span>မအောင်မြင် {{ bcStatus.failed }}</span></div>
          <button v-if="bcStatus.status==='running'" class="tool-btn danger" @click="doCancelBroadcast">🛑 Broadcast ရပ်မယ်</button>
        </div>
        <p v-if="toolMsg" class="tool-msg">{{ toolMsg }}</p>
      </div>
      </div>
    </NSpin>
  </div>
</template>

<style scoped>
/* ---- Page layout ---- */
.insights-container {
  max-width: 1200px;
  margin: 0 auto;
  padding: 4px 0 20px;
}

@media (max-width: 767px) {
  .insights-container {
    padding: 2px 0 40px;
  }
}

@keyframes fade-slide-in {
  from { opacity: 0; transform: translateY(14px); }
  to { opacity: 1; transform: translateY(0); }
}

/* ---- Gradient hero ---- */
.hero {
  position: relative;
  overflow: hidden;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 22px 24px;
  margin-bottom: 16px;
  border-radius: 18px;
  border: 1px solid rgba(255, 255, 255, 0.14);
  background:
    radial-gradient(420px 220px at 12% -40%, rgba(167, 139, 250, 0.55), transparent 65%),
    radial-gradient(420px 240px at 95% 130%, rgba(16, 185, 129, 0.5), transparent 65%),
    linear-gradient(120deg, rgba(124, 58, 237, 0.42), rgba(14, 21, 38, 0.72) 55%, rgba(5, 150, 105, 0.42));
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  box-shadow: 0 18px 40px rgba(0, 0, 0, 0.35), inset 0 1px 0 rgba(255, 255, 255, 0.12);
  animation: fade-slide-in 0.45s ease both;
}

.hero::after {
  content: '';
  position: absolute;
  inset: 0;
  background: linear-gradient(115deg, transparent 30%, rgba(255, 255, 255, 0.07) 48%, transparent 62%);
  pointer-events: none;
}

.hero-text { position: relative; z-index: 1; min-width: 0; }

.hero-eyebrow {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 1.2px;
  color: rgba(255, 255, 255, 0.75);
  margin-bottom: 6px;
}

.hero-eyebrow-icon { width: 14px; height: 14px; }

.hero-live {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 10px;
  font-weight: 800;
  letter-spacing: 0.8px;
  color: #a7f3d0;
  background: rgba(16, 185, 129, 0.18);
  border: 1px solid rgba(52, 211, 153, 0.45);
  padding: 2px 8px;
  border-radius: 999px;
}

.hero-title {
  margin: 0;
  font-size: 26px;
  font-weight: 800;
  letter-spacing: -0.4px;
  line-height: 1.15;
  color: #fff;
}

.hero-amp {
  background: linear-gradient(90deg, #c4b5fd, #6ee7b7);
  -webkit-background-clip: text;
  background-clip: text;
  color: transparent;
}

.hero-sub {
  margin: 5px 0 0;
  font-size: 12.5px;
  color: rgba(255, 255, 255, 0.72);
}

.hero-actions {
  position: relative;
  z-index: 1;
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 8px;
  flex-shrink: 0;
}

.hero-updated { font-size: 11px; color: rgba(255, 255, 255, 0.6); }

.hero-refresh {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 16px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.28);
  background: rgba(255, 255, 255, 0.12);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
  color: #fff;
  font-size: 12.5px;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.15s ease;
}

.hero-refresh:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.2);
  transform: translateY(-1px);
}

.hero-refresh:disabled { opacity: 0.65; cursor: default; }

.hero-refresh-icon { width: 14px; height: 14px; }
.hero-refresh-icon.spinning { animation: hero-spin 0.7s linear infinite; }

@keyframes hero-spin {
  to { transform: rotate(360deg); }
}

@media (max-width: 767px) {
  .hero { padding: 18px; }
  .hero-title { font-size: 21px; }
  .hero-updated { display: none; }
}

/* ---- Panels grid ---- */
.insights-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.65fr) minmax(320px, 1fr);
  gap: 16px;
  align-items: start;
}

@media (max-width: 980px) {
  .insights-grid { grid-template-columns: 1fr; }
}

.panel-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px;
}

.panel-heading {
  margin: 0 0 10px 0;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-1);
}


/* Glass + gradient-border upgrade for both panels */
.panel-card {
  border: 1px solid transparent;
  border-radius: 16px;
  padding: 18px;
  background:
    linear-gradient(180deg, rgba(19, 28, 48, 0.82), rgba(14, 21, 38, 0.88)) padding-box,
    linear-gradient(140deg, rgba(167, 139, 250, 0.45), rgba(255, 255, 255, 0.08) 40%, rgba(16, 185, 129, 0.45)) border-box;
  backdrop-filter: blur(14px);
  -webkit-backdrop-filter: blur(14px);
  box-shadow: 0 14px 34px rgba(0, 0, 0, 0.3);
}

.insights-card { animation: fade-slide-in 0.45s ease 0.06s both; }
.tools-panel {
  animation: fade-slide-in 0.45s ease 0.14s both;
  position: sticky;
  top: 80px;
}

@media (max-width: 980px) {
  .tools-panel { position: static; }
}

.panel-heading {
  font-size: 14.5px;
  margin-bottom: 4px;
}

.ins-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 40px 18px;
  color: var(--text-4);
  font-size: 12.5px;
  text-align: center;
  animation: fade-slide-in 0.45s ease 0.06s both;
}

.ins-empty p { margin: 0; }
.ins-empty-icon { width: 30px; height: 30px; opacity: 0.6; }

/* ---- Insights panel ---- */
.insights-card {
  padding: 16px;
  background:
    linear-gradient(180deg, rgba(16, 185, 129, 0.05), rgba(16, 185, 129, 0) 140px),
    var(--surface);
}

.ins-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}

.ins-head-left {
  display: flex;
  align-items: center;
  gap: 10px;
}

.ins-head-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: var(--accent-soft);
  border: 1px solid var(--accent-soft-border);
  color: var(--accent);
}

.ins-head-icon svg {
  width: 18px;
  height: 18px;
}

.ins-title {
  margin: 0;
  font-size: 14.5px;
  font-weight: 700;
  color: var(--text-1);
  line-height: 1.2;
}

.ins-subtitle {
  font-size: 11px;
  color: var(--text-4);
}

.ins-live {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 10px;
  font-weight: 800;
  letter-spacing: 0.8px;
  color: var(--accent);
  background: var(--accent-soft);
  border: 1px solid var(--accent-soft-border);
  padding: 3px 8px;
  border-radius: 999px;
}

.ins-live-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--accent);
  box-shadow: 0 0 6px var(--accent);
}

/* Stat cards */
.ins-stat-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
}

.ins-stat {
  background: rgba(0, 0, 0, 0.22);
  border: 1px solid rgba(255, 255, 255, 0.05);
  border-radius: var(--radius);
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.ins-stat-alert {
  border-color: rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.04);
}

.ins-stat-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.ins-stat-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ins-stat-icon {
  display: flex;
  flex-shrink: 0;
  color: var(--text-4);
}

.ins-stat-icon svg {
  width: 15px;
  height: 15px;
}

.ins-stat-icon.emerald { color: var(--accent); }
.ins-stat-icon.amber { color: var(--warn); }
.ins-stat-icon.blue { color: var(--info); }
.ins-stat-icon.muted { color: var(--text-4); }

.ins-stat-value {
  font-size: 22px;
  font-weight: 700;
  color: var(--text-1);
  line-height: 1.15;
}

.ins-stat-sep {
  color: var(--text-4);
  font-size: 16px;
  margin: 0 3px;
}

.ins-stat-dim {
  color: var(--text-3);
}

.ins-stat-sub {
  font-size: 11px;
  color: var(--text-4);
}

/* Sections */
.ins-section {
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
}

.ins-section-head {
  display: flex;
  align-items: center;
  gap: 7px;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-1);
  margin-bottom: 11px;
}

.ins-section-head-split {
  justify-content: space-between;
}

.ins-section-title {
  display: flex;
  align-items: center;
  gap: 7px;
}

.ins-section-icon {
  width: 15px;
  height: 15px;
  color: var(--accent);
  flex-shrink: 0;
}

.ins-section-icon.amber { color: var(--warn); }

.ins-section-total {
  font-size: 12.5px;
  font-weight: 700;
}

.ins-section-count {
  font-size: 11px;
  font-weight: 700;
  color: var(--warn);
  background: rgba(245, 158, 11, 0.1);
  border: 1px solid rgba(245, 158, 11, 0.3);
  padding: 0 6px;
  border-radius: 999px;
  line-height: 1.6;
}

.ins-unit {
  font-size: 10.5px;
  font-weight: 600;
  color: var(--text-4);
}

.ins-red {
  color: var(--danger-soft) !important;
}

/* Progress bars */
.ins-bar-track {
  height: 6px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.07);
  overflow: hidden;
}

.ins-bar-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--accent-press), var(--accent-hover));
  transition: width 0.4s ease;
}

.ins-bar-fill.amber {
  background: linear-gradient(90deg, #d97706, var(--warn));
}

.ins-bar-fill.red {
  background: linear-gradient(90deg, #dc2626, var(--danger-soft));
}

.ins-bar-fill.blue {
  background: linear-gradient(90deg, #0284c7, #38bdf8);
}

/* Stock */
.ins-stock {
  margin-bottom: 12px;
}

.ins-stock:last-child {
  margin-bottom: 0;
}

.ins-stock-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}

.ins-stock-name {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-1);
}

.ins-stock-val {
  font-size: 14px;
  font-weight: 700;
  color: var(--accent);
}

.ins-stock-meta {
  display: flex;
  justify-content: space-between;
  font-size: 10.5px;
  color: var(--text-4);
  margin-top: 5px;
}

/* Bandwidth warnings */
.ins-warnings {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 14px;
}

.ins-warning {
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: rgba(245, 158, 11, 0.07);
  border: 1px solid rgba(245, 158, 11, 0.28);
  font-size: 11.5px;
}

.ins-warning-icon {
  width: 14px;
  height: 14px;
  color: var(--warn);
  flex-shrink: 0;
}

.ins-warning-name {
  flex: 1;
  color: var(--text-2);
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ins-warning-val {
  font-weight: 700;
  color: var(--warn);
}

/* Revenue chart */
.ins-chart {
  display: flex;
  align-items: flex-end;
  gap: 4px;
  height: 96px;
  padding: 16px 2px 0;
  background:
    linear-gradient(180deg, rgba(255, 255, 255, 0.025), rgba(255, 255, 255, 0));
  border: 1px solid rgba(255, 255, 255, 0.05);
  border-radius: var(--radius);
}

.ins-chart-col {
  flex: 1;
  height: 100%;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: flex-end;
  gap: 5px;
  min-width: 0;
  position: relative;
}

.ins-chart-bar {
  width: 100%;
  max-width: 16px;
  min-height: 3px;
  border-radius: 4px 4px 2px 2px;
  background: linear-gradient(180deg, var(--accent-hover), rgba(16, 185, 129, 0.35));
  transition: height 0.4s ease;
}

.ins-chart-bar.today {
  background: linear-gradient(180deg, #fbbf24, rgba(245, 158, 11, 0.4));
  box-shadow: 0 0 10px rgba(245, 158, 11, 0.35);
}

.ins-chart-bar.zero {
  background: rgba(255, 255, 255, 0.12);
  box-shadow: none;
}

.ins-chart-peak {
  position: absolute;
  top: -2px;
  font-size: 9.5px;
  font-weight: 700;
  color: var(--accent-hover);
  white-space: nowrap;
}

.ins-chart-day {
  font-size: 9.5px;
  color: var(--text-4);
  line-height: 1;
  padding-bottom: 6px;
}

.ins-chart-day.today {
  color: var(--warn);
  font-weight: 700;
}

.ins-chart-foot {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--text-4);
  margin-top: 8px;
}

/* App versions */
.ins-version {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 5px 0;
}

.ins-version-chip {
  flex-shrink: 0;
  min-width: 52px;
  text-align: center;
  font-size: 11px;
  font-weight: 700;
  color: var(--text-2);
  background: rgba(14, 165, 233, 0.09);
  border: 1px solid rgba(14, 165, 233, 0.28);
  border-radius: 999px;
  padding: 2px 7px;
  white-space: nowrap;
}

.ins-version-track {
  flex: 1;
  height: 5px;
}

.ins-version-count {
  flex-shrink: 0;
  min-width: 24px;
  text-align: right;
  font-size: 12px;
  font-weight: 700;
  color: var(--text-1);
}

.ins-version-pct {
  flex-shrink: 0;
  min-width: 34px;
  text-align: right;
  font-size: 11px;
  color: var(--text-4);
}

/* Top customers */
.ins-rank-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 6px 0;
}

.ins-rank {
  flex-shrink: 0;
  width: 22px;
  height: 22px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 7px;
  font-size: 11px;
  font-weight: 800;
  color: var(--text-3);
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid rgba(255, 255, 255, 0.08);
}

.ins-rank.rank-1 {
  color: #1a1205;
  background: linear-gradient(135deg, #fde68a, #f59e0b);
  border-color: rgba(245, 158, 11, 0.6);
}

.ins-rank.rank-2 {
  color: #0b1220;
  background: linear-gradient(135deg, #e2e8f0, #94a3b8);
  border-color: rgba(148, 163, 184, 0.6);
}

.ins-rank.rank-3 {
  color: #1c0f05;
  background: linear-gradient(135deg, #fdba74, #c2703d);
  border-color: rgba(194, 112, 61, 0.6);
}

.ins-rank-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.ins-rank-id {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ins-rank-track {
  height: 4px;
}

.ins-rank-val {
  flex-shrink: 0;
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-1);
}

/* Expiring soon */
.ins-exp-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border-radius: var(--radius-sm);
}

.ins-exp-row:nth-child(even) {
  background: rgba(255, 255, 255, 0.025);
}

.ins-exp-dot {
  flex-shrink: 0;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--warn);
  box-shadow: 0 0 6px rgba(245, 158, 11, 0.7);
}

.ins-exp-name {
  flex: 1;
  min-width: 0;
  font-size: 12px;
  color: var(--text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.ins-exp-date {
  flex-shrink: 0;
  font-size: 11px;
  font-weight: 700;
  color: var(--warn);
  background: rgba(245, 158, 11, 0.09);
  border: 1px solid rgba(245, 158, 11, 0.28);
  padding: 2px 7px;
  border-radius: 999px;
}

.ins-more {
  font-size: 11px;
  color: var(--text-4);
  text-align: center;
  padding-top: 7px;
}

/* ---- Insights polish on the dedicated page ---- */
.insights-card {
  background:
    radial-gradient(360px 180px at 0% -10%, rgba(124, 58, 237, 0.16), transparent 65%),
    radial-gradient(360px 200px at 100% 0%, rgba(16, 185, 129, 0.14), transparent 65%),
    linear-gradient(180deg, rgba(19, 28, 48, 0.82), rgba(14, 21, 38, 0.88)) padding-box,
    linear-gradient(140deg, rgba(167, 139, 250, 0.5), rgba(255, 255, 255, 0.08) 40%, rgba(16, 185, 129, 0.5)) border-box;
}

.ins-head-icon {
  background: linear-gradient(135deg, rgba(124, 58, 237, 0.35), rgba(16, 185, 129, 0.3));
  border-color: rgba(255, 255, 255, 0.16);
  color: #d1fae5;
}

@media (min-width: 1100px) {
  .ins-stat-grid { grid-template-columns: repeat(4, 1fr); gap: 10px; }
}

.ins-stat {
  background: rgba(255, 255, 255, 0.035);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  transition: transform 0.15s ease, border-color 0.15s ease;
}

.ins-stat:hover {
  transform: translateY(-2px);
  border-color: var(--accent-soft-border);
}

.ins-live-dot { animation: live-pulse 1.8s ease-in-out infinite; }

@keyframes live-pulse {
  0%, 100% { opacity: 1; box-shadow: 0 0 6px var(--accent); }
  50% { opacity: 0.45; box-shadow: 0 0 2px var(--accent); }
}

.ins-chart-bar {
  background: linear-gradient(180deg, #a78bfa, #10b981);
  border-radius: 4px 4px 2px 2px;
  transition: height 0.5s ease, filter 0.15s ease;
}

.ins-chart-bar.today {
  background: linear-gradient(180deg, #c4b5fd, #34d399);
  box-shadow: 0 0 12px rgba(52, 211, 153, 0.45);
}

.ins-chart-col:hover .ins-chart-bar { filter: brightness(1.25); }

.tools-panel{display:flex;flex-direction:column;gap:10px}
.profit-grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px}
.profit-grid div{background:rgba(255,255,255,.04);border:1px solid rgba(255,255,255,.08);border-radius:12px;padding:10px;display:flex;flex-direction:column;gap:4px}
.profit-grid span{font-size:11px;opacity:.65}.profit-grid b{font-size:14px}
.tool-input{width:100%;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.12);border-radius:12px;color:inherit;padding:10px;box-sizing:border-box}
.tool-input.small{flex:1}
.tool-row{display:flex;gap:8px}
.tool-btn{flex:1;padding:10px;border-radius:12px;border:1px solid rgba(255,255,255,.14);background:rgba(255,255,255,.05);color:inherit;font-weight:700;cursor:pointer;text-align:center}
.tool-btn.primary{background:linear-gradient(135deg,#059669,#10b981);color:#fff;border:none}
.tool-btn.danger{background:#b91c1c;color:#fff}
.qr-preview{width:110px;height:110px;object-fit:contain;border-radius:12px;background:#fff;padding:6px}
.tool-msg{color:#34d399;font-size:13px;margin:0}

/* ---- Tools polish ---- */
.profit-grid div {
  background: rgba(255, 255, 255, 0.035);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  padding: 12px;
}

.profit-grid b { font-size: 15px; }
.emerald { color: var(--accent); }

.tool-input {
  font: inherit;
  font-size: 13px;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}

.tool-input:focus {
  outline: none;
  border-color: rgba(167, 139, 250, 0.65);
  box-shadow: 0 0 0 3px rgba(124, 58, 237, 0.18);
}

textarea.tool-input { resize: vertical; min-height: 64px; }

.tool-btn {
  font: inherit;
  font-size: 12.5px;
  transition: all 0.15s ease;
}

.tool-btn:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.1);
  transform: translateY(-1px);
}

.tool-btn:disabled { opacity: 0.6; cursor: default; }

.tool-btn.primary {
  background: linear-gradient(120deg, #7c3aed, #059669);
  box-shadow: 0 8px 20px rgba(5, 150, 105, 0.3);
}

.tool-btn.primary:hover:not(:disabled) {
  background: linear-gradient(120deg, #8b5cf6, #10b981);
}

.file-btn { display: flex; align-items: center; justify-content: center; }

.qr-preview {
  box-shadow: 0 10px 24px rgba(0, 0, 0, 0.35);
}

.font-mono {
  font-family: 'JetBrains Mono', monospace;
}

.text-emerald {
  color: var(--accent) !important;
}

.text-amber {
  color: var(--warn) !important;
}

@media (prefers-reduced-motion: reduce) {
  .hero, .insights-card, .tools-panel, .ins-empty, .ins-live-dot {
    animation: none;
  }
}
.bc-picker{display:flex;flex-direction:column;gap:8px}
.bc-list{display:flex;flex-direction:column;gap:6px;max-height:240px;overflow:auto}
.bc-user{display:flex;justify-content:space-between;gap:10px;padding:10px 12px;border-radius:12px;border:1px solid var(--border,rgba(255,255,255,.08));background:rgba(255,255,255,.04);color:inherit;text-align:left;cursor:pointer}
.bc-user small{opacity:.6}
.bc-selected{display:flex;align-items:center;gap:8px;padding:10px 12px;border-radius:12px;background:rgba(16,185,129,.15);border:1px solid rgba(16,185,129,.4)}
.bc-selected span{opacity:.6}.bc-selected button{margin-left:auto;background:none;border:none;color:inherit;cursor:pointer}
.bc-empty{opacity:.6;text-align:center}
.bc-progress{display:flex;flex-direction:column;gap:8px;padding:12px;border-radius:14px;background:rgba(16,185,129,.08);border:1px solid rgba(16,185,129,.35)}
.bc-progress-head{display:flex;justify-content:space-between;font-size:14px}
.bc-bar{height:10px;border-radius:99px;background:rgba(255,255,255,.1);overflow:hidden}
.bc-bar i{display:block;height:100%;border-radius:99px;background:linear-gradient(90deg,#8b5cf6,#06b6d4,#34d399);transition:width .6s ease}
.bc-progress-meta{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12.5px;opacity:.85}
.bc-photo-preview{display:flex;align-items:center;gap:10px}.bc-photo-preview img{width:72px;height:72px;object-fit:cover;border-radius:12px;border:1px solid rgba(255,255,255,.15)}.bc-photo-preview small{opacity:.65;word-break:break-all}
</style>

.ins-exp-today{background:rgba(239,68,68,.1)!important;border:1px solid rgba(239,68,68,.35)}
.ins-exp-today .ins-exp-dot{background:#ef4444;box-shadow:0 0 8px rgba(239,68,68,.9)}
.ins-exp-today .ins-exp-name{color:#fca5a5;font-weight:700}
.ins-exp-today .ins-exp-date{color:#fff;background:#ef4444;border-color:#f87171}
