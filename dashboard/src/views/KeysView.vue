<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import {
  fetchKeys,
  fetchServers,
  createKey,
  extendKey,
  editKey,
  deleteKey,
  moveKey,
  previewBulkMove,
  startBulkMove,
  fetchBulkMoveStatus,
  continueBulkMove,
  cancelBulkMove,
  resumeBulkMove,
  deleteExpiredKeys,
  triggerHaptic,
  triggerHapticNotification,
} from '@/api'
import {
  NCard,
  NInput,
  NSelect,
  NButton,
  NModal,
  NForm,
  NFormItem,
  NInputNumber,
  NSpin,
  NPagination,
  NEmpty,
  NProgress,
  useMessage,
} from 'naive-ui'
import {
  AddOutline,
  SearchOutline,
  CopyOutline,
  CalendarOutline,
  TrashOutline,
  CreateOutline,
  CellularOutline,
  InformationCircleOutline,
  ServerOutline,
  PersonOutline,
} from '@vicons/ionicons5'

const message = useMessage()

const loading = ref(false)
const allKeys = ref<any[]>([])
const totalKeys = ref(0)

const searchQuery = ref('')
const selectedServer = ref<string>('')
const statusFilter = ref<'all' | 'expiring' | 'expired' | 'active'>('expiring')
const page = ref(1)
const pageSize = ref(20)

const statusOptions = [
  { label: 'All Statuses', value: 'all' },
  { label: 'Expiring Soon (≤7 days)', value: 'expiring' },
  { label: 'Expired', value: 'expired' },
  { label: 'Active', value: 'active' },
]

// Expiry dates arrive in mixed formats: the bot writes DD.MM.YY / DD.MM.YYYY,
// while sales/order-history rows carry an ISO YYYY-MM-DD. Try ISO (4-digit year
// first) before the day-first form, otherwise "2026-10-01" is misread as the
// substring "26-10-01" (26 Oct 2001) and a valid key shows as years expired.
function parseExpiry(value?: string): Date | null {
  if (!value) return null
  const s = String(value).trim()
  const iso = s.match(/(\d{4})[./-](\d{1,2})[./-](\d{1,2})/)
  if (iso) {
    const dt = new Date(parseInt(iso[1], 10), parseInt(iso[2], 10) - 1, parseInt(iso[3], 10))
    return isNaN(dt.getTime()) ? null : dt
  }
  const m = s.match(/(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})/)
  if (!m) return null
  let year = parseInt(m[3], 10)
  if (year < 100) year += 2000
  const dt = new Date(year, parseInt(m[2], 10) - 1, parseInt(m[1], 10))
  return isNaN(dt.getTime()) ? null : dt
}

function daysLeft(value?: string): number | null {
  const dt = parseExpiry(value)
  if (!dt) return null
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  return Math.round((dt.getTime() - today.getTime()) / 86400000)
}

function expiryLabel(value?: string): string {
  const d = daysLeft(value)
  if (d === null) return 'No expiry'
  if (d < 0) return `Expired ${Math.abs(d)}d ago`
  if (d === 0) return 'Expires today'
  if (d === 1) return '1 day left'
  return `${d} days left`
}

function expiryClass(value?: string): string {
  const d = daysLeft(value)
  if (d === null) return 'muted'
  if (d < 0) return 'expired'
  if (d === 0) return 'today'
  if (d <= 7) return 'expiring'
  return 'active'
}

// ── Data usage (quota vs. consumed) ─────────────────────────────────
// Backend stores both limit_bytes and bytes_used as decimal bytes (GB = 1000³),
// matching the rest of the app; format to match.
function formatData(bytes?: number | null): string {
  if (bytes === null || bytes === undefined) return '—'
  const gb = bytes / 1000 ** 3
  if (gb >= 1) return `${gb.toFixed(gb >= 100 ? 0 : 1)} GB`
  const mb = bytes / 1000 ** 2
  if (mb >= 1) return `${mb.toFixed(mb >= 10 ? 0 : 1)} MB`
  return `${(bytes / 1000).toFixed(0)} KB`
}

function hasQuota(k: any): boolean {
  return !!k.limit_bytes && Number(k.limit_bytes) > 0
}

function usagePercent(k: any): number {
  if (!hasQuota(k) || k.bytes_used === null || k.bytes_used === undefined) return 0
  return Math.min(100, Math.round((k.bytes_used / k.limit_bytes) * 100))
}

// Colour thresholds mirror the expiry pills: green healthy, amber ≥70 %, red ≥90 %.
function usageColor(k: any): string {
  const p = usagePercent(k)
  if (p >= 90) return '#ef4444'
  if (p >= 70) return '#f59e0b'
  return '#10b981'
}

function usageClass(k: any): string {
  if (!hasQuota(k) || k.bytes_used === null || k.bytes_used === undefined) return 'muted'
  const p = usagePercent(k)
  if (p >= 90) return 'danger'
  if (p >= 70) return 'warn'
  return 'ok'
}

function leftGb(k:any):number|null{if(!hasQuota(k)||k.bytes_used==null)return null;return Math.max(0,(Number(k.limit_bytes)-Number(k.bytes_used))/1000**3)}
function isLowGb(k:any):boolean{const l=leftGb(k);return l!==null&&(l<=5||usagePercent(k)>=90)}
function ringDash(k:any):string{const c=2*Math.PI*15;return `${usagePercent(k)/100*c} ${c}`}
function usageText(k: any): string {
  const limit = formatData(k.limit_bytes)
  if (k.bytes_used === null || k.bytes_used === undefined) return `— / ${limit}`
  return `${formatData(k.bytes_used)} / ${limit} · ${usagePercent(k)}%`
}

// ── Key detail modal (circular usage gauge) ─────────────────────────
const showDetailModal = ref(false)
const detailKey = ref<any>(null)

function openDetail(k: any) {
  triggerHaptic('light')
  detailKey.value = k
  showDetailModal.value = true
}

// Remaining data (quota − used) for the modal caption; null when unknown/unlimited.
function remainingData(k: any): string | null {
  if (!hasQuota(k) || k.bytes_used === null || k.bytes_used === undefined) return null
  const left = Math.max(0, Number(k.limit_bytes) - Number(k.bytes_used))
  return formatData(left)
}

const expiringSoonCount = computed(
  () => allKeys.value.filter((k) => { const d = daysLeft(k.expire_date); return d !== null && d >= 0 && d <= 7 }).length,
)

const filteredKeys = computed(() => {
  let list = allKeys.value
  if (selectedServer.value) {
    list = list.filter((k) => String(k.server) === String(selectedServer.value))
  }
  const q = searchQuery.value.trim().toLowerCase()
  if (q) {
    list = list.filter(
      (k) =>
        String(k.name || '').toLowerCase().includes(q) ||
        String(k.chat_id || '').toLowerCase().includes(q) ||
        String(k.key_id || '').toLowerCase().includes(q),
    )
  }
  if (statusFilter.value !== 'all') {
    list = list.filter((k) => {
      const d = daysLeft(k.expire_date)
      if (statusFilter.value === 'expired') return d !== null && d < 0
      if (statusFilter.value === 'expiring') return d !== null && d >= 0 && d <= 7
      return d === null || d > 7
    })
  }
  return [...list].sort((a, b) => {
    const da = daysLeft(a.expire_date)
    const db = daysLeft(b.expire_date)
    if (da === null && db === null) return 0
    if (da === null) return 1
    if (db === null) return -1
    return da - db
  })
})

const filteredCount = computed(() => filteredKeys.value.length)

const pagedKeys = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredKeys.value.slice(start, start + pageSize.value)
})

const rangeStart = computed(() => (filteredCount.value === 0 ? 0 : (page.value - 1) * pageSize.value + 1))
const rangeEnd = computed(() => Math.min(page.value * pageSize.value, filteredCount.value))

// Any filter or page-size change returns to the first page.
watch([searchQuery, selectedServer, statusFilter, pageSize], () => {
  page.value = 1
})

// Create modal
const showCreateModal = ref(false)
const createLoading = ref(false)
const createForm = ref({
  server_id: '1',
  name: '',
  data_limit_gb: 50,
  valid_days: 30,
  assign_to_user_id: '',
})

// Server dropdowns are driven by the backend's configured server list
// (Settings / .env) — never a hardcoded set, so unconfigured servers
// (e.g. a deleted "Server 3") cannot appear as filter or target options.
const configuredServers = ref<{ id: number | string; name: string }[]>([])

const serverOptions = computed(() => [
  { label: 'All Servers', value: '' },
  ...configuredServers.value.map((s) => ({ label: s.name, value: String(s.id) })),
])

const provisionServerOptions = computed(() =>
  configuredServers.value.map((s) => ({ label: s.name, value: String(s.id) })),
)

