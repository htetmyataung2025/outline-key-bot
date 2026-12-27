<script setup lang="ts">
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import {
  NConfigProvider,
  NMessageProvider,
  NDialogProvider,
  NModal,
  NCard,
  NInput,
  NButton,
  darkTheme,
} from 'naive-ui'
import { KeyOutline, LockClosedOutline, PersonOutline } from '@vicons/ionicons5'
import { themeOverrides } from '@/theme'
import AppHeader from '@/components/layout/AppHeader.vue'
import SideNav from '@/components/layout/SideNav.vue'
import { heLogo } from '@/logo'
import { adminLogin, fetchPendingCount, fetchDataVersion, openVersionStream } from '@/api'
import { initialSyncPromise, resetInitialSync } from '@/composables/initialSync'

const pendingSlipsCount = ref(0)
const expiringTodayCount = ref<number | null>(null)
const collapsed = ref(false)
const menuOpen = ref(false)
const route = useRoute()
// Owner design script: hamburger collapses sidebar on desktop,
// slides it in as a drawer on mobile (<=760px).
function toggleMenu() {
  if (window.innerWidth <= 760) menuOpen.value = !menuOpen.value
  else collapsed.value = !collapsed.value
}
watch(() => route.path, () => { menuOpen.value = false })
const currentViewRef = ref<any>(null)
const showSplash = ref(true)
const splashLeaving = ref(false)
const isAuthenticated = ref(false)

// Entry splash (owner design): the H&E Logo splash is where the initial
// sync happens. It stays up — taking however long the sync needs — and
// only fades once the data is ready, so entering lands straight on the
// figures with no second logo/loading state inside the page.
const sleep = (ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms))
let splashRun = 0
async function runSplash(waitForSync: boolean) {
  const run = ++splashRun
  showSplash.value = true
  splashLeaving.value = false
  const minTime = sleep(1500)
  if (waitForSync) {
    // 12s cap: a hung request must never trap the owner on the splash.
    await Promise.race([initialSyncPromise, sleep(12000)])
  }
  await minTime
  if (run !== splashRun) return
  splashLeaving.value = true
  setTimeout(() => { if (run === splashRun) showSplash.value = false }, 450)
}
function isOverviewRoute() {
  return route.path === '/' || route.path === '/overview'
}

// Auth Modal — Admin ID + password, identical in the browser and the
// Telegram Mini App (the Mini App no longer auto-logs in via initData).
const showLoginModal = ref(false)
const adminId = ref('')
const adminPassword = ref('')
const loginLoading = ref(false)

const loginError = ref('')

function loginErrorMessage(err: any): string {
  const status = err?.response?.status
  if (status === 401) return 'Admin Password မှားနေပါသည်။'
  if (status === 403) {
    const detail = err?.response?.data?.error || ''
    if (detail.includes('not enabled')) {
      return 'Admin login ကို စနစ်တွင် ဖွင့်ထားခြင်း မရှိသေးပါ။ (.env — ADMIN_SECRET_KEY)'
    }
    return 'ဒီ Admin ID ကို ဝင်ရောက်ခွင့် မရှိပါ။'
  }
  if (status === 400) return err?.response?.data?.error || 'Admin ID နှင့် Password နှစ်ခုလုံး ဖြည့်သွင်းပါ။'
  if (status === 429) return 'Login ကြိုးစားမှု များပြားနေပါသည်။ အချိန်အနည်းငယ် စောင့်ဆိုင်းပြီး ထပ်မံ ကြိုးစားပါ။'
  return err?.response?.data?.error || 'ဝင်ရောက်မှု မအောင်မြင်ပါ။ ထပ်မံ ကြိုးစားကြည့်ပါ။'
}

function clearCredentials() {
  localStorage.removeItem('admin_id')
  localStorage.removeItem('admin_token')
}

async function refreshPendingCount() {
  if (!isAuthenticated.value) return
  try {
    // Light badge endpoint only — never the slips list / full overview
    // (Supabase egress while the Control Center stays open).
    const counts = await fetchPendingCount()
    if (typeof counts?.pending_slips === 'number') pendingSlipsCount.value = counts.pending_slips
    if (typeof counts?.expiring_today_count === 'number') expiringTodayCount.value = counts.expiring_today_count
  } catch (e: any) {
    const status = e?.response?.status
    if (status !== 401 && status !== 403) return
    // Session no longer valid (secret rotated / ID removed from admins):
    // back to the login form with the server's reason.
    isAuthenticated.value = false
    clearCredentials()
    resetInitialSync()
    loginError.value = e?.response?.data?.error || ''
    showLoginModal.value = true
  }
}

