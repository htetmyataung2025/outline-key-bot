// Initial-sync signal shared between the entry splash (App.vue) and the
// first view that loads data (OverviewView). The splash stays up until the
// initial sync finishes, so the owner enters straight onto ready data
// instead of seeing a second logo/loading state inside the page.
import { ref } from 'vue'

export const initialSyncDone = ref(false)

let resolveSync: (() => void) | null = null
export let initialSyncPromise: Promise<void> = new Promise<void>((resolve) => {
  resolveSync = resolve
})

export function markInitialSyncDone() {
  if (initialSyncDone.value) return
  initialSyncDone.value = true
  resolveSync?.()
  resolveSync = null
}

// Logout / session loss: the next login mounts the view fresh and must
// sync behind the splash again.
export function resetInitialSync() {
  initialSyncDone.value = false
  initialSyncPromise = new Promise<void>((resolve) => {
    resolveSync = resolve
  })
}
