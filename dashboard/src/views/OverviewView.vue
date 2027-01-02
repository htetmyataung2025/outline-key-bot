<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { fetchOverview, fetchTopupMonthly, fetchProfitMonthly, updateProfitMonthlyCost, triggerHaptic } from '@/api'
import { markInitialSyncDone } from '@/composables/initialSync'
import {
  NTag,
  NProgress,
  useMessage,
} from 'naive-ui'
import {
  ServerOutline,
  KeyOutline,
  PeopleOutline,
  ReceiptOutline,
  CashOutline,
  ArrowForwardOutline,
  FlashOutline,
  GiftOutline,
} from '@vicons/ionicons5'

const router = useRouter()
const message = useMessage()

const loading = ref(true)
const overviewData = ref<any>(null)
const topupMonthly = ref<any>(null)
const profitMonthly = ref<any>(null)
const editingCost = ref(false)
const costInput = ref('')
async function saveProfitCost() {
  const v = Number(String(costInput.value).replace(/[^0-9]/g, ''))
  if (!v || v < 0) { message.error('အရင်း ပမာဏ မှန်မှန်ထည့်ပါ'); return }
  try {
    profitMonthly.value = await updateProfitMonthlyCost(v)
    editingCost.value = false
    message.success('အရင်း ပြင်ပြီးပါပြီ')
  } catch (e: any) { message.error(e?.response?.data?.error || 'ပြင်မရပါ') }
}
function fmtKs(v: any) { return (Number(v) || 0).toLocaleString() }

const lastRefreshedAt = ref('')

// Computed cluster stats
function fmtDataGb(gb:any):string{const v=Number(gb)||0;return v>=1000?`${(v/1000).toFixed(2)} TB`:`${v.toLocaleString(undefined,{maximumFractionDigits:2})} GB`}
const totalGbNum=computed(()=> (overviewData.value?.servers||[]).reduce((a:number,x:any)=>a+(Number(x.total_transferred_gb)||0),0))
const totalBandwidthGb=computed(()=>fmtDataGb(totalGbNum.value))
const maxServerGb=computed(()=>Math.max(1,...(overviewData.value?.servers||[]).map((x:any)=>Number(x.total_transferred_gb)||0)))
function serverShare(srv:any){return totalGbNum.value?Math.round((Number(srv.total_transferred_gb)||0)/totalGbNum.value*100):0}
// Real daily snapshots (this device): today usage + 7d sparkline, no demo data.
const snapshots=ref<Record<string,number>>({})
function recordSnapshot(){try{const today=new Date().toISOString().slice(0,10);const raw=JSON.parse(localStorage.getItem('he-data-snapshots')||'{}');if(raw[today]===undefined&&totalGbNum.value>0){raw[today]=totalGbNum.value;const keys=Object.keys(raw).sort().slice(-14);const trimmed:any={};keys.forEach(k=>trimmed[k]=raw[k]);localStorage.setItem('he-data-snapshots',JSON.stringify(trimmed));snapshots.value=trimmed}else snapshots.value=raw}catch{snapshots.value={}}}
const todayUsageGb=computed(()=>{const t=new Date().toISOString().slice(0,10);const base=snapshots.value[t];return base===undefined?null:Math.max(0,totalGbNum.value-base)})
const sparkPoints=computed(()=>{const entries=Object.entries(snapshots.value).sort().slice(-7);if(entries.length<2)return'';const vals=entries.map(([,v])=>Number(v));const min=Math.min(...vals),max=Math.max(...vals),range=Math.max(1,max-min);return entries.map(([,v],i)=>`${(i/(entries.length-1))*100},${34-((Number(v)-min)/range)*30}`).join(' ')})
const sparkDays=computed(()=>Object.keys(snapshots.value).sort().slice(-7).length)

const activeServersCount = computed(() => {
  if (!overviewData.value?.servers) return 0
  return overviewData.value.servers.filter((s: any) => s.is_active).length
})

const totalServersCount = computed(() => {
  return overviewData.value?.servers?.length || 0
})

const avgPingLatency = computed(() => {
  if (!overviewData.value?.servers) return 0
  const active = overviewData.value.servers.filter((s: any) => s.is_active && s.latency_ms > 0)
  if (!active.length) return 0
  const sum = active.reduce((acc: number, s: any) => acc + s.latency_ms, 0)
  return Math.round(sum / active.length)
})

