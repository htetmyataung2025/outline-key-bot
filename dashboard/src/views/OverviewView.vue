<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { fetchOverview, triggerHaptic, sendBroadcast, fetchProfit, checkServerAlert, downloadBackup, fetchSettings, updateSettings } from '@/api'
import {
  NTag,
  NSpin,
  NProgress,
  NTooltip,
  useMessage,
} from 'naive-ui'
import {
  ServerOutline,
  KeyOutline,
  PeopleOutline,
  ReceiptOutline,
  CashOutline,
  ArrowForwardOutline,
  PulseOutline,
  FlashOutline,
  RefreshOutline,
  AddOutline,
  GiftOutline,
  TrendingUpOutline,
  ChatbubbleEllipsesOutline,
  TimeOutline,
  PhonePortraitOutline,
  TrophyOutline,
  BarChartOutline,
  WarningOutline,
} from '@vicons/ionicons5'

const router = useRouter()
const message = useMessage()

const loading = ref(true)
const overviewData = ref<any>(null)

const bcText = ref(''); const bcBusy = ref(false); const toolMsg = ref('')
const profit = ref<any>(null); const maint = ref(false); const qrPreview = ref('')
async function loadTools(){ try{ profit.value = await fetchProfit(); const s = await fetchSettings(); maint.value = !!s.maintenance_mode; qrPreview.value = s.payment_qr || '' }catch(e){} }
async function doBroadcast(){ if(!bcText.value.trim()) return; if(!confirm('Customer အားလုံးကို ပို့မှာ သေချာလား?')) return; bcBusy.value=true; try{ const r=await sendBroadcast(bcText.value); toolMsg.value=`Broadcast စပြီ — ${r.recipients} ယောက်`; bcText.value='' }catch(e:any){ toolMsg.value=e?.response?.data?.error||'Failed' } bcBusy.value=false }
async function toggleMaint(){ maint.value=!maint.value; await updateSettings({maintenance_mode: maint.value}); toolMsg.value=maint.value?'Maintenance ON — ဝယ်လို့မရတော့ဘူး':'Maintenance OFF' }
async function doAlertCheck(){ const r=await checkServerAlert(); toolMsg.value=r.down?.length?('Down: '+r.down.join(', ')):'Server အားလုံး OK' }
async function onQr(e:any){ const f=e.target.files?.[0]; if(!f) return; const r=new FileReader(); r.onload=async()=>{ qrPreview.value=String(r.result); await updateSettings({payment_qr: qrPreview.value}); toolMsg.value='QR ပြောင်းပြီးပြီ' }; r.readAsDataURL(f) }
const costName=ref(''); const costAmt=ref('')
async function addCost(){ const s=await fetchSettings(); const costs=[...(s.vps_costs||[]),{name:costName.value,amount_ks:Number(costAmt.value)||0}]; await updateSettings({vps_costs:costs}); costName.value='';costAmt.value=''; loadTools() }
const lastRefreshedAt = ref('')

// Computed cluster stats
const totalBandwidthGb = computed(() => {
  if (!overviewData.value?.servers) return '0.0'
  const sum = overviewData.value.servers
    .reduce((acc: number, s: any) => acc + (Number(s.total_transferred_gb) || 0), 0)
  return sum.toLocaleString(undefined, { minimumFractionDigits: 1, maximumFractionDigits: 2 })
})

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

// ---- Insights helpers (presentation only; data from overviewData.insights) ----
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

function fmtKs(v: any): string {
  return (Number(v) || 0).toLocaleString()
}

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
  try {
    overviewData.value = await fetchOverview(force)
    const now = new Date()
    lastRefreshedAt.value = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
  } catch (err: any) {
    // A cold cache triggers a live server probe that can occasionally be slow.
    // Retry once quietly (the background refresh usually warms the cache), and
    // never wipe already-loaded data just because a refresh failed.
    if (!isRetry && !overviewData.value) {
      loading.value = false
      await new Promise((resolve) => setTimeout(resolve, 1200))
      return loadData({ isRetry: true, silent })
    }
    message.error(err?.response?.data?.error || 'Failed to load telemetry data')
  } finally {
    if (!silent) loading.value = false
  }
}