async function loadServers() {
  try {
    const res = await fetchServers()
    configuredServers.value = res.servers || []
  } catch {
    configuredServers.value = []
  }
  // Keep the current selections valid if the configured set changed.
  if (!configuredServers.value.some((s) => String(s.id) === String(selectedServer.value))) {
    selectedServer.value = ''
  }
  if (!configuredServers.value.some((s) => String(s.id) === createForm.value.server_id)) {
    createForm.value.server_id = configuredServers.value[0]
      ? String(configuredServers.value[0].id)
      : '1'
  }
}


async function loadKeys(opts?: { silent?: boolean }) {
  // Silent mode = background refresh on a pushed change: update data in
  // place without the NSpin overlay, so the list never dims or flickers.
  const silent = opts?.silent ?? false
  if (!silent) loading.value = true
  try {
    // Fetch the full set once; search, server, status filtering and pagination
    // are all handled client-side for instant response (no per-keystroke round trip).
    const res = await fetchKeys({ page_size: 1000 })
    allKeys.value = res.items || []
    totalKeys.value = res.total || allKeys.value.length
  } catch (err: any) {
    message.error(err?.response?.data?.error || 'Failed to load access keys')
  } finally {
    if (!silent) loading.value = false
  }
}

async function handleExtend(row: any): Promise<boolean> {
  triggerHaptic('medium')
  try {
    const res = await extendKey(row.server, row.key_id, 30, extendAddGb.value)
    if (res.success) {
      triggerHapticNotification('success')
      if (res.data_topup?.applied) {
        message.success(`Extended to ${res.new_expire_date} · new data cap ${formatData(res.data_topup.new_limit_bytes)}`)
      } else if (extendAddGb.value > 0) {
        message.warning(`Extended to ${res.new_expire_date}, but the data top-up failed: ${res.data_topup?.error || 'unknown error'}`)
      } else {
        message.success(`Extended key ${row.key_id} to ${res.new_expire_date}`)
      }
      await loadKeys()
      return true
    }
    return false
  } catch (err: any) {
    triggerHapticNotification('error')
    message.error(err?.response?.data?.error || 'Failed to extend key')
    return false
  }
}


// ── Free key edit (owner 2026-12-23): display name / Telegram ID,
// expiry date / ±days and total GB / ±GB / unlimited, per key. The
// modal previews the exact end state before saving; the backend
// re-probes the live Outline key and fails closed when the server
// cannot be read. Changing the TG ID changes the key's owner.
type EditExpiryMode = 'keep' | 'date' | 'add_days'
type EditDataMode = 'keep' | 'total_gb' | 'add_gb' | 'unlimited'
const editOpen = ref(false)
const editTarget = ref<any>(null)
const editBusy = ref(false)
const editName = ref('')
const editChatId = ref('')
const editExpiryMode = ref<EditExpiryMode>('keep')
const editDataMode = ref<EditDataMode>('keep')
const editAddDays = ref<number | null>(30)
const editDate = ref('')
const editAddGb = ref<number | null>(25)
const editTotalGb = ref<number | null>(null)

// Canonical key name is "Name (chat_id) DD.MM.YYYY" — the modal edits
// the display name and TG ID separately, so split them back out
// (counter (2), [GW] and 👑 markers are preserved by the backend).
function parseKeyIdentity(row: any): { base: string; chatId: string } {
  let text = String(row?.name || '')
  const chatMatch = text.match(/\(\s*(\d{8,12})\s*\)/)
  text = text
    .replace(/\d{1,2}\.\d{1,2}\.\d{2,4}\s*$/, '')
    .replace(/\(\s*\d{1,3}\s*\)\s*$/, '')
    .replace(/\[gw\]/gi, '')
    .replace(/\(\s*\d{8,12}\s*\)/, '')
    .replace(/👑/g, '')
    .replace(/\s{2,}/g, ' ')
    .trim()
  return {
    base: text || String(row?.label || '').replace(/👑|\[gw\]/gi, '').trim(),
    chatId: String(row?.chat_id || chatMatch?.[1] || ''),
  }
}

function toDateInputValue(dt: Date): string {
  const p = (n: number) => String(n).padStart(2, '0')
  return `${dt.getFullYear()}-${p(dt.getMonth() + 1)}-${p(dt.getDate())}`
}

function openEdit(row: any) {
  triggerHaptic('light')
  editTarget.value = row
  const identity = parseKeyIdentity(row)
  editName.value = identity.base
  editChatId.value = identity.chatId
  editExpiryMode.value = 'keep'
  editDataMode.value = 'keep'
  editAddDays.value = 30
  const current = parseExpiry(row.expire_date)
  editDate.value = toDateInputValue(current || new Date())
  editAddGb.value = 25
  editTotalGb.value = hasQuota(row)
    ? Math.round((Number(row.limit_bytes) / 1000 ** 3) * 100) / 100
    : 100
  editOpen.value = true
}

function closeEdit() {
  if (editBusy.value) return
  editOpen.value = false
}

const editNewExpiry = computed<Date | null>(() => {
  if (editExpiryMode.value === 'date') {
    const m = editDate.value.match(/^(\d{4})-(\d{2})-(\d{2})$/)
    if (!m) return null
    const dt = new Date(+m[1], +m[2] - 1, +m[3])
    return isNaN(dt.getTime()) ? null : dt
  }
  if (editExpiryMode.value === 'add_days') {
    if (!editAddDays.value) return null
    const base = parseExpiry(editTarget.value?.expire_date) || new Date()
    return new Date(base.getTime() + editAddDays.value * 86400000)
  }
  return parseExpiry(editTarget.value?.expire_date)
})

const editNewLimitBytes = computed<number | null | undefined>(() => {
  // undefined = invalid/incomplete input, null = unlimited
  const row = editTarget.value
  if (!row) return undefined
  if (editDataMode.value === 'keep') return row.limit_bytes ?? null
  if (editDataMode.value === 'unlimited') return null
  if (editDataMode.value === 'total_gb') {
    return editTotalGb.value && editTotalGb.value > 0
      ? Math.round(editTotalGb.value * 1000 ** 3)
      : undefined
  }
  // add_gb: leftover carries over (max(old, used) + add), like backend.
  if (!editAddGb.value || !hasQuota(row)) return undefined
  const addBytes = Math.round(editAddGb.value * 1000 ** 3)
  const next = addBytes > 0
    ? Math.max(Number(row.limit_bytes), Number(row.bytes_used || 0)) + addBytes
    : Number(row.limit_bytes) + addBytes
  return next > 0 ? next : undefined
})

const editIdentity = computed(() => {
  const row = editTarget.value
  if (!row) return { changed: false, valid: true, ownerChanged: false }
  const current = parseKeyIdentity(row)
  const name = editName.value.trim()
  const chatId = editChatId.value.trim()
  const nameValid = name.length > 0 && name.length <= 100 &&
    !/\(\s*\d{8,12}\s*\)/.test(name) &&
    !/\d{1,2}\.\d{1,2}\.\d{2,4}\s*$/.test(name) &&
    !/\(\s*\d{1,3}\s*\)\s*$/.test(name)
  const chatValid = chatId === '' || /^[1-9]\d{4,14}$/.test(chatId)
  return {
    changed: name !== current.base || chatId !== current.chatId,
    valid: nameValid && chatValid,
    ownerChanged: chatId !== current.chatId,
    current,
    name,
    chatId,
  }
})

const editPreview = computed(() => {
  const row = editTarget.value
  if (!row) return ''
  const parts: string[] = []
  const identity = editIdentity.value
  if (identity.changed) {
    if (!identity.valid) return 'နာမည် / TG ID မှန်အောင် ထည့်ပါ (TG ID က ဂဏန်းပဲ)'
    const expiryText = editNewExpiry.value
      ? ` ${String(editNewExpiry.value.getDate()).padStart(2, '0')}.${String(editNewExpiry.value.getMonth() + 1).padStart(2, '0')}.${editNewExpiry.value.getFullYear()}`
      : ''
    parts.push(`👤 ${identity.name}${identity.chatId ? ` (${identity.chatId})` : ''}${expiryText}`)
    if (identity.ownerChanged) {
      parts.push(identity.chatId
        ? `⚠️ ပိုင်ရှင် ပြောင်းမယ် — TG ID ${identity.current?.chatId || '—'} → ${identity.chatId} (History/Renew က ပိုင်ရှင်အသစ်ဆီ ရောက်မယ်)`
        : '⚠️ ပိုင်ရှင် ဖြုတ်မယ် — ဒီ key က ဘယ်သူ့ဟာမှ မဟုတ်တော့ပါ')
    }
  }
  if (editExpiryMode.value !== 'keep') {
    const dt = editNewExpiry.value
    if (!dt) return 'သက်တမ်းရက် မှန်အောင် ထည့်ပါ'
    const p = (n: number) => String(n).padStart(2, '0')
    const left = Math.round((dt.getTime() - new Date().setHours(0, 0, 0, 0)) / 86400000)
    parts.push(`📅 သက်တမ်း ${p(dt.getDate())}.${p(dt.getMonth() + 1)}.${dt.getFullYear()}` +
      (left < 0 ? ` (ကုန်ပြီးသား ${Math.abs(left)} ရက်!)` : left === 0 ? ' (ဒီနေ့ကုန်မယ်)' : ` (${left} ရက်ကျန်)`))
  }
  if (editDataMode.value !== 'keep') {
    const limit = editNewLimitBytes.value
    if (limit === undefined) return 'GB ပမာဏ မှန်အောင် ထည့်ပါ'
    if (limit === null) {
      parts.push('♾️ Data Unlimited ဖြစ်မယ်')
    } else {
      const used = row.bytes_used
      const remaining = used === null || used === undefined
        ? ''
        : limit < used
          ? ' · ⚠️ သုံးပြီးသားထက် နည်းနေလို့ Data ပြည့်နေမယ်'
          : ` · ကျန် ${formatData(limit - used)}`
      parts.push(`📊 စုစုပေါင်း ${formatData(limit)}${remaining}`)
    }
  }
  return parts.join('\n')
})