// Compact 1-2 letter badge derived from a server's name (no hardcoded flag).
function serverFlag(srv: any): string {
  const m = (srv?.name || '').match(/[\u{1F1E6}-\u{1F1FF}]{2}/u)
  if (m) return m[0]
  return ({ '1': '🇸🇬', '2': '🇸🇬', '3': '🇯🇵', '4': '🇺🇸', '5': '🇹🇭' } as any)[String(srv?.id)] || '🌐'
}

async function loadData(opts?: { force?: boolean; isRetry?: boolean; silent?: boolean }) {
  const force = opts?.force ?? false
  const isRetry = opts?.isRetry ?? false
  const silent = opts?.silent ?? false
  // Silent mode = background refresh on a pushed change: never wipe the
  // page into a spinner, just swap the data in when it arrives.
  if (!silent) loading.value = true
  let willRetry = false
  try {
    overviewData.value = await fetchOverview(force)
    fetchTopupMonthly().then((d: any) => { topupMonthly.value = d }).catch(() => {})
    fetchProfitMonthly().then((d: any) => { profitMonthly.value = d }).catch(() => {})
    recordSnapshot()
    const now = new Date()
    lastRefreshedAt.value = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  } catch (err: any) {
    // A cold cache triggers a live server probe that can occasionally be slow.
    // Retry once quietly (the background refresh usually warms the cache), and
    // never wipe already-loaded data just because a refresh failed.
    if (!isRetry && !overviewData.value) {
      willRetry = true
      loading.value = false
      await new Promise((resolve) => setTimeout(resolve, 1200))
      return loadData({ isRetry: true, silent })
    }
    message.error(err?.response?.data?.error || 'Failed to load telemetry data')
  } finally {
    if (!silent) loading.value = false
    // Entry splash waits for this: data ready (or finally failed) means
    // the owner can enter straight onto the page. A pending retry keeps
    // the splash up until the retry settles.
    if (!willRetry) markInitialSyncDone()
  }
}


function goToSlips() {
  triggerHaptic('light')
  router.push('/slips')
}

function goToKeys(serverId?: string | number) {
  triggerHaptic('light')
  if (serverId) {
    router.push({ path: '/keys', query: { server: String(serverId) } })
  } else {
    router.push('/keys')
  }
}

onMounted(() => {
  loadData()
})

defineExpose({
  loadData,
})
</script>