const globalRefreshing = ref(false)

async function handleGlobalRefresh() {
  if (globalRefreshing.value) return
  globalRefreshing.value = true
  try {
    await Promise.all([
      refreshPendingCount(),
      currentViewRef.value?.loadData?.({ force: true }),
    ])
  } finally {
    globalRefreshing.value = false
  }
}

async function handleLogin() {
  const id = adminId.value.trim()
  const pw = adminPassword.value
  if (!id || !pw) {
    loginError.value = 'Admin ID နှင့် Password နှစ်ခုလုံး ဖြည့်သွင်းပါ။'
    return
  }
  loginLoading.value = true
  loginError.value = ''
  try {
    const loginRes = await adminLogin(id, pw)
    localStorage.setItem('admin_id', id)
    // Store the short-lived session token, never the real password.
    localStorage.setItem('admin_token', loginRes.session_token || pw)
    // Splash back up before the view mounts, so the first sync happens
    // behind the logo and the page appears with data already on it.
    showSplash.value = true
    splashLeaving.value = false
    isAuthenticated.value = true
    showLoginModal.value = false
    runSplash(isOverviewRoute())
    handleGlobalRefresh()
  } catch (err: any) {
    isAuthenticated.value = false
    clearCredentials()
    loginError.value = loginErrorMessage(err)
  } finally {
    loginLoading.value = false
  }
}

function handleLogout() {
  clearCredentials()
  adminId.value = ''
  adminPassword.value = ''
  loginError.value = ''
  isAuthenticated.value = false
  resetInitialSync()
  stopFallbackPoll()
  liveMode.value = 'off'
  showLoginModal.value = true
}

onMounted(() => {
  // Initialize Telegram WebApp SDK if running inside Telegram
  try {
    if (window.Telegram?.WebApp) {
      window.Telegram.WebApp.ready()
      window.Telegram.WebApp.expand()
    }
  } catch (e) {
    // Non-Telegram environment
  }

  // Both entry points (browser + Mini App) require an explicit Admin ID +
  // password login; there is no initData auto-login anymore.
  const hasCredentials = Boolean(localStorage.getItem('admin_token') && localStorage.getItem('admin_id'))
  // Splash covers the initial sync when entering authenticated; without
  // credentials it just plays its minimum time before the login form.
  runSplash(hasCredentials && isOverviewRoute())
  if (!hasCredentials) {
    isAuthenticated.value = false
    showLoginModal.value = true
  } else {
    isAuthenticated.value = true
    refreshPendingCount()
  }

  document.addEventListener('visibilitychange', onVisibilityChange)
  startLiveSync()
})

// ── Live sync: server push (SSE) in dev, version-poll in production ────────
// Dev path (localhost): the Flask server streams every data-version change
// over Server-Sent Events the instant any shared state is written (slip
// arrives via Telegram, approve/reject, key/balance/settings edit).
// Production path: on serverless hosting (Vercel) a held-open stream is
// billed as provisioned memory-hours, so api.ts skips SSE and this poll runs
// instead — a lightweight "did the version move?" request every 30s
// (tunable via VITE_VERSION_POLL_INTERVAL_MS at build time).
const knownVersion = ref<number | null>(null)
const liveMode = ref<'stream' | 'poll' | 'off'>('off')
const VERSION_POLL_INTERVAL_MS = Number(import.meta.env.VITE_VERSION_POLL_INTERVAL_MS) || 30000
let fallbackTimer: ReturnType<typeof setInterval> | null = null
let closeStream: (() => void) | null = null

// Coalesce live-refresh storms: data-version bumps can arrive in bursts
// (slip + notification + wallet writes for one event), and each refresh
// re-downloads the current view. At most one external-change refresh per
// 45 s; bursts collapse into one trailing refresh. Manual refresh and
// tab-return catch-up stay immediate. The overview payload is only
// re-fetched when Overview/Insights is the active view (its loadData);
// other views never trigger an overview reload for the header badges.
const EXTERNAL_REFRESH_MIN_MS = 45000
let lastExternalRefreshAt = 0
let externalRefreshTimer: ReturnType<typeof setTimeout> | null = null