const editValid = computed(() => {
  const identity = editIdentity.value
  if (!identity.valid) return false
  if (!identity.changed && editExpiryMode.value === 'keep' && editDataMode.value === 'keep') return false
  if (editExpiryMode.value !== 'keep' && !editNewExpiry.value) return false
  if (editDataMode.value !== 'keep' && editNewLimitBytes.value === undefined) return false
  return true
})

async function runEdit() {
  const row = editTarget.value
  if (!row || editBusy.value || !editValid.value) return
  editBusy.value = true
  triggerHaptic('medium')
  try {
    const identity = editIdentity.value
    const res = await editKey(row.server, row.key_id, {
      name: identity.changed ? identity.name : undefined,
      chat_id: identity.changed ? identity.chatId : undefined,
      expiry_mode: editExpiryMode.value,
      expiry_date: editExpiryMode.value === 'date' ? editDate.value : undefined,
      add_days: editExpiryMode.value === 'add_days' ? editAddDays.value ?? undefined : undefined,
      data_mode: editDataMode.value,
      total_gb: editDataMode.value === 'total_gb' ? editTotalGb.value ?? undefined : undefined,
      add_gb: editDataMode.value === 'add_gb' ? editAddGb.value ?? undefined : undefined,
    })
    if (res.success) {
      triggerHapticNotification('success')
      const limitText = res.new_limit_bytes === null || res.new_limit_bytes === undefined
        ? '∞ Unlimited'
        : formatData(res.new_limit_bytes)
      message.success(`ပြင်ပြီးပါပြီ — ${res.new_name || ''} · သက်တမ်း ${res.new_expire_date || '—'} · Data ${limitText}`)
      if (res.warnings?.length) message.warning(res.warnings.join(' '))
      editOpen.value = false
      editTarget.value = null
      await loadKeys()
    } else {
      message.error(res.message || res.error || 'Key ပြင်မရပါ')
    }
  } catch (err: any) {
    triggerHapticNotification('error')
    message.error(err?.response?.data?.message || err?.response?.data?.error || 'Key ပြင်မရပါ')
  } finally {
    editBusy.value = false
  }
}

function copyKeyUrl(url: string) {
  triggerHaptic('light')
  navigator.clipboard.writeText(url)
  message.info('Key access URL copied to clipboard!')
}

async function handleMove(row: any) {
  const target = prompt('Move to server ID (1=SG, 3=JP, 4=US, 5=Thai):')
  if (!target) return
  try { const r = await moveKey({server_id: row.server, key_id: row.key_id, target_server_id: target}); message.success('Moved — new key: ' + r.new_key) } catch(e:any){ message.error(e?.response?.data?.error || 'Move failed') }
}
// ── Bulk move: every key on a source server -> target server ────────
// Dry-run preview first, explicit confirm, then the dashboard drives
// the resumable backend job chunk by chunk (like broadcast) with live
// progress; cancel stops between keys, resume continues the rest.
const showBulkModal = ref(false)
const bulkSrc = ref('')
const bulkDst = ref('')
const bulkPreview = ref<any>(null)
const bulkJob = ref<any>(null)
const bulkBusy = ref(false)
const bulkDriving = ref(false)

const bulkTargetOptions = computed(() =>
  provisionServerOptions.value.filter((o) => o.value !== bulkSrc.value),
)
const bulkEtaText = computed(() => {
  const eta = bulkJob.value?.eta_s
  if (eta === null || eta === undefined) return ''
  if (eta <= 0) return 'ပြီးခါနီးပြီ'
  const m = Math.floor(eta / 60)
  const sec = eta % 60
  return m > 0 ? `ကျန်ချိန် ≈ ${m} မိနစ် ${sec} စက္ကန့်` : `ကျန်ချိန် ≈ ${sec} စက္ကန့်`
})

function bulkError(e: any, fallback: string) {
  message.error(e?.response?.data?.message || e?.response?.data?.error || fallback)
}

async function openBulkModal() {
  showBulkModal.value = true
  bulkPreview.value = null
  if (!bulkSrc.value && configuredServers.value.length) {
    bulkSrc.value = String(configuredServers.value[0].id)
  }
  try {
    const st = await fetchBulkMoveStatus()
    if (st && st.status && st.status !== 'idle') {
      bulkJob.value = st
      if (st.status === 'running') driveBulkMove()
    }
  } catch { /* status is best-effort on open */ }
}

async function runBulkPreview() {
  if (!bulkSrc.value || !bulkDst.value) return
  bulkBusy.value = true
  try {
    bulkPreview.value = await previewBulkMove({
      server_id: bulkSrc.value, target_server_id: bulkDst.value,
    })
  } catch (e: any) {
    bulkPreview.value = null
    bulkError(e, 'Preview failed')
  } finally {
    bulkBusy.value = false
  }
}

async function driveBulkMove() {
  if (bulkDriving.value) return
  bulkDriving.value = true
  try {
    while (bulkJob.value?.status === 'running') {
      const st = await continueBulkMove()
      bulkJob.value = st
      if (st.busy) {
        // Another tab/request is advancing it — just poll progress.
        await new Promise((r) => setTimeout(r, 3000))
        bulkJob.value = await fetchBulkMoveStatus()
      }
    }
    if (bulkJob.value?.status === 'done') {
      message.success(
        `Bulk move ပြီးပါပြီ — ပြောင်းပြီး ${bulkJob.value.moved}/${bulkJob.value.total}` +
        (bulkJob.value.failed ? ` · မအောင်မြင် ${bulkJob.value.failed}` : ''))
      loadKeys({ silent: true })
    }
  } catch (e: any) {
    bulkError(e, 'Bulk move ဆက်လုပ်မရပါ — Resume နှိပ်ပြီး ပြန်စပါ')
  } finally {
    bulkDriving.value = false
  }
}

async function confirmBulkMove() {
  bulkBusy.value = true
  try {
    bulkJob.value = await startBulkMove({
      server_id: bulkSrc.value, target_server_id: bulkDst.value,
    })
    bulkPreview.value = null
    driveBulkMove()
  } catch (e: any) {
    if (e?.response?.status === 409 && e.response.data) {
      bulkJob.value = e.response.data
      message.warning('Bulk move တစ်ခု လုပ်နေဆဲပါ')
      driveBulkMove()
    } else {
      bulkError(e, 'Bulk move စမရပါ')
    }
  } finally {
    bulkBusy.value = false
  }
}

async function cancelBulk() {
  try {
    bulkJob.value = await cancelBulkMove()
    message.warning('Bulk move ရပ်လိုက်ပါပြီ — ပြောင်းပြီးသား key တွေ အတိုင်းပဲ ရှိမယ်')
  } catch (e: any) {
    bulkError(e, 'Cancel failed')
  }
}

async function resumeBulk() {
  bulkBusy.value = true
  try {
    bulkJob.value = await resumeBulkMove()
    driveBulkMove()
  } catch (e: any) {
    bulkError(e, 'Resume failed')
  } finally {
    bulkBusy.value = false
  }
}

async function handleDelete(row: any): Promise<boolean> {
  triggerHaptic('medium')
  try {
    const res = await deleteKey(row.server, row.key_id)
    if (res.success) {
      triggerHapticNotification('success')
      message.success(`Deleted key ${row.name || row.key_id}`)
      await loadKeys()
      return true
    }
    return false
  } catch (err: any) {
    triggerHapticNotification('error')
    message.error(err?.response?.data?.error || 'Failed to delete key')
    return false
  }
}

async function handleDeleteExpired(): Promise<boolean> {
  triggerHaptic('medium')
  try {
    const res = await deleteExpiredKeys()
    if (res.success) {
      triggerHapticNotification('success')
      const failedNote = res.failed?.length ? ` · ${res.failed.length} could not be deleted` : ''
      const registryNote = res.registry_only ? ` · ${res.registry_only} registry-only (server unreachable)` : ''
      message.success(`Deleted ${res.deleted} expired key${res.deleted === 1 ? '' : 's'}${registryNote}${failedNote}`)
      await loadKeys()
      return true
    }
    return false
  } catch (err: any) {
    triggerHapticNotification('error')
    message.error(err?.response?.data?.error || 'Failed to delete expired keys')
    return false
  }
}