<template>
  <div class="overview-container">
      <div v-if="overviewData" class="overview-grid">
        <!-- ROW 1: 4 KPI Cards (Desktop 4-col, Mobile 2x2 grid) -->
        <div class="kpi-row">
          <!-- KPI 1: Active Keys -->
          <div class="kpi-card" @click="goToKeys()">
            <div class="kpi-meta">
              <span class="kpi-label">Active Keys</span>
              <KeyOutline class="kpi-icon emerald" />
            </div>
            <div class="kpi-value font-mono" v-countup="overviewData.metrics.total_active_keys"></div>
            <div class="kpi-sub">
              <span>All nodes online</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
          </div>

          <!-- KPI 2: Customers -->
          <div class="kpi-card" @click="router.push('/customers')">
            <div class="kpi-meta">
              <span class="kpi-label">Customers</span>
              <PeopleOutline class="kpi-icon blue" />
            </div>
            <div class="kpi-value font-mono" v-countup="overviewData.metrics.total_customers"></div>
            <div class="kpi-sub">
              <span>User directory</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
          </div>

          <!-- KPI 3: Pending Slips -->
          <div
            class="kpi-card"
            :class="{ 'kpi-alert': overviewData.metrics.pending_slips > 0 }"
            @click="goToSlips"
          >
            <div class="kpi-meta">
              <span class="kpi-label">Pending Slips</span>
              <ReceiptOutline class="kpi-icon amber" />
            </div>
            <div
              class="kpi-value font-mono"
              :class="{ 'text-amber': overviewData.metrics.pending_slips > 0 }"
              v-countup="overviewData.metrics.pending_slips"
            ></div>
            <div class="kpi-sub">
              <span v-if="overviewData.metrics.pending_slips > 0" class="alert-text">
                Needs review
              </span>
              <span v-else class="text-muted">Cleared</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
          </div>

          <!-- KPI 4: Today's Revenue -->
          <div class="kpi-card" @click="router.push('/customers')">
            <div class="kpi-meta">
              <span class="kpi-label">Today's Sales</span>
              <CashOutline class="kpi-icon emerald" />
            </div>
            <div class="kpi-value font-mono text-emerald">
              <span v-countup="overviewData.metrics.today_revenue_ks"></span>
              <span class="kpi-unit">MMK</span>
            </div>
            <div class="kpi-sub">
              <span>Month: {{ overviewData.metrics.month_revenue_ks.toLocaleString() }} MMK</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
          </div>

          <!-- KPI 5: Loyalty Points -->
          <div class="kpi-card" @click="router.push('/customers')">
            <div class="kpi-meta">
              <span class="kpi-label">Points in Circulation</span>
              <GiftOutline class="kpi-icon amber" />
            </div>
            <div class="kpi-value font-mono text-amber" v-countup="overviewData.metrics.points_circulation || 0"></div>
            <div class="kpi-sub">
              <span>{{ overviewData.metrics.points_holders || 0 }} holders · {{ overviewData.metrics.points_starters_redeemed || 0 }} redeemed</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
          </div>

          <!-- KPI 6: Reward Velocity (tuning signal for the reward table) -->
          <div class="kpi-card" @click="router.push('/settings')">
            <div class="kpi-meta">
              <span class="kpi-label">Reward Velocity</span>
              <TrendingUpOutline class="kpi-icon amber" />
            </div>
            <div class="kpi-value font-mono text-amber">
              <span v-countup="overviewData.metrics.points_est_days_to_starter || 0"></span>
              <span class="kpi-unit">days → Starter</span>
            </div>
            <div class="kpi-sub">
              <span>~{{ overviewData.metrics.points_reward_ev || 0 }} pts/claim · {{ overviewData.metrics.points_active_claimers || 0 }} active (48h)</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
          </div>
        </div>


        <!-- This Month Top-Up: approved slip inflow only, separate from Purchase -->
        <div v-if="topupMonthly" class="topup-card">
          <div class="topup-head">
            <div>
              <div class="topup-title">💰 This Month Top-Up</div>
              <div class="topup-sub">Bot ပြေစာ ဝင်ငွေ · {{ topupMonthly.month_label }} · Purchase မဟုတ်ပါ</div>
            </div>
            <span class="topup-badge">{{ topupMonthly.count }} slips</span>
          </div>
          <div class="topup-total font-mono">{{ fmtKs(topupMonthly.total_ks) }} <span class="topup-unit">Ks</span></div>
          <div class="topup-meta">
            <span>ယနေ့: <b class="font-mono">{{ fmtKs(topupMonthly.today_ks) }} Ks</b> ({{ topupMonthly.today_count }})</span>
            <span v-if="topupMonthly.methods?.length">{{ topupMonthly.methods.map((m: any) => `${m.method} ${fmtKs(m.total_ks)}`).join(' · ') }}</span>
          </div>
        </div>

        <!-- Monthly cost vs profit: top-up inflow - server cost (156,000 Ks) -->
        <div v-if="profitMonthly" class="profit-card">
          <div class="topup-head">
            <div>
              <div class="topup-title">📊 အရင်း / အမြတ်</div>
              <div class="topup-sub">{{ profitMonthly.month_label }} · ဝင်ငွေ (Top-Up) − ဆာဗာအရင်း</div>
            </div>
            <button class="profit-edit" @click="editingCost = !editingCost; costInput = String(profitMonthly.cost_ks)">✏️ အရင်းပြင်</button>
          </div>
          <div v-if="editingCost" class="profit-edit-row">
            <input v-model="costInput" inputmode="numeric" class="profit-input" placeholder="156000" />
            <button class="profit-save" @click="saveProfitCost">သိမ်း</button>
          </div>
          <div class="profit-grid3">
            <div><span>ဝင်ငွေ</span><b class="font-mono">{{ fmtKs(profitMonthly.inflow_ks) }} Ks</b></div>
            <div><span>အရင်း (ဆာဗာ)</span><b class="font-mono">{{ fmtKs(profitMonthly.cost_ks) }} Ks</b></div>
            <div><span>အမြတ်</span><b class="font-mono" :class="profitMonthly.profit_ks >= 0 ? 'profit-pos' : 'profit-neg'">{{ profitMonthly.profit_ks >= 0 ? '+' : '' }}{{ fmtKs(profitMonthly.profit_ks) }} Ks</b></div>
          </div>
          <div class="topup-meta">
            <span>{{ profitMonthly.breakdown.map((b: any) => `${b.name} ${b.price}`).join(' · ') }}</span>
          </div>
        </div>

        <!-- ROW 2: Split Layout (Left: Servers, Right: Quick Panel) -->
        <div class="main-split-layout">
          <!-- Left: Servers -->
          <div class="cluster-section">
            <div class="section-title-bar">
              <div class="title-left">
                <ServerOutline class="sec-icon" />
                <h2 class="sec-title">Servers</h2>
                <span class="sec-count">{{ activeServersCount }}/{{ totalServersCount }} Online</span>
              </div>
              <span class="sec-hint desktop-only">Outline VPN servers</span>
            </div>

            <!-- Server Node Cards List -->
            <div class="nodes-list">
              <div
                v-for="srv in overviewData.servers"
                :key="srv.id"
                class="node-row-card"
                :class="{ 'offline': !srv.is_active }"
              >
                <!-- Node Header Row -->
                <div class="node-main">
                  <div class="node-identity">
                    <div class="flag-badge">{{ serverFlag(srv) }}</div>
                    <div>
                      <div class="node-name-text">
                        {{ srv.name }}
                        <span class="node-id-tag">#{{ srv.id }}</span>
                      </div>
                      <span class="node-endpoint-text desktop-only">
                        {{ srv.is_active ? 'Connected & Healthy' : 'Endpoint Not Configured' }}
                      </span>
                    </div>
                  </div>

                  <div class="node-status-tag" :class="srv.is_active ? 'online' : 'offline'">
                    <span class="dot"></span>
                    <span>{{ srv.is_active ? 'ONLINE' : 'OFFLINE' }}</span>
                  </div>
                </div>

                <!-- Node Metrics Grid -->
                <div class="node-metrics-bar">
                  <div class="metric-item">
                    <span class="m-label">Ping</span>
                    <span
                      class="m-val font-mono"
                      :class="{
                        emerald: srv.latency_ms > 0 && srv.latency_ms < 200,
                        amber: srv.latency_ms >= 200 && srv.latency_ms < 400,
                        red: srv.latency_ms >= 400 || !srv.is_active,
                      }"
                    >
                      <FlashOutline class="mini-icon" />
                      {{ srv.is_active ? `${srv.latency_ms} ms` : 'N/A' }}
                    </span>
                  </div>

                  <div class="metric-item">
                    <span class="m-label">Keys</span>
                    <span class="m-val font-mono">{{ srv.total_keys }} keys</span>
                  </div>

                  <div class="metric-item">
                    <span class="m-label">Data</span>
                    <span class="m-val font-mono text-emerald">{{ fmtDataGb(srv.total_transferred_gb) }}</span>
                  </div>
                </div>

                <!-- Progress & Action -->
                <div class="node-footer-bar">
                  <div class="progress-wrap">
                    <NProgress
                      class="server-data-bar"
                      type="line"
                      :percentage="Math.min(100, Math.round((srv.total_transferred_gb / 50000) * 100))"
                      :show-indicator="false"
                      status="success"
                      :height="10"
                    />
                  </div>
                  <button
                    class="node-filter-btn"
                    :disabled="!srv.is_active"
                    @click="goToKeys(srv.id)"
                  >
                    <span>View Keys</span>
                    <ArrowForwardOutline class="btn-mini-arrow" />
                  </button>
                </div>
              </div>
            </div>
            <div class="panel-card" style="margin-top:14px"><h3 class="panel-heading">Server Data Compare</h3>
              <div v-for="srv in overviewData.servers" :key="'cmp'+srv.id" class="compare-row">
                <span class="compare-name">{{ srv.name }}</span>
                <div class="compare-track"><div class="compare-fill" :style="{width:Math.max(2,(Number(srv.total_transferred_gb)||0)/maxServerGb*100)+'%'}"></div></div>
                <span class="compare-val font-mono">{{ fmtDataGb(srv.total_transferred_gb) }} · {{ serverShare(srv) }}%</span>
              </div>
            </div>
          </div>

          <!-- Right: Telemetry Summary & Quick Actions -->
          <div class="side-panel">
            <!-- Cluster Status Card -->
            <div class="panel-card">
              <h3 class="panel-heading">Network Summary</h3>

              <div class="telemetry-items">
                <div class="telemetry-row">
                  <span class="t-label">Network Load</span>
                  <span class="t-val font-mono text-emerald">{{ totalBandwidthGb }}</span>
                </div>

                <div class="telemetry-row">
                  <span class="t-label">Average Latency</span>
                  <span class="t-val font-mono">{{ avgPingLatency }} ms</span>
                </div>

                <div class="telemetry-row">
                  <span class="t-label">Active Nodes</span>
                  <span class="t-val font-mono">{{ activeServersCount }} of {{ totalServersCount }}</span>
                </div>

                <div class="telemetry-row"><span class="t-label">Today Usage</span><span class="t-val font-mono text-emerald">{{ todayUsageGb===null?'—':fmtDataGb(todayUsageGb) }}</span></div>
                <div class="telemetry-row"><span class="t-label">Data Trend · 7d</span><span v-if="sparkPoints"><svg width="110" height="38" viewBox="0 0 100 38"><polyline :points="sparkPoints" fill="none" stroke="#10b981" stroke-width="2.5" stroke-linejoin="round"/></svg></span><span v-else class="t-val font-mono">{{ sparkDays }}/7 days</span></div>
                <div class="telemetry-row">
                  <span class="t-label">Cluster Status</span>
                  <NTag
                    :type="activeServersCount === totalServersCount ? 'success' : 'warning'"
                    size="tiny"
                    round
                    :bordered="false"
                  >
                    {{ activeServersCount === totalServersCount ? 'Optimal' : 'Degraded' }}
                  </NTag>
                </div>
              </div>
            </div>

            <!-- Quick Management Card -->
            <div class="panel-card">
              <h3 class="panel-heading">Quick Actions</h3>

              <div class="quick-actions-list">
                <button class="quick-btn" @click="goToSlips">
                  <div class="quick-btn-left">
                    <ReceiptOutline class="q-icon amber" />
                    <span>Review Pending Slips</span>
                  </div>
                  <span v-if="overviewData.metrics.pending_slips > 0" class="q-badge">
                    {{ overviewData.metrics.pending_slips }}
                  </span>
                  <ArrowForwardOutline v-else class="q-arrow" />
                </button>

                <button class="quick-btn" @click="goToKeys()">
                  <div class="quick-btn-left">
                    <KeyOutline class="q-icon emerald" />
                    <span>Create Outline Key</span>
                  </div>
                  <ArrowForwardOutline class="q-arrow" />
                </button>

                <button class="quick-btn" @click="router.push('/redeems')">
                  <div class="quick-btn-left">
                    <GiftOutline class="q-icon blue" />
                    <span>Generate Vouchers</span>
                  </div>
                  <ArrowForwardOutline class="q-arrow" />
                </button>

                <button class="quick-btn" @click="router.push('/customers')">
                  <div class="quick-btn-left">
                    <PeopleOutline class="q-icon" />
                    <span>Customer Balances</span>
                  </div>
                  <ArrowForwardOutline class="q-arrow" />
                </button>
              </div>
            </div>
          </div>
        </div>
      </div>
    
  </div>