function handleManualRefresh() {
  if (loading.value) return
  triggerHaptic('light')
  loadData({ force: true })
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

onMounted(() => { loadTools();
  loadData()
})

defineExpose({
  loadData,
})
</script>

<template>
  <div class="overview-container">
    <!-- Header -->
    <div class="overview-header">
      <div class="header-titles">
        <div class="breadcrumb-tag desktop-only">
          <PulseOutline class="tag-icon" />
          <span>OVERVIEW</span>
        </div>
        <h1 class="view-title">Dashboard</h1>
      </div>

      <div class="header-btns">
        <NTooltip trigger="hover">
          <template #trigger>
            <button class="btn-secondary" :disabled="loading" @click="handleManualRefresh">
              <span v-if="loading" class="btn-spinner" />
              <RefreshOutline v-else class="btn-icon" />
              <span>Sync</span>
            </button>
          </template>
          Last updated: {{ lastRefreshedAt || 'Just now' }}
        </NTooltip>

        <button class="btn-primary" @click="goToKeys()">
          <AddOutline class="btn-icon" />
          <span>New Key</span>
        </button>
      </div>
    </div>

    <NSpin :show="loading">
      <div v-if="overviewData" class="overview-grid">
        <!-- ROW 1: 4 KPI Cards (Desktop 4-col, Mobile 2x2 grid) -->
        <div class="kpi-row">
          <!-- KPI 1: Active Keys -->
          <div class="kpi-card" @click="goToKeys()">
            <div class="kpi-meta">
              <span class="kpi-label">Active Keys</span>
              <KeyOutline class="kpi-icon emerald" />
            </div>
            <div class="kpi-value font-mono">{{ overviewData.metrics.total_active_keys }}</div>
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
            <div class="kpi-value font-mono">{{ overviewData.metrics.total_customers }}</div>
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
            >
              {{ overviewData.metrics.pending_slips }}
            </div>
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
              {{ overviewData.metrics.today_revenue_ks.toLocaleString() }}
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
            <div class="kpi-value font-mono text-amber">
              {{ (overviewData.metrics.points_circulation || 0).toLocaleString() }}
            </div>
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
              {{ overviewData.metrics.points_est_days_to_starter || 0 }}
              <span class="kpi-unit">days → Starter</span>
            </div>
            <div class="kpi-sub">
              <span>~{{ overviewData.metrics.points_reward_ev || 0 }} pts/claim · {{ overviewData.metrics.points_active_claimers || 0 }} active (48h)</span>
              <ArrowForwardOutline class="sub-arrow" />
            </div>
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
                    <span class="m-val font-mono text-emerald">{{ srv.total_transferred_gb }} GB</span>
                  </div>
                </div>

                <!-- Progress & Action -->
                <div class="node-footer-bar">
                  <div class="progress-wrap">
                    <NProgress
                      type="line"
                      :percentage="Math.min(100, Math.round((srv.total_transferred_gb / 50000) * 100))"
                      :show-indicator="false"
                      status="success"
                      :height="4"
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
          </div>

          <!-- Right: Telemetry Summary & Quick Actions -->
          <div class="side-panel">
            <!-- Cluster Status Card -->
            <div class="panel-card">
              <h3 class="panel-heading">Network Summary</h3>

              <div class="telemetry-items">
                <div class="telemetry-row">
                  <span class="t-label">Network Load</span>
                  <span class="t-val font-mono text-emerald">{{ totalBandwidthGb }} GB</span>
                </div>

                <div class="telemetry-row">
                  <span class="t-label">Average Latency</span>
                  <span class="t-val font-mono">{{ avgPingLatency }} ms</span>
                </div>

                <div class="telemetry-row">
                  <span class="t-label">Active Nodes</span>
                  <span class="t-val font-mono">{{ activeServersCount }} of {{ totalServersCount }}</span>
                </div>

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


            <div class="panel-card insights-card" v-if="overviewData.insights">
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
                  <div class="ins-stat-value font-mono" :class="{ 'text-amber': (insights.support_waiting || 0) > 0 }">
                    {{ insights.support_waiting || 0 }}
                  </div>
                  <span class="ins-stat-sub">{{ (insights.support_waiting || 0) > 0 ? 'needs a reply' : 'all caught up' }}</span>
                </div>

                <div class="ins-stat" :class="{ 'ins-stat-alert': (insights.expiring_7d || []).length > 0 }">
                  <div class="ins-stat-top">
                    <span class="ins-stat-label">Expiring · 7 days</span>
                    <span class="ins-stat-icon amber"><TimeOutline /></span>
                  </div>
                  <div class="ins-stat-value font-mono text-amber">{{ (insights.expiring_7d || []).length }}</div>
                  <span class="ins-stat-sub">keys ending soon</span>
                </div>

                <div class="ins-stat">
                  <div class="ins-stat-top">
                    <span class="ins-stat-label">App Users</span>
                    <span class="ins-stat-icon blue"><PhonePortraitOutline /></span>
                  </div>
                  <div class="ins-stat-value font-mono">{{ totalAppUsers }}</div>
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
                  <span class="ins-warning-val font-mono">{{ fmtKs(w.total_transferred_gb) }} GB</span>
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
                <div v-for="(e, i) in insights.expiring_7d.slice(0, 10)" :key="i" class="ins-exp-row">
                  <span class="ins-exp-dot"></span>
                  <span class="ins-exp-name">{{ e.name || e.chat_id }}</span>
                  <span class="ins-exp-date font-mono">{{ e.expire_date }}</span>
                </div>
                <div v-if="insights.expiring_7d.length > 10" class="ins-more">
                  +{{ insights.expiring_7d.length - 10 }} more this week
                </div>
              </div>
            </div>

            <div class="panel-card tools-panel">
              <h3 class="panel-heading">🛠 Tools</h3>
              <div v-if="profit" class="profit-grid">
                <div><span>Revenue {{ profit.month }}</span><b>{{ profit.revenue_ks.toLocaleString() }} Ks</b></div>
                <div><span>VPS Cost</span><b>{{ profit.total_cost_ks.toLocaleString() }} Ks</b></div>
                <div><span>Profit</span><b class="emerald">{{ profit.profit_ks.toLocaleString() }} Ks</b></div>
              </div>
              <textarea v-model="bcText" class="tool-input" rows="3" placeholder="📢 Broadcast message..."></textarea>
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
              <p v-if="toolMsg" class="tool-msg">{{ toolMsg }}</p>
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
    </NSpin>
  </div>
</template>

<style scoped>
.overview-container {
  max-width: 1200px;
  margin: 0 auto;
  padding: 20px;
}

@media (max-width: 767px) {
  .overview-container {
    padding: 14px 12px 85px 12px;
  }
}

/* Header */
.overview-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-end;
  margin-bottom: 16px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
  padding-bottom: 12px;
}

@media (max-width: 767px) {
  .overview-header {
    align-items: center;
    margin-bottom: 12px;
    padding-bottom: 10px;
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
</style>