// ── Confirm dialog (replaces the cramped anchored NPopconfirm) ──────
type ConfirmAction = 'extend' | 'delete' | 'delete-expired'
const confirmOpen = ref(false)
const confirmAction = ref<ConfirmAction>('extend')
const confirmTarget = ref<any>(null)
const confirmBusy = ref(false)
const extendAddGb = ref(0)
const TOPUP_PRESETS = [25, 50, 100, 200, 500, 1000]

// Decimal units app-wide (GB = 1000³): 1000 GB renders as "+1 TB".
function topupChipLabel(gb: number): string {
  return gb >= 1000 ? `+${gb / 1000} TB` : `+${gb} GB`
}

function openConfirm(action: ConfirmAction, row: any) {
  triggerHaptic('light')
  confirmAction.value = action
  confirmTarget.value = row
  extendAddGb.value = 0
  confirmOpen.value = true
}

function closeConfirm() {
  if (confirmBusy.value) return
  confirmOpen.value = false
}

async function runConfirm() {
  if (confirmBusy.value) return
  if (confirmAction.value !== 'delete-expired' && !confirmTarget.value) return
  confirmBusy.value = true
  try {
    const ok = confirmAction.value === 'extend'
      ? await handleExtend(confirmTarget.value)
      : confirmAction.value === 'delete'
        ? await handleDelete(confirmTarget.value)
        : await handleDeleteExpired()
    if (ok) {
      confirmOpen.value = false
      confirmTarget.value = null
    }
  } finally {
    confirmBusy.value = false
  }
}

const confirmTitle = computed(() =>
  confirmAction.value === 'extend'
    ? 'Extend Access Key'
    : confirmAction.value === 'delete'
      ? 'Delete Access Key'
      : 'Delete All Expired Keys')
const confirmVerb = computed(() =>
  confirmAction.value === 'extend'
    ? (extendAddGb.value > 0 ? `Extend +30 Days · ${topupChipLabel(extendAddGb.value)}` : 'Extend +30 Days')
    : confirmAction.value === 'delete'
      ? 'Delete Permanently'
      : 'Delete All Permanently')

// Outline's cap is lifetime and usage never resets, so the backend raises the
// limit to (used + add_gb): the fresh allowance is what the user gets on top.
const topupPreview = computed(() => {
  const gb = extendAddGb.value
  if (!(gb > 0)) return ''
  const used = confirmTarget.value?.bytes_used
  const fresh = `${topupChipLabel(gb)} fresh data (used bytes are not counted against it)`
  return used === null || used === undefined
    ? fresh
    : `New cap ≈ ${formatData(Number(used) + gb * 1000 ** 3)} · ${fresh}`
})