</template>

<style scoped>
.overview-container {
  max-width: 1200px;
  margin: 0 auto;
  padding: 4px 0 20px;
}

@media (max-width: 767px) {
  .overview-container {
    padding: 2px 0 40px;
  }
}

/* Header */
.overview-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  margin-bottom: 12px;
  justify-content: flex-end;
}

@media (max-width: 767px) {
  .overview-header {
    align-items: center;
    margin-bottom: 10px;
    padding: 0;
  }
}

.header-titles {
  display: flex;
  flex-direction: column;
}

.breadcrumb-tag {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.6px;
  color: var(--accent);
  margin-bottom: 2px;
}

.tag-icon {
  width: 13px;
  height: 13px;
}

.view-title {
  margin: 0;
  font-size: 20px;
  font-weight: 700;
  color: var(--text-1);
  letter-spacing: -0.3px;
  line-height: 1.2;
}

@media (max-width: 767px) {
  .view-title {
    font-size: 18px;
  }
}

.header-btns {
  display: flex;
  align-items: center;
  gap: 8px;
}

.btn-secondary {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 6px 11px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.08);
  border-radius: 7px;
  color: var(--text-2);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
}

.btn-secondary:hover {
  background: rgba(255, 255, 255, 0.08);
  color: var(--text-1);
}