async function applyExternalChange(version: number) {
  knownVersion.value = version
  // Don't fetch for a hidden tab; the visibility handler catches up.
  if (document.hidden) return
  const wait = lastExternalRefreshAt + EXTERNAL_REFRESH_MIN_MS - Date.now()
  if (wait > 0) {
    if (!externalRefreshTimer) {
      externalRefreshTimer = setTimeout(() => {
        externalRefreshTimer = null
        if (!document.hidden && isAuthenticated.value) {
          lastExternalRefreshAt = Date.now()
          refreshPendingCount()
          currentViewRef.value?.loadData?.({ silent: true })
        }
      }, wait)
    }
    return
  }
  lastExternalRefreshAt = Date.now()
  await Promise.all([
    refreshPendingCount(),
    currentViewRef.value?.loadData?.({ silent: true }),
  ])
}

let streamUp = false
let pollFailures = 0

// Single source of truth for the Sync pill / SideNav card. Production has
// no SSE stream (api.ts skips it), so "online" there means the version
// poll is running and succeeding — not merely that a stream exists.
function syncLiveMode() {
  liveMode.value = !isAuthenticated.value ? 'off' : streamUp ? 'stream' : 'poll'
}

async function pollVersion() {
  if (!isAuthenticated.value || document.hidden) return
  try {
    const version = await fetchDataVersion()
    pollFailures = 0
    if (!streamUp) syncLiveMode()
    if (knownVersion.value === null) {
      knownVersion.value = version
      return
    }
    if (version !== knownVersion.value) await applyExternalChange(version)
  } catch {
    // One transient failure keeps the last state; repeated failures mean
    // the backend is really unreachable, so show Offline. The poll keeps
    // running and the next success flips it back to Online.
    // 401 (session dead) is handled in refreshPendingCount.
    pollFailures += 1
    if (pollFailures >= 2 && !streamUp) liveMode.value = 'off'
  }
}

function startFallbackPoll() {
  if (fallbackTimer) return
  fallbackTimer = setInterval(pollVersion, VERSION_POLL_INTERVAL_MS)
}

function stopFallbackPoll() {
  if (fallbackTimer) {
    clearInterval(fallbackTimer)
    fallbackTimer = null
  }
}

function startLiveSync() {
  if (closeStream) return
  closeStream = openVersionStream({
    onState: (up) => {
      streamUp = up
      syncLiveMode()
      if (up) stopFallbackPoll()
      else if (isAuthenticated.value) startFallbackPoll()
    },
    onVersion: (version) => {
      // First event (or reconnect baseline) just primes the counter; a
      // baseline ahead of what we last saw covers writes missed offline.
      if (knownVersion.value === null) {
        knownVersion.value = version
        return
      }
      if (version !== knownVersion.value) applyExternalChange(version)
    },
  })
}

// startLiveSync() runs once on mount, before login when there are no saved
// credentials (e.g. first open of the iOS home-screen shortcut, whose
// storage is separate from Safari). Without this watch, liveMode stayed
// 'off' after logging in — SideNav showed "Sync Offline" while data loaded
// fine, and the version poll never started. Re-derive the mode and start
// polling on every login; stop and show Offline on logout/session loss.
watch(isAuthenticated, (authed) => {
  pollFailures = 0
  syncLiveMode()
  if (authed && !streamUp) {
    startFallbackPoll()
    pollVersion()
  } else if (!authed) {
    stopFallbackPoll()
  }
})

function onVisibilityChange() {
  if (!document.hidden && isAuthenticated.value && currentViewRef.value) {
    // Catch up on anything pushed (or missed) while the tab was hidden.
    refreshPendingCount()
    currentViewRef.value?.loadData?.({ silent: true })
    if (!streamUp) pollVersion()
  }
}

onUnmounted(() => {
  if (externalRefreshTimer) clearTimeout(externalRefreshTimer)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  stopFallbackPoll()
  closeStream?.()
  closeStream = null
})
</script>