const newExpiryText = computed(() => {
  const dt = parseExpiry(confirmTarget.value?.expire_date)
  if (!dt) return ''
  const nd = new Date(dt.getTime() + 30 * 86400000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(nd.getDate())}.${p(nd.getMonth() + 1)}.${nd.getFullYear()}`
})

async function handleCreateKey() {
  if (!createForm.value.name) {
    message.warning('Key name is required')
    return
  }
  createLoading.value = true
  try {
    const res = await createKey({
      server_id: createForm.value.server_id,
      name: createForm.value.name,
      data_limit_gb: createForm.value.data_limit_gb,
      valid_days: createForm.value.valid_days,
      assign_to_user_id: createForm.value.assign_to_user_id || undefined,
    })
    if (res.success) {
      triggerHapticNotification('success')
      message.success('New Outline key successfully provisioned!')
      showCreateModal.value = false
      createForm.value.name = ''
      await loadKeys()
    }
  } catch (err: any) {
    triggerHapticNotification('error')
    message.error(err?.response?.data?.error || 'Failed to create key')
  } finally {
    createLoading.value = false
  }
}

onMounted(async () => {
  loadKeys()
  loadServers()
  // A bulk move left running (tab closed mid-job) resumes driving here.
  try {
    const st = await fetchBulkMoveStatus()
    if (st?.status === 'running') {
      bulkJob.value = st
      message.info(`Bulk move လုပ်နေဆဲ — ${st.moved}/${st.total} ပြောင်းပြီး`)
      driveBulkMove()
    }
  } catch { /* best-effort */ }
})

defineExpose({
  loadData: loadKeys,
})
</script>

<template>
  <div class="keys-view">
    <div class="view-header">
      <div>
        <h1 class="page-title">Outline Access Keys</h1>
        <p class="page-subtitle">Manage, extend, and provision VPN credentials across servers</p>
      </div>
      <div class="header-actions">
        <NButton class="sweep-btn" type="error" secondary size="medium" @click="openConfirm('delete-expired', null)">
          <template #icon>
            <TrashOutline />
          </template>
          Delete Expired
        </NButton>
        <NButton class="bulk-btn" secondary size="medium" @click="openBulkModal">
          🔀 Bulk Move
        </NButton>
        <NButton class="provision-btn" type="primary" size="medium" @click="showCreateModal = true">
          <template #icon>
            <AddOutline />
          </template>
          Provision Key
        </NButton>
      </div>
    </div>

    <!-- Filters Bar -->
    <NCard class="filter-card">
      <div class="filters-row">
        <NInput
          v-model:value="searchQuery"
          placeholder="Search by key name, chat ID, key ID..."
          clearable
          class="search-input"
        >
          <template #prefix>
            <SearchOutline />
          </template>
        </NInput>

        <NSelect
          v-model:value="statusFilter"
          :options="statusOptions"
          class="status-select"
        />

        <NSelect
          v-model:value="selectedServer"
          :options="serverOptions"
          placeholder="Filter by Server"
          class="server-select"
        />
      </div>

      <div class="filter-summary">
        <span>{{ totalKeys }} total keys</span>
        <span v-if="expiringSoonCount > 0" class="summary-warn">
          {{ expiringSoonCount }} expiring within 7 days
        </span>
        <span v-if="filteredCount !== totalKeys" class="summary-muted">
          {{ filteredCount }} match current filters
        </span>
      </div>
    </NCard>

    <!-- Keys List / Table -->
    <NSpin :show="loading">
      <div v-if="pagedKeys.length > 0" class="keys-list-wrap">
        <div v-for="k in pagedKeys" :key="`${k.server}_${k.key_id}`" class="key-card">
          <div class="key-main">
            <div class="key-identity">
              <button class="key-name key-name-btn" @click="openDetail(k)" title="View key details">
                <span class="key-name-text">{{ k.label || k.name }}</span>
                <InformationCircleOutline class="key-info-icon" />
              </button>
              <span class="expiry-pill" :class="expiryClass(k.expire_date)">
                {{ expiryLabel(k.expire_date) }}
              </span>
            </div>

            <div class="key-meta">
              <span class="meta-server">Server {{ k.server }}</span>
              <span class="meta-sep">·</span>
              <span class="font-mono">ID {{ k.key_id }}</span>
              <template v-if="k.chat_id">
                <span class="meta-sep">·</span>
                <span class="font-mono">UID {{ k.chat_id }}</span>
              </template>
            </div>

            <div class="key-expiry">
              <CalendarOutline class="cal-icon" />
              <span class="expiry-label">Expires</span>
              <span class="expiry-val font-mono" :class="{ 'expiry-today': daysLeft(k.expire_date) === 0 }">{{ k.expire_date || 'N/A' }}</span>
            </div>

            <div
              v-if="hasQuota(k)"
              class="key-usage"
              title="Lifetime data transferred on this key (does not reset when extended)"
            >
              <CellularOutline class="usage-icon" />
              <NProgress
                class="usage-bar" :class="{'usage-danger-pulse': usagePercent(k)>=90}"
                type="line"
                :percentage="usagePercent(k)"
                :show-indicator="false"
                :height="6"
                :border-radius="3"
                :color="usageColor(k)"
                rail-color="rgba(255, 255, 255, 0.06)"
              />
              <svg class="usage-ring" width="34" height="34" viewBox="0 0 38 38"><defs><linearGradient :id="'rg'+k.server+'-'+k.key_id" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="#8b5cf6"/><stop offset="55%" :stop-color="usageColor(k)"/><stop offset="100%" stop-color="#22d3ee"/><animateTransform attributeName="gradientTransform" type="rotate" from="0 0.5 0.5" to="360 0.5 0.5" dur="3.5s" repeatCount="indefinite"/></linearGradient></defs><circle cx="19" cy="19" r="15" fill="none" stroke="rgba(255,255,255,.08)" stroke-width="4"/><circle class="usage-ring-arc" cx="19" cy="19" r="15" fill="none" :stroke="'url(#rg'+k.server+'-'+k.key_id+')'" stroke-width="4" stroke-linecap="round" :stroke-dasharray="ringDash(k)" transform="rotate(-90 19 19)"/><text x="19" y="22.5" text-anchor="middle" font-size="8.5" font-weight="700" fill="#fff">{{ usagePercent(k) }}%</text></svg>
              <span class="usage-text font-mono" :class="usageClass(k)">
                <span class="usage-line">{{ usageText(k) }}</span>
                <span v-if="leftGb(k)!==null" class="usage-left">Left {{ leftGb(k)!.toFixed(1) }} GB</span>
              </span>
              <span v-if="usagePercent(k)>=100" class="low-gb-badge gb-empty-badge">⛔ GB ကုန်ပြီ</span><span v-else-if="isLowGb(k)" class="low-gb-badge">⚠️ GB ကုန်ခါနီး</span>
            </div>
            <div v-else class="key-usage key-usage--unlimited">
              <CellularOutline class="usage-icon" />
              <span class="usage-unlimited">Unlimited data</span>
              <span
                v-if="k.bytes_used !== null && k.bytes_used !== undefined"
                class="usage-text font-mono muted"
              >
                {{ formatData(k.bytes_used) }} used
              </span>
            </div>
          </div>

          <div class="key-actions">
            <NButton
              v-if="k.access_url"
              class="action-copy"
              size="small"
              secondary
              aria-label="Copy access link"
              @click="copyKeyUrl(k.access_url)"
            >
              <template #icon>
                <CopyOutline />
              </template>
              <span class="btn-text">Copy Link</span>
            </NButton>

            <NButton
              class="action-extend"
              size="small"
              type="primary"
              secondary
              @click="openConfirm('extend', k)"
            >
              +30 Days Extend
            </NButton>

            <NButton
              class="action-edit"
              size="small"
              secondary
              @click="openEdit(k)"
            >
              <template #icon>
                <CreateOutline />
              </template>
              Edit
            </NButton>

            <NButton class="action-move" size="small" secondary @click="handleMove(k)">Move</NButton>
            <NButton
              class="action-delete"
              size="small"
              type="error"
              secondary
              aria-label="Delete key"
              @click="openConfirm('delete', k)"
            >
              <template #icon>
                <TrashOutline />
              </template>
              <span class="btn-text">Delete</span>
            </NButton>
          </div>
        </div>
      </div>

      <!-- Pagination -->
      <div v-if="filteredCount > 0" class="pagination-bar">
        <span class="result-count">
          Showing {{ rangeStart }}–{{ rangeEnd }} of {{ filteredCount }}
        </span>
        <NPagination
          v-model:page="page"
          v-model:page-size="pageSize"
          :item-count="filteredCount"
          :page-sizes="[10, 20, 50]"
          show-size-picker
        />
      </div>

      <div v-else class="empty-wrap">
        <NEmpty description="No keys match the current filters" />
      </div>
    </NSpin>

<!-- Bulk Move Modal -->
    <NModal :block-scroll="false"
      v-model:show="showBulkModal"
      preset="card"
      title="🔀 Bulk Key Move"
      style="max-width: 520px; width: calc(100vw - 32px);"
    >
      <div class="bulk-body">
        <p class="bulk-desc">
          Server တစ်ခုက key <b>အကုန်လုံး</b>ကို နောက် server ကို ပြောင်းမယ်။
          ကျန် GB / သက်တမ်း / နာမည် အတိုင်းပဲ ဆက်ပါမယ်၊ customer ဆီ
          Telegram + App Noti နဲ့ key အသစ် အလိုလို ပို့ပေးမယ်။
        </p>
        <div class="bulk-row">
          <NSelect v-model:value="bulkSrc" :options="provisionServerOptions"
                   placeholder="Source server" @update:value="bulkPreview = null" />
          <span class="bulk-arrow">→</span>
          <NSelect v-model:value="bulkDst" :options="bulkTargetOptions"
                   placeholder="Target server" @update:value="bulkPreview = null" />
        </div>

        <div v-if="bulkPreview" class="bulk-preview">
          <div class="bulk-preview-main">
            {{ bulkPreview.source_label }} → {{ bulkPreview.target_label }} :
            <b>{{ bulkPreview.total }} keys</b>
          </div>
          <div class="bulk-preview-sub">
            Customer ရှိ {{ bulkPreview.with_customer }} · Limited {{ bulkPreview.limited }}
            · Unlimited {{ bulkPreview.unlimited }}
          </div>
          <div v-if="bulkPreview.sample?.length" class="bulk-sample">
            <div v-for="k in bulkPreview.sample" :key="k.key_id">
              🔑 {{ k.name || k.key_id }} · {{ k.expire_date }}
            </div>
            <div v-if="bulkPreview.total > bulkPreview.sample.length">
              … နောက်ထပ် {{ bulkPreview.total - bulkPreview.sample.length }} ခု
            </div>
          </div>
        </div>

        <div v-if="bulkJob && bulkJob.status !== 'idle'" class="bulk-progress">
          <div class="bulk-progress-head">
            <b>{{ bulkJob.source_label }} → {{ bulkJob.target_label }}</b>
            <span class="bulk-status">{{ bulkJob.status }}</span>
          </div>
          <NProgress type="line" :percentage="bulkJob.percent || 0"
                     :height="10" :border-radius="5" processing />
          <div class="bulk-counts">
            ပြောင်းပြီး {{ bulkJob.moved }}/{{ bulkJob.total }}
            · ကျန် {{ bulkJob.remaining }}
            · ⏭ {{ bulkJob.skipped }} · ❌ {{ bulkJob.failed }}
            <span v-if="bulkJob.status === 'running' && bulkEtaText">· ⏳ {{ bulkEtaText }}</span>
          </div>
          <div class="bulk-counts">
            📨 Telegram {{ bulkJob.notified }} · 📱 App {{ bulkJob.app_notified }}
            <span v-if="bulkJob.old_delete_failed">
              · ⚠️ အဟောင်း မဖျက်နိုင်တာ {{ bulkJob.old_delete_failed }}
            </span>
          </div>
          <div v-if="bulkJob.failures?.length" class="bulk-failures">
            <div v-for="(f, i) in bulkJob.failures" :key="i">
              {{ f.skipped ? '⏭' : '❌' }} {{ f.name || f.key_id }} — {{ f.error }}
            </div>
          </div>
        </div>

        <div class="bulk-actions">
          <NButton @click="showBulkModal = false">ပိတ်မယ်</NButton>
          <NButton v-if="bulkJob?.status === 'running'" type="error" secondary
                   @click="cancelBulk">🛑 ရပ်မယ်</NButton>
          <NButton v-if="bulkJob?.status === 'cancelled'" type="primary"
                   :loading="bulkBusy" @click="resumeBulk">▶️ ဆက်ပြောင်းမယ်</NButton>
          <NButton v-if="!bulkPreview && bulkJob?.status !== 'running'"
                   :disabled="!bulkSrc || !bulkDst" :loading="bulkBusy"
                   @click="runBulkPreview">👁 အရင်ကြည့်မယ် (Preview)</NButton>
          <NButton v-if="bulkPreview && bulkPreview.total > 0"
                   type="primary" :loading="bulkBusy" @click="confirmBulkMove">
            ✅ သေချာတယ် — {{ bulkPreview.total }} ခု ပြောင်းမယ်
          </NButton>
        </div>
      </div>
    </NModal>

    <!-- Create Key Modal -->
    <NModal :block-scroll="false"
      v-model:show="showCreateModal"
      preset="card"
      title="Provision Outline Key"
      style="max-width: 480px;"
    >
      <NForm :model="createForm" label-placement="left" label-width="120">
        <NFormItem label="Target Server">
          <NSelect
            v-model:value="createForm.server_id"
            :options="provisionServerOptions"
          />
        </NFormItem>

        <NFormItem label="Key Label / Name">
          <NInput v-model:value="createForm.name" placeholder="e.g. VIP Customer John" />
        </NFormItem>

        <NFormItem label="Data Limit (GB)">
          <NInputNumber v-model:value="createForm.data_limit_gb" :min="0" :max="1000" />
        </NFormItem>

        <NFormItem label="Validity (Days)">
          <NInputNumber v-model:value="createForm.valid_days" :min="1" :max="365" />
        </NFormItem>

        <NFormItem label="Assign Chat ID">
          <NInput v-model:value="createForm.assign_to_user_id" placeholder="Optional Telegram Chat ID" />
        </NFormItem>

        <div style="display: flex; justify-content: flex-end; gap: 10px; margin-top: 16px;">
          <NButton @click="showCreateModal = false">Cancel</NButton>
          <NButton type="primary" :loading="createLoading" @click="handleCreateKey">
            Generate Key
          </NButton>
        </div>
      </NForm>
    </NModal>

    <!-- Confirm Extend / Delete -->
    <NModal :block-scroll="false"
      v-model:show="confirmOpen"
      preset="card"
      :bordered="false"
      :auto-focus="false"
      :mask-closable="!confirmBusy"
      class="confirm-modal"
      style="max-width: 400px; width: calc(100vw - 32px);"
    >
      <div class="confirm-body">
        <div class="confirm-icon" :class="confirmAction">
          <CalendarOutline v-if="confirmAction === 'extend'" />
          <TrashOutline v-else />
        </div>
        <h3 class="confirm-title">{{ confirmTitle }}</h3>
        <p class="confirm-desc">
          <template v-if="confirmAction === 'delete-expired'">
            Every key whose expiry date has passed will be permanently removed
            from its Outline server and from the registry (keys on unreachable
            servers are removed from the registry only). Active keys are not
            touched. This cannot be undone.
          </template>
          <template v-else>
            <span class="confirm-key-name">{{ confirmTarget?.name || confirmTarget?.key_id }}</span>
            <template v-if="confirmAction === 'extend'">
              gets 30 more days on Server {{ confirmTarget?.server }}<template v-if="newExpiryText">
              — new expiry {{ newExpiryText }}.</template
              >
            </template>
            <template v-else>
              will be permanently removed from Server {{ confirmTarget?.server }}.
              This cannot be undone.
            </template>
          </template>
        </p>
        <div v-if="confirmAction === 'extend'" class="topup-block">
          <p class="topup-label">➕ Add data (optional)</p>
          <div class="topup-chips">
            <button
              type="button"
              class="topup-chip"
              :class="{ active: extendAddGb === 0 }"
              @click="extendAddGb = 0"
            >
              Days only
            </button>
            <button
              v-for="gb in TOPUP_PRESETS"
              :key="gb"
              type="button"
              class="topup-chip"
              :class="{ active: extendAddGb === gb }"
              @click="extendAddGb = gb"
            >
              {{ topupChipLabel(gb) }}
            </button>
          </div>
          <p v-if="topupPreview" class="topup-preview">{{ topupPreview }}</p>
        </div>
      </div>
      <div class="confirm-actions">
        <NButton class="confirm-cancel" :disabled="confirmBusy" @click="closeConfirm">
          Cancel
        </NButton>
        <NButton
          class="confirm-ok"
          :type="confirmAction === 'extend' ? 'primary' : 'error'"
          :loading="confirmBusy"
          @click="runConfirm"
        >
          {{ confirmVerb }}
        </NButton>
      </div>
    </NModal>

    <!-- Free key edit: name / TG ID / expiry / GB -->
    <NModal :block-scroll="false"
      v-model:show="editOpen"
      preset="card"
      :bordered="false"
      :auto-focus="false"
      :mask-closable="!editBusy"
      class="edit-modal"
      style="max-width: 440px; width: calc(100vw - 32px);"
    >
      <div v-if="editTarget" class="edit-body">
        <div class="edit-head">
          <span class="edit-title">✏️ Key ပြင်မယ်</span>
          <span class="expiry-pill" :class="expiryClass(editTarget.expire_date)">
            {{ expiryLabel(editTarget.expire_date) }}
          </span>
        </div>
        <p class="edit-key-name">{{ editTarget.label || editTarget.name }}</p>
        <p class="edit-current">
          Server {{ editTarget.server }} · ID {{ editTarget.key_id }}<br />
          👤 အခု TG ID {{ editTarget.chat_id || 'မရှိ' }}<br />
          📅 အခု သက်တမ်း {{ editTarget.expire_date || 'မရှိ (Unlimited Day)' }}<br />
          📊 အခု Data {{ hasQuota(editTarget) ? usageText(editTarget) : '∞ Unlimited' }}
        </p>

        <div class="edit-section">
          <p class="edit-section-title">👤 နာမည် / TG ID</p>
          <div class="edit-field">
            <NInput v-model:value="editName" :maxlength="100" clearable
                    placeholder="နာမည် (ဥပမာ Aung Myat)" />
            <NInput v-model:value="editChatId" clearable
                    inputmode="numeric" autocomplete="off"
                    placeholder="TG ID ဂဏန်း (ဥပမာ 1234567890 · ဖြုတ်ချင် အလွတ်ထား)" />
          </div>
          <p class="edit-note">
            Key နာမည်က “နာမည် (TG ID) သက်တမ်းရက်” ပုံစံ ဖြစ်မယ်။
            TG ID ပြောင်းရင် ပိုင်ရှင် ပြောင်းတာဖြစ်လို့ History/Renew က
            ပိုင်ရှင်အသစ်ဆီ ရောက်မယ်။
          </p>
        </div>

        <div class="edit-section">
          <p class="edit-section-title">📅 သက်တမ်း (ရက်)</p>
          <div class="edit-chips">
            <button type="button" class="edit-chip" :class="{ active: editExpiryMode === 'keep' }"
                    @click="editExpiryMode = 'keep'">မပြောင်း</button>
            <button type="button" class="edit-chip" :class="{ active: editExpiryMode === 'add_days' }"
                    @click="editExpiryMode = 'add_days'">ရက် ထည့် / လျှော့</button>
            <button type="button" class="edit-chip" :class="{ active: editExpiryMode === 'date' }"
                    @click="editExpiryMode = 'date'">ရက်စွဲ ရွေး</button>
          </div>
          <div v-if="editExpiryMode === 'add_days'" class="edit-field">
            <NInputNumber v-model:value="editAddDays" :min="-3650" :max="3650" :step="1"
                          placeholder="ဥပမာ 30 (လျှော့ချင် -7)" />
            <div class="edit-quick">
              <button v-for="d in [7, 30, 90, -7]" :key="d" type="button" class="edit-chip small"
                      :class="{ active: editAddDays === d }" @click="editAddDays = d">
                {{ d > 0 ? `+${d}` : d }} ရက်
              </button>
            </div>
          </div>
          <div v-if="editExpiryMode === 'date'" class="edit-field">
            <input v-model="editDate" type="date" class="edit-date-input" />
          </div>
        </div>

        <div class="edit-section">
          <p class="edit-section-title">📊 Data (GB)</p>
          <div class="edit-chips">
            <button type="button" class="edit-chip" :class="{ active: editDataMode === 'keep' }"
                    @click="editDataMode = 'keep'">မပြောင်း</button>
            <button type="button" class="edit-chip" :class="{ active: editDataMode === 'add_gb' }"
                    :disabled="!hasQuota(editTarget)"
                    @click="editDataMode = 'add_gb'">GB ထည့် / လျှော့</button>
            <button type="button" class="edit-chip" :class="{ active: editDataMode === 'total_gb' }"
                    @click="editDataMode = 'total_gb'">စုစုပေါင်း GB</button>
            <button type="button" class="edit-chip" :class="{ active: editDataMode === 'unlimited' }"
                    @click="editDataMode = 'unlimited'">♾️ Unlimited</button>
          </div>
          <p v-if="!hasQuota(editTarget)" class="edit-note">
            အခု Unlimited ဖြစ်နေလို့ GB ထည့်လို့မရပါ — စုစုပေါင်း GB သတ်မှတ်ပါ။
          </p>
          <div v-if="editDataMode === 'add_gb'" class="edit-field">
            <NInputNumber v-model:value="editAddGb" :min="-100000" :max="100000" :step="1"
                          :precision="2" placeholder="ဥပမာ 50 (လျှော့ချင် -10)" />
            <div class="edit-quick">
              <button v-for="g in [10, 25, 50, 100, -10]" :key="g" type="button" class="edit-chip small"
                      :class="{ active: editAddGb === g }" @click="editAddGb = g">
                {{ g > 0 ? `+${g}` : g }} GB
              </button>
            </div>
          </div>
          <div v-if="editDataMode === 'total_gb'" class="edit-field">
            <NInputNumber v-model:value="editTotalGb" :min="0" :max="100000" :step="1"
                          :precision="2" placeholder="စုစုပေါင်း GB (ဥပမာ 150)" />
          </div>
        </div>

        <p v-if="editPreview" class="edit-preview">{{ editPreview }}</p>

        <div class="edit-actions">
          <NButton class="edit-cancel" :disabled="editBusy" @click="closeEdit">မပြင်တော့ဘူး</NButton>
          <NButton class="edit-save" type="primary" :loading="editBusy"
                   :disabled="!editValid" @click="runEdit">
            ✅ သိမ်းမယ်
          </NButton>
        </div>
      </div>
    </NModal>

    <!-- Key Detail (circular usage gauge) -->
    <NModal :block-scroll="false"
      v-model:show="showDetailModal"
      preset="card"
      :bordered="false"
      :auto-focus="false"
      class="detail-modal"
      style="max-width: 440px; width: calc(100vw - 32px);"
    >
      <div v-if="detailKey" class="kd-body">
        <div class="kd-head">
          <span class="kd-name">{{ detailKey.label || detailKey.name }}</span>
          <span class="expiry-pill" :class="expiryClass(detailKey.expire_date)">
            {{ expiryLabel(detailKey.expire_date) }}
          </span>
        </div>

        <!-- Circular usage gauge -->
        <div class="kd-gauge">
          <NProgress
            v-if="hasQuota(detailKey)"
            type="circle"
            :percentage="usagePercent(detailKey)"
            :color="usageColor(detailKey)"
            rail-color="rgba(255, 255, 255, 0.08)"
            :stroke-width="8"
            :offset-degree="0"
          >
            <div class="kd-gauge-inner">
              <span class="kd-gauge-pct font-mono" :class="usageClass(detailKey)">
                {{ usagePercent(detailKey) }}%
              </span>
              <span class="kd-gauge-sub">used</span>
            </div>
          </NProgress>
          <NProgress
            v-else
            type="circle"
            :percentage="0"
            color="#10b981"
            rail-color="rgba(255, 255, 255, 0.08)"
            :stroke-width="8"
          >
            <div class="kd-gauge-inner">
              <CellularOutline class="kd-gauge-unlimited-icon" />
              <span class="kd-gauge-sub">Unlimited</span>
            </div>
          </NProgress>
        </div>

        <div class="kd-usage-caption">
          <template v-if="hasQuota(detailKey)">
            <span class="font-mono" :class="usageClass(detailKey)">{{ usageText(detailKey) }}</span>
            <span v-if="remainingData(detailKey)" class="kd-remaining">
              {{ remainingData(detailKey) }} remaining
            </span>
          </template>
          <template v-else>
            <span class="kd-remaining">
              No data cap<template v-if="detailKey.bytes_used !== null && detailKey.bytes_used !== undefined">
                · {{ formatData(detailKey.bytes_used) }} transferred</template>
            </span>
          </template>
          <span class="kd-usage-note">Lifetime transfer — does not reset on extend</span>
        </div>

        <!-- Details grid -->
        <div class="kd-rows">
          <div class="kd-row">
            <span class="kd-label"><ServerOutline class="kd-row-icon" /> Server</span>
            <span class="kd-val">Server {{ detailKey.server }}</span>
          </div>
          <div class="kd-row">
            <span class="kd-label"><CalendarOutline class="kd-row-icon" /> Expires</span>
            <span class="kd-val font-mono" :class="{ 'expiry-today': daysLeft(detailKey.expire_date) === 0 }">{{ detailKey.expire_date || 'N/A' }}</span>
          </div>
          <div class="kd-row">
            <span class="kd-label">Key ID</span>
            <span class="kd-val font-mono">{{ detailKey.key_id }}</span>
          </div>
          <div v-if="detailKey.chat_id" class="kd-row">
            <span class="kd-label"><PersonOutline class="kd-row-icon" /> Owner UID</span>
            <span class="kd-val font-mono">{{ detailKey.chat_id }}</span>
          </div>
        </div>

        <div class="kd-actions">
          <NButton
            v-if="detailKey.access_url"
            secondary
            block
            @click="copyKeyUrl(detailKey.access_url)"
          >
            <template #icon><CopyOutline /></template>
            Copy Access Link
          </NButton>
        </div>
      </div>
    </NModal>
  </div>
</template>

<style scoped>
.keys-view {
  padding: 24px;
}

.header-actions {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
}

.view-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 20px;
  flex-wrap: wrap;
  gap: 16px;
  background:
    radial-gradient(420px 220px at 12% -60%, rgba(167, 139, 250, 0.45), transparent 65%),
    radial-gradient(420px 240px at 95% 140%, rgba(16, 185, 129, 0.4), transparent 65%),
    linear-gradient(120deg, rgba(124, 58, 237, 0.34), rgba(14, 21, 38, 0.85) 55%, rgba(5, 150, 105, 0.32));
  border: 1px solid rgba(167, 139, 250, 0.24);
  border-radius: 18px;
  padding: 18px 20px;
  box-shadow: 0 14px 34px rgba(0, 0, 0, 0.32), inset 0 1px 0 rgba(255, 255, 255, 0.08);
}

.page-title {
  margin: 0;
  font-size: 22px;
  font-weight: 700;
  color: var(--text-1);
}

.page-subtitle {
  margin: 4px 0 0 0;
  font-size: 13px;
  color: rgba(226, 232, 240, 0.82);
}

.filter-card {
  margin-bottom: 20px;
  background: var(--surface-2);
}

.filters-row {
  display: flex;
  gap: 16px;
  flex-wrap: wrap;
}

.search-input {
  flex: 2;
  min-width: 220px;
}

.status-select {
  flex: 1;
  min-width: 170px;
}

.server-select {
  flex: 1;
  min-width: 180px;
}

.filter-summary {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  margin-top: 12px;
  font-size: 12px;
  color: var(--text-3);
}

.summary-warn {
  color: var(--warn);
  font-weight: 600;
}

.summary-muted {
  color: var(--text-4);
}

.keys-list-wrap {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.key-card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 16px;
  transition: border-color 0.15s ease, background 0.15s ease;
}

.key-card:hover {
  border-color: var(--border-strong);
  background: var(--surface-hover);
}

.key-main {
  display: flex;
  flex-direction: column;
  gap: 6px;
  flex: 1;
  min-width: 0;
}

.key-identity {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.key-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--text-1);
  flex: 1;
  min-width: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* Key name doubles as the "open details" trigger. */
.key-name-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  background: transparent;
  border: none;
  padding: 0;
  cursor: pointer;
  text-align: left;
}

.key-name-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.key-info-icon {
  width: 14px;
  height: 14px;
  color: var(--text-4);
  flex-shrink: 0;
  transition: color 0.15s ease;
}

.key-name-btn:hover {
  color: var(--accent);
}

.key-name-btn:hover .key-info-icon {
  color: var(--accent);
}

.key-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--text-4);
  min-width: 0;
}

.meta-server {
  color: var(--text-3);
  font-weight: 600;
}

.meta-sep {
  color: var(--text-4);
}

.key-expiry {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
}

.expiry-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 9px;
  border-radius: 10px;
  flex-shrink: 0;
  white-space: nowrap;
}

.expiry-pill.today {
  color: #fff;
  background: #ef4444;
  border: 1px solid #f87171;
  box-shadow: 0 0 10px rgba(239, 68, 68, 0.55);
}

.expiry-pill.expired {
  color: var(--danger);
  background: rgba(239, 68, 68, 0.12);
  border: 1px solid rgba(239, 68, 68, 0.25);
}

.expiry-pill.expiring {
  color: var(--warn);
  background: rgba(245, 158, 11, 0.12);
  border: 1px solid rgba(245, 158, 11, 0.25);
}

.expiry-pill.active {
  color: var(--accent);
  background: var(--accent-soft);
  border: 1px solid var(--accent-soft-border);
}

.expiry-pill.muted {
  color: var(--text-4);
  background: var(--fill-subtle);
  border: 1px solid var(--border);
}

.pagination-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 18px;
}

.result-count {
  font-size: 12px;
  color: var(--text-3);
}

.empty-wrap {
  padding: 48px 0;
  display: flex;
  justify-content: center;
}

.cal-icon {
  width: 14px;
  height: 14px;
  color: var(--text-3);
}

.expiry-label {
  color: var(--text-4);
}

.expiry-val {
  color: var(--text-2);
  font-weight: 600;
}

/* ── Data usage bar (quota vs. consumed) ─────────────────────────── */
.key-usage {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 2px;
  min-width: 0;
}

.usage-icon {
  width: 14px;
  height: 14px;
  color: var(--text-4);
  flex-shrink: 0;
}

.usage-bar {
  flex: 1;
  max-width: 240px;
  min-width: 90px;
}

.usage-text {
  font-size: 11px;
  color: var(--text-3);
  white-space: nowrap;
  flex-shrink: 0;
}

.usage-text.ok {
  color: var(--accent);
}

.usage-text.warn {
  color: var(--warn);
}

.usage-text.danger {
  color: var(--danger);
}

.usage-text.muted {
  color: var(--text-4);
}

.usage-unlimited {
  font-size: 11px;
  font-weight: 600;
  color: var(--text-3);
  white-space: nowrap;
}

.key-actions {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-shrink: 0;
}

.font-mono {
  font-family: 'JetBrains Mono', monospace;
}

/* ── Confirm dialog (extend / delete) ───────────────────────────── */
.confirm-body {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: 10px;
  padding: 6px 4px 2px;
}

.confirm-icon {
  width: 46px;
  height: 46px;
  border-radius: 50%;
  display: flex;
  align-items: center;
  justify-content: center;
  margin-bottom: 2px;
}

.confirm-icon :deep(svg) {
  width: 20px;
  height: 20px;
}

.confirm-icon.extend {
  background: var(--accent-soft);
  border: 1px solid var(--accent-soft-border);
  color: var(--accent);
}

.confirm-icon.delete {
  background: rgba(239, 68, 68, 0.12);
  border: 1px solid rgba(239, 68, 68, 0.28);
  color: var(--danger-soft);
}

.confirm-title {
  margin: 0;
  font-size: 16.5px;
  font-weight: 700;
  color: var(--text-1);
}

.confirm-desc {
  margin: 0;
  font-size: 13px;
  line-height: 1.55;
  color: var(--text-3);
}

.confirm-key-name {
  display: block;
  color: var(--text-1);
  font-weight: 600;
  margin-bottom: 2px;
  word-break: break-word;
}

/* ── Extend modal: optional data top-up ─────────────────────────── */
.topup-block {
  margin-top: 12px;
  padding: 10px 12px;
  text-align: left;
  background: rgba(16, 185, 129, 0.06);
  border: 1px solid rgba(16, 185, 129, 0.22);
  border-radius: 10px;
}

.topup-label {
  margin: 0 0 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-2, var(--text-1));
}

.topup-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.topup-chip {
  min-height: 34px;
  padding: 0 14px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: transparent;
  color: var(--text-3);
  font-size: 13px;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s, background 0.15s;
}

.topup-chip.active {
  border-color: var(--accent);
  color: var(--accent);
  background: rgba(16, 185, 129, 0.12);
  font-weight: 600;
}

.topup-preview {
  margin: 8px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--accent);
}

.confirm-actions {
  display: flex;
  gap: 10px;
  margin-top: 18px;
}

.confirm-cancel,
.confirm-ok {
  flex: 1;
}

/* ── Key detail modal (circular usage gauge) ────────────────────── */
.kd-body {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 16px;
  padding: 4px 2px 2px;
}

.kd-head {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  text-align: center;
}

.kd-name {
  font-size: 16.5px;
  font-weight: 700;
  color: var(--text-1);
  word-break: break-word;
}

.kd-gauge {
  padding: 4px 0;
}

.kd-gauge :deep(.n-progress.n-progress--circle) {
  width: 140px;
}

.kd-gauge-inner {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 2px;
}

.kd-gauge-pct {
  font-size: 24px;
  font-weight: 700;
  color: var(--text-1);
}

.kd-gauge-pct.ok { color: var(--accent); }
.kd-gauge-pct.warn { color: var(--warn); }
.kd-gauge-pct.danger { color: var(--danger); }

.kd-gauge-sub {
  font-size: 11px;
  color: var(--text-4);
  text-transform: uppercase;
  letter-spacing: 0.5px;
}

.kd-gauge-unlimited-icon {
  width: 22px;
  height: 22px;
  color: var(--accent);
}

.kd-usage-caption {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
  text-align: center;
}

.kd-usage-caption .ok { color: var(--accent); }
.kd-usage-caption .warn { color: var(--warn); }
.kd-usage-caption .danger { color: var(--danger); }

.kd-usage-caption > span:first-child {
  font-size: 13px;
  font-weight: 600;
}

.kd-remaining {
  font-size: 12px;
  color: var(--text-3);
}

.kd-usage-note {
  font-size: 11px;
  color: var(--text-4);
}

.kd-rows {
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 2px;
  border-top: 1px solid var(--border-subtle);
  padding-top: 12px;
}

.kd-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 7px 0;
  font-size: 13px;
}

.kd-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  color: var(--text-3);
}

.kd-row-icon {
  width: 14px;
  height: 14px;
  color: var(--text-4);
}

.kd-val {
  color: var(--text-1);
  font-weight: 600;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.kd-actions {
  width: 100%;
  margin-top: 4px;
}

/* ── Mobile (Telegram Mini App width) ───────────────────────────── */
@media (max-width: 767px) {
  .keys-view {
    padding: 12px;
  }

  .view-header {
    flex-direction: column;
    align-items: stretch;
    gap: 10px;
    margin-bottom: 14px;
  }

  .page-title {
    font-size: 18px;
  }

  .provision-btn {
    width: 100%;
  }

  .filter-card {
    margin-bottom: 14px;
  }

  .filters-row {
    gap: 8px;
  }

  .search-input {
    flex: 1 1 100%;
    min-width: 0;
  }

  .status-select,
  .server-select {
    flex: 1 1 0;
    min-width: 0;
  }

  .filter-summary {
    gap: 10px;
    margin-top: 10px;
  }

  .keys-list-wrap {
    gap: 10px;
  }

  /* With flex-wrap: wrap on a column container, align-items: stretch does not
     size the items — pin children to 100% so long names truncate instead of
     pushing the expiry pill outside the card. */
  .key-card {
    flex-direction: column;
    flex-wrap: nowrap;
    align-items: stretch;
    gap: 12px;
    padding: 14px;
  }

  .key-main,
  .key-actions {
    width: 100%;
  }

  .key-identity {
    overflow: hidden;
  }

  .key-name {
    font-size: 14px;
  }

  /* Let the usage bar use the full card width on narrow screens. */
  .usage-bar {
    max-width: none;
  }

  /* Copy/Delete become icon-only; Extend keeps its label and takes the slack */
  .key-actions {
    display: grid;
    grid-template-columns: 46px 1fr 1fr;
    grid-template-areas:
      'copy extend edit'
      'delete move move';
    gap: 8px;
  }

  .action-copy { grid-area: copy; }
  .action-extend { grid-area: extend; }
  .action-edit { grid-area: edit; }
  .action-move { grid-area: move; }
  .action-delete { grid-area: delete; }

  .key-actions :deep(.n-button) {
    width: 100%;
    height: 40px;
    padding-inline: 0;
    justify-content: center;
  }

  .action-copy :deep(.n-button__content),
  .action-delete :deep(.n-button__content) {
    display: none;
  }

  .pagination-bar {
    flex-direction: column;
    align-items: center;
    gap: 10px;
  }

  .pagination-bar :deep(.n-pagination) {
    flex-wrap: wrap;
    justify-content: center;
  }
}


/* ── Free key edit modal ─────────────────────────────────────────── */
.edit-body {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 2px;
}

.edit-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.edit-title {
  font-size: 17px;
  font-weight: 800;
}

.edit-key-name {
  margin: 0;
  font-weight: 700;
  word-break: break-word;
}

.edit-current {
  margin: 0;
  padding: 10px 12px;
  border-radius: 12px;
  background: rgba(124, 58, 237, 0.08);
  border: 1px solid rgba(167, 139, 250, 0.22);
  font-size: 13px;
  line-height: 1.65;
}

.edit-section {
  padding: 12px;
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid rgba(148, 163, 184, 0.18);
}

.edit-section-title {
  margin: 0 0 10px;
  font-size: 13px;
  font-weight: 700;
}

.edit-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.edit-chip {
  min-height: 38px;
  padding: 0 14px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: transparent;
  color: var(--text-3);
  font-size: 13px;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s, background 0.15s;
}

.edit-chip.small {
  min-height: 32px;
  padding: 0 11px;
  font-size: 12px;
}

.edit-chip.active {
  border-color: var(--accent);
  color: var(--accent);
  background: rgba(16, 185, 129, 0.12);
  font-weight: 700;
}

.edit-chip:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.edit-field {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.edit-field :deep(.n-input-number),
.edit-field :deep(.n-input) {
  width: 100%;
}

.edit-quick {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.edit-date-input {
  width: 100%;
  min-height: 42px;
  padding: 0 12px;
  border-radius: 10px;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: rgba(255, 255, 255, 0.04);
  color: inherit;
  font-size: 15px;
  color-scheme: dark;
}

.edit-note {
  margin: 8px 0 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-3);
}

.edit-preview {
  margin: 0;
  padding: 10px 12px;
  border-radius: 12px;
  background: rgba(16, 185, 129, 0.08);
  border: 1px solid rgba(16, 185, 129, 0.25);
  font-size: 13px;
  line-height: 1.65;
  white-space: pre-line;
}

.edit-actions {
  display: flex;
  gap: 10px;
}

.edit-cancel,
.edit-save {
  flex: 1;
  min-height: 44px;
}

/* Insights-style glass tint, tuned for this view (2026-12-22) */
.filter-card, .key-card {
  background: linear-gradient(155deg, rgba(124, 58, 237, 0.07), var(--surface) 45%, rgba(16, 185, 129, 0.05));
  border-color: rgba(167, 139, 250, 0.15);
  border-radius: 16px;
}

.bulk-body { display: flex; flex-direction: column; gap: 14px; }
.bulk-desc { margin: 0; font-size: 13px; line-height: 1.55; opacity: .85; }
.bulk-row { display: flex; align-items: center; gap: 10px; }
.bulk-row .n-select { flex: 1; min-width: 0; }
.bulk-arrow { font-size: 18px; font-weight: 800; }
.bulk-preview, .bulk-progress {
  border: 1px solid rgba(255,255,255,.11); border-radius: 14px;
  background: rgba(255,255,255,.05); padding: 12px 14px;
  display: flex; flex-direction: column; gap: 8px;
}
.bulk-preview-main { font-size: 15px; }
.bulk-preview-sub, .bulk-counts { font-size: 12.5px; opacity: .8; }
.bulk-sample, .bulk-failures {
  font-size: 12px; line-height: 1.6; opacity: .75;
  max-height: 120px; overflow-y: auto;
}
.bulk-progress-head { display: flex; justify-content: space-between; gap: 10px; }
.bulk-status { text-transform: uppercase; font-size: 11px; letter-spacing: .06em; opacity: .7; }
.bulk-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 10px; }
</style>

.expiry-today{color:#f87171!important;font-weight:800}