.btn-primary {
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 6px 12px;
  background: var(--accent);
  border: 1px solid var(--accent);
  border-radius: 7px;
  color: var(--accent-contrast);
  font-size: 12px;
  font-weight: 700;
  cursor: pointer;
  transition: all 0.15s ease;
}

.btn-primary:hover {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}

.btn-icon {
  width: 14px;
  height: 14px;
}

.btn-secondary:disabled {
  opacity: 0.7;
  cursor: default;
}

.btn-spinner {
  width: 14px;
  height: 14px;
  border: 2px solid rgba(148, 163, 184, 0.25);
  border-top-color: currentColor;
  border-radius: 50%;
  animation: loader-rotate 0.7s linear infinite;
  flex-shrink: 0;
}

@keyframes loader-rotate {
  to { transform: rotate(360deg); }
}

/* Overview Grid */
.overview-grid {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

/* 1. KPI Row: Desktop 5-col, Mobile 2x2 grid */
.kpi-row {
  display: grid;
  grid-template-columns: repeat(5, 1fr);
  gap: 12px;
}

@media (max-width: 1100px) {
  .kpi-row {
    grid-template-columns: repeat(3, 1fr);
  }
}

@media (max-width: 900px) {
  .kpi-row {
    grid-template-columns: repeat(2, 1fr);
    gap: 8px;
  }
}

.kpi-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  cursor: pointer;
  transition: all 0.15s ease;
  min-height: 94px;
}