<template>
  <NConfigProvider :theme="darkTheme" :theme-overrides="themeOverrides">
    <NMessageProvider>
      <NDialogProvider>
        <div v-if="showSplash" class="he-splash" :class="{ leaving: splashLeaving }">
          <img class="he-splash-logo" :src="heLogo" alt="H&E" />
          <div class="he-splash-title">H &amp; E FEATURE</div>
          <div class="he-splash-sub">Control Center</div>
          <div class="he-splash-bar"><i></i></div>
        </div>
        <div class="app-layout shell" :class="{ collapsed, open: menuOpen }"><div class="blob b1"></div><div class="blob b2"></div><div class="blob b3"></div>
          <AppHeader
            :pending-slips-count="pendingSlipsCount"
            :expiring-today-count="expiringTodayCount"
            :refreshing="globalRefreshing"
            :live-mode="liveMode"
            @refresh="handleGlobalRefresh"
            @logout="handleLogout" @toggle="toggleMenu"
          />

          <div class="backdrop" @click="menuOpen = false"></div>
          <SideNav
            :pending-slips-count="pendingSlipsCount"
            :live-mode="liveMode"
            :open="menuOpen"
            :collapsed="collapsed"
            @toggle="toggleMenu"
            @navigate="menuOpen = false"
            @refresh="handleGlobalRefresh"
            @logout="handleLogout"
          />
          <div class="layout-main">

            <!-- Router View Content Container -->
            <main class="page-content">
              <router-view v-if="isAuthenticated" v-slot="{ Component, route }">
                <Transition name="admin-page" mode="out-in">
                  <component :is="Component" :key="route.path" ref="currentViewRef" />
                </Transition>
              </router-view>
            </main>
          </div>


          <!-- Admin Login Modal (browser + Telegram Mini App) -->
          <NModal v-model:show="showLoginModal" :mask-closable="false" :close-on-esc="false">
            <NCard
              style="width: 90vw; max-width: 420px; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-lg);"
              title="Admin Authentication"
              :bordered="false"
              size="huge"
            >
              <div style="display: flex; flex-direction: column; gap: 16px;">
                <div style="display: flex; align-items: center; gap: 12px;">
                  <div style="width: 44px; height: 44px; border-radius: 10px; background: var(--accent-soft); display: flex; align-items: center; justify-content: center; color: var(--accent);">
                    <LockClosedOutline style="width: 22px; height: 22px;" />
                  </div>
                  <div>
                    <span style="font-size: 14px; font-weight: 600; color: var(--text-1);">Control Center Access</span>
                    <br />
                    <span style="font-size: 12px; color: var(--text-3);">Admin ID နှင့် Password ဖြင့် ဝင်ရောက်ပါ</span>
                  </div>
                </div>

                <div style="display: flex; flex-direction: column; gap: 10px;">
                  <NInput
                    v-model:value="adminId"
                    inputmode="numeric"
                    placeholder="Admin ID (Telegram User ID)"
                    size="large"
                    @keyup.enter="handleLogin"
                  >
                    <template #prefix>
                      <PersonOutline style="width: 16px; height: 16px; color: var(--text-3);" />
                    </template>
                  </NInput>
                  <NInput
                    v-model:value="adminPassword"
                    type="password"
                    show-password-on="click"
                    placeholder="Admin Password"
                    size="large"
                    @keyup.enter="handleLogin"
                  >
                    <template #prefix>
                      <KeyOutline style="width: 16px; height: 16px; color: var(--text-3);" />
                    </template>
                  </NInput>
                  <span style="font-size: 12px; color: var(--text-4);">
                    Admin ID သည် <code>ADMIN_CHAT_IDS</code> ထဲမှ တစ်ခု ဖြစ်ရမည် · Password မှာ <code>ADMIN_SECRET_KEY</code> ဖြစ်သည်
                  </span>
                </div>

                <div v-if="loginError" style="color: var(--danger); font-size: 12px; background: rgba(239, 68, 68, 0.1); padding: 8px 12px; border-radius: 6px; border: 1px solid rgba(239, 68, 68, 0.2);">
                  {{ loginError }}
                </div>

                <NButton
                  type="primary"
                  block
                  size="large"
                  :loading="loginLoading"
                  @click="handleLogin"
                >
                  ဝင်ရောက်မည်
                </NButton>
              </div>
            </NCard>
          </NModal>
        </div>
      </NDialogProvider>
    </NMessageProvider>
  </NConfigProvider>
</template>

<style>
/* Global CSS resets */
* {
  box-sizing: border-box;
}

body {
  margin: 0;
  padding: 0;
  background-color: var(--bg);
  color: var(--text-1);
  font-family: var(--font-sans);
  overflow-x: hidden;
  -webkit-font-smoothing: antialiased;
}