@media (max-width: 767px) {
  .kpi-card {
    padding: 13px 14px;
    min-height: 82px;
  }
}

.kpi-card:hover {
  background: var(--surface-hover);
  border-color: rgba(255, 255, 255, 0.14);
}

.kpi-alert {
  border-color: rgba(245, 158, 11, 0.4);
  background: rgba(245, 158, 11, 0.03);
}

.kpi-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.kpi-label {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-3);
}

.kpi-icon {
  width: 15px;
  height: 15px;
  color: var(--text-4);
}

.kpi-icon.emerald { color: var(--accent); }
.kpi-icon.blue { color: var(--info); }
.kpi-icon.amber { color: var(--warn); }

.kpi-value {
  font-size: 21px;
  font-weight: 700;
  color: var(--text-1);
  line-height: 1.1;
  margin: 4px 0 2px 0;
}

@media (max-width: 767px) {
  .kpi-value {
    font-size: 19px;
  }
}

.kpi-unit {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-3);
  margin-left: 2px;
}

.kpi-sub {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11.5px;
  color: var(--text-4);
}

.alert-text {
  color: var(--warn);
  font-weight: 600;
}

.sub-arrow {
  width: 11px;
  height: 11px;
  color: var(--text-4);
  transition: transform 0.15s ease;
}

.kpi-card:hover .sub-arrow {
  transform: translateX(2px);
  color: var(--text-2);
}

/* 2. Split Layout: 1fr on mobile, 1fr 320px on desktop */
.main-split-layout {
  display: grid;
  grid-template-columns: 1fr 320px;
  gap: 16px;
  align-items: start;
}

@media (max-width: 900px) {
  .main-split-layout {
    grid-template-columns: 1fr;
  }
}

/* Section Header */
.section-title-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}

.title-left {
  display: flex;
  align-items: center;
  gap: 7px;
}

.sec-icon {
  width: 16px;
  height: 16px;
  color: var(--accent);
}

.sec-title {
  margin: 0;
  font-size: 14.5px;
  font-weight: 700;
  color: var(--text-1);
}

.sec-count {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-3);
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.08);
  padding: 1px 6px;
  border-radius: 6px;
}

.sec-hint {
  font-size: 11px;
  color: var(--text-4);
}

/* Node Cards List */
.nodes-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.node-row-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius);
  padding: 15px 16px;
  display: flex;
  flex-direction: column;
  gap: 11px;
  transition: all 0.15s ease;
}

@media (max-width: 767px) {
  .node-row-card {
    padding: 10px 12px;
  }
}

.node-row-card:hover {
  background: var(--surface-hover);
  border-color: rgba(255, 255, 255, 0.12);
}

.node-row-card.offline {
  border-color: rgba(239, 68, 68, 0.2);
  background: rgba(239, 68, 68, 0.02);
}

.node-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
}

.node-identity {
  display: flex;
  align-items: center;
  gap: 8px;
}

.flag-badge {
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid rgba(255, 255, 255, 0.08);
  font-size: 11px;
  font-weight: 700;
  padding: 2px 5px;
  border-radius: 5px;
  color: var(--text-2);
}

.node-name-text {
  font-size: 13.5px;
  font-weight: 700;
  color: var(--text-1);
  display: flex;
  align-items: center;
  gap: 6px;
}

.node-id-tag {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-4);
}

.node-endpoint-text {
  font-size: 11.5px;
  color: var(--text-4);
}

.node-status-tag {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.5px;
  padding: 2px 7px;
  border-radius: 10px;
}

.node-status-tag.online {
  background: rgba(16, 185, 129, 0.1);
  color: var(--accent);
  border: 1px solid rgba(16, 185, 129, 0.25);
}

.node-status-tag.offline {
  background: rgba(239, 68, 68, 0.1);
  color: var(--danger-soft);
  border: 1px solid rgba(239, 68, 68, 0.25);
}

.node-status-tag .dot {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background-color: currentColor;
}

/* Node Metrics Bar */
.node-metrics-bar {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px;
  background: rgba(0, 0, 0, 0.2);
  border: 1px solid rgba(255, 255, 255, 0.04);
  border-radius: 7px;
  padding: 6px 10px;
}

.metric-item {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.m-label {
  font-size: 11px;
  color: var(--text-4);
  font-weight: 500;
}

.m-val {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-2);
  display: flex;
  align-items: center;
  gap: 3px;
}

.m-val.emerald { color: var(--accent); }
.m-val.amber { color: var(--warn); }
.m-val.red { color: var(--danger); }

.mini-icon {
  width: 11px;
  height: 11px;
}

/* Node Footer */
.node-footer-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
}

.progress-wrap {
  flex: 1;
}

.node-filter-btn {
  display: flex;
  align-items: center;
  gap: 3px;
  background: transparent;
  border: none;
  color: var(--text-3);
  font-size: 11px;
  font-weight: 600;
  cursor: pointer;
  transition: color 0.15s ease;
  padding: 0;
}

.node-filter-btn:hover:not(:disabled) {
  color: var(--accent);
}

.node-filter-btn:disabled {
  opacity: 0.3;
  cursor: not-allowed;
}

.btn-mini-arrow {
  width: 10px;
  height: 10px;
}

/* Right Side Panel */
.side-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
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

.telemetry-items {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.telemetry-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 11.5px;
}

.t-label {
  color: var(--text-3);
}

.t-val {
  font-weight: 600;
  color: var(--text-1);
}

/* Quick Actions List */
.quick-actions-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.quick-btn {
  display: flex;
  align-items: center;
  justify-content: space-between;
  width: 100%;
  padding: 7px 9px;
  background: rgba(255, 255, 255, 0.02);
  border: 1px solid rgba(255, 255, 255, 0.06);
  border-radius: 7px;
  color: var(--text-2);
  font-size: 11.5px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.15s ease;
}

.quick-btn:hover {
  background: rgba(255, 255, 255, 0.06);
  color: var(--text-1);
  border-color: rgba(255, 255, 255, 0.12);
}

.quick-btn-left {
  display: flex;
  align-items: center;
  gap: 7px;
}

.q-icon {
  width: 14px;
  height: 14px;
  color: var(--text-3);
}

.q-icon.amber { color: var(--warn); }
.q-icon.emerald { color: var(--accent); }
.q-icon.blue { color: var(--info); }

.q-badge {
  background: var(--warn);
  color: var(--surface-2);
  font-size: 11px;
  font-weight: 800;
  padding: 1px 5px;
  border-radius: 8px;
}

.q-arrow {
  width: 11px;
  height: 11px;
  color: var(--text-4);
}

/* Visibility helpers */
.desktop-only {
  display: flex;
}

@media (max-width: 767px) {
  .desktop-only {
    display: none !important;
  }
}

/* Font & color utilities */
.font-mono {
  font-family: 'JetBrains Mono', monospace;
}