/* Custom scrollbars */
::-webkit-scrollbar {
  width: 6px;
  height: 6px;
}
::-webkit-scrollbar-track {
  background: var(--bg);
}
::-webkit-scrollbar-thumb {
  background: rgba(255, 255, 255, 0.12);
  border-radius: 4px;
}
::-webkit-scrollbar-thumb:hover {
  background: rgba(255, 255, 255, 0.2);
}

.he-splash{position:fixed;inset:0;z-index:9999;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;background:radial-gradient(60% 50% at 50% 38%,rgba(139,92,246,.28),transparent 70%),#070814;transition:opacity .45s ease,transform .45s ease}
.he-splash.leaving{opacity:0;transform:scale(1.04);pointer-events:none}
.he-splash-logo{width:128px;height:auto;animation:heSplashFloat 2.2s ease-in-out infinite;filter:drop-shadow(0 0 26px rgba(139,92,246,.75))}
.he-splash-title{font-size:26px;font-weight:900;letter-spacing:.14em;color:#fff}
.he-splash-sub{font-size:13px;letter-spacing:.3em;text-transform:uppercase;color:#a5b4fc}
.he-splash-bar{width:150px;height:6px;border-radius:99px;overflow:hidden;background:rgba(255,255,255,.12);margin-top:14px}
.he-splash-bar i{display:block;height:100%;width:45%;border-radius:99px;background:linear-gradient(90deg,#8b5cf6,#ec4899,#06b6d4,#10b981);animation:heSplashBar 1.1s ease-in-out infinite alternate}
@keyframes heSplashFloat{50%{transform:translateY(-10px) scale(1.04);filter:drop-shadow(0 0 40px rgba(139,92,246,.95))}}
@keyframes heSplashBar{from{transform:translateX(-60%)}to{transform:translateX(190%)}}
@media (prefers-reduced-motion:reduce){.he-splash-logo,.he-splash-bar i{animation:none}}
</style>

<style scoped>
.shell{position:relative;z-index:1;display:grid;grid-template-columns:250px 1fr;grid-template-rows:calc(62px + env(safe-area-inset-top,0px)) 1fr;min-height:100vh;min-height:100dvh}
.shell.collapsed{grid-template-columns:76px 1fr}
.backdrop{display:none}.app-layout {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
  background-color: var(--bg);
  background-image:
    radial-gradient(at 15% 15%, rgba(16, 185, 129, 0.04) 0px, transparent 45%),
    radial-gradient(at 85% 85%, rgba(14, 165, 233, 0.04) 0px, transparent 45%);
}

.layout-main{min-width:0;padding:0;display:flex;flex:1;min-height:0}

.page-content {
  flex: 1;
  width: 100%;
  padding: 22px;
}

.admin-page-enter-active {
  transition: opacity 0.65s cubic-bezier(0.22, 1.25, 0.36, 1), transform 0.65s cubic-bezier(0.22, 1.25, 0.36, 1);
}
.admin-page-leave-active {
  transition: opacity 0.3s ease, transform 0.3s ease;
}
.admin-page-enter-from {
  opacity: 0;
  transform: translate3d(0, 52px, 0) scale(0.97);
}
.admin-page-leave-to {
  opacity: 0;
  transform: translate3d(0, -18px, 0) scale(0.99);
}

@media (prefers-reduced-motion: reduce) {
  .admin-page-enter-active,
  .admin-page-leave-active {
    transition: opacity 0.1s ease;
  }
  .admin-page-enter-from,
  .admin-page-leave-to {
    transform: none;
  }
}

@media (max-width: 760px) {
  .shell, .shell.collapsed { grid-template-columns: 1fr; grid-template-rows: calc(62px + env(safe-area-inset-top,0px)) 1fr; }
  .backdrop {
    display: block; position: fixed; inset: 0; z-index: 50;
    background: rgba(2,2,12,.55); opacity: 0; pointer-events: none;
    transition: opacity .3s;
  }
  .shell.open .backdrop { opacity: 1; pointer-events: auto; }
  .page-content { padding: 16px; }
}

.desktop-only {
  display: none;
}

.mobile-only {
  display: flex;
}

@media (min-width: 768px) {
  .desktop-only {
    display: flex;
  }
  .mobile-only {
    display: none;
  }
}
</style>