.text-emerald {
  color: var(--accent) !important;
}

.text-amber {
  color: var(--warn) !important;
}

.text-muted {
  color: var(--text-4) !important;
}


/* Insights-style glass tint, tuned for this view (2026-12-22) */
.kpi-card, .node-row-card, .panel-card, .side-panel {
  background: linear-gradient(155deg, rgba(124, 58, 237, 0.07), var(--surface) 45%, rgba(16, 185, 129, 0.05));
  border-color: rgba(167, 139, 250, 0.15);
  border-radius: 16px;
}

/* This Month Top-Up card */
.topup-card{position:relative;overflow:hidden;border-radius:16px;padding:12px 14px;border:1px solid rgba(167,139,250,.35);background:linear-gradient(135deg,rgba(124,58,237,.28),rgba(219,39,119,.16) 55%,rgba(16,185,129,.18));backdrop-filter:blur(16px);box-shadow:0 12px 32px rgba(124,58,237,.18)}
.topup-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px}
.topup-title{font-size:14px;font-weight:800;color:var(--text-1)}
.topup-sub{font-size:11px;color:var(--text-3);margin-top:2px}
.topup-badge{flex-shrink:0;font-size:11px;font-weight:700;padding:5px 10px;border-radius:999px;color:#fff;background:linear-gradient(90deg,#7c3aed,#db2777)}
.topup-total{font-size:22px;font-weight:800;line-height:1.15;margin:4px 0 2px;color:var(--text-1)}
.topup-unit{font-size:15px;color:var(--text-3)}
.topup-meta{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:11.5px;color:var(--text-3)}
.topup-bars{display:flex;align-items:flex-end;gap:5px;margin:16px 0 6px;overflow-x:auto;padding-bottom:2px}
.topup-bar-wrap{display:flex;flex-direction:column;align-items:center;gap:4px;min-width:20px;flex:1}
.topup-bar{width:100%;max-width:26px;border-radius:6px 6px 2px 2px;background:linear-gradient(180deg,#a78bfa,#db2777);min-height:4px}
.topup-bar-day{font-size:10px;color:var(--text-4)}
.topup-days{margin-top:8px;border-top:1px solid rgba(255,255,255,.08)}
.topup-day-row{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:7px 0;border-bottom:1px solid rgba(255,255,255,.05);font-size:12.5px;color:var(--text-2)}
.topup-cum{color:var(--accent);font-weight:700}
@media (max-width:767px){.topup-card{padding:11px 13px}.topup-total{font-size:20px}}
/* Monthly cost vs profit card */
.profit-card{position:relative;overflow:hidden;border-radius:16px;padding:12px 14px;margin-top:12px;border:1px solid rgba(16,185,129,.35);background:linear-gradient(135deg,rgba(16,185,129,.20),rgba(124,58,237,.16) 60%,rgba(219,39,119,.12));backdrop-filter:blur(16px);box-shadow:0 12px 32px rgba(16,185,129,.14)}
.profit-grid3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:8px;margin:8px 0 6px}
.profit-grid3 div{background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.09);border-radius:12px;padding:9px 10px;display:flex;flex-direction:column;gap:3px;min-width:0}
.profit-grid3 span{font-size:11px;color:var(--text-3)}
.profit-grid3 b{font-size:14.5px;color:var(--text-1);white-space:nowrap}
.profit-pos{color:#34d399!important}.profit-neg{color:#f87171!important}
.profit-edit{flex-shrink:0;font-size:11px;font-weight:700;padding:5px 10px;border-radius:999px;border:1px solid rgba(167,139,250,.45);color:var(--text-1);background:rgba(124,58,237,.22);cursor:pointer}
.profit-edit-row{display:flex;gap:8px;margin-top:8px}
.profit-input{flex:1;min-width:0;padding:8px 10px;border-radius:10px;border:1px solid rgba(167,139,250,.45);background:rgba(0,0,0,.25);color:var(--text-1);font-size:14px}
.profit-save{padding:8px 16px;border-radius:10px;border:none;color:#fff;font-weight:700;background:linear-gradient(90deg,#059669,#7c3aed);cursor:pointer}
@media (max-width:767px){.profit-card{padding:11px 13px}.profit-grid3 b{font-size:12.5px}}

</style>
